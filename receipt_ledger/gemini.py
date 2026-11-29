"""Gemini API client (REST, v1beta): model discovery, structured receipt reading, redaction
suggestions, embeddings and function calling. The client adapts to API shape changes by
falling back to older request fields when the server rejects newer ones."""
import array
import base64
import io
import json
import math
import os
import random
import re
import time

import httpx

from . import db, telemetry

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    Image = None


def _loopback(url: str) -> bool:
    import ipaddress
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or "").strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class GeminiError(Exception):
    status = 502


def configured(c=None):
    return bool(db.secret("ai_key", c))


class Client:
    def __init__(self, key=None, base=None, c=None, timeout=None):
        if os.environ.get("RL_SUBMISSION") == "1":
            raise GeminiError("Gemini is disabled in submission mode (RL_SUBMISSION=1); Muse Ember is forced.")
        self.key = key or db.secret("ai_key", c)
        if not self.key:
            raise GeminiError("Add a Gemini API key in Settings → AI first.")
        self.base = (base or db.get_setting("ai_base_url", c) or "https://generativelanguage.googleapis.com").rstrip("/")
        self.no_store = bool(db.get_setting("ai_no_store", c))
        # RL_GEMINI_TIMEOUT: seconds per call (default 120); a slow provider fails fast and the job queue retries
        self.timeout = timeout or float(os.environ.get("RL_GEMINI_TIMEOUT") or 120)
        self.c = c

    # ------------------------------------------------------------ transport
    def _request(self, method, path, body=None, kind="call", model=None, usage_estimate=None):
        with telemetry.span(f"gemini {kind}", **{"gen_ai.system": "gemini", "gen_ai.request.model": model}) as sp:
            t0 = time.monotonic()
            try:
                data = self._request_once(method, path, body, kind, model, usage_estimate)
            except Exception:
                telemetry.AI.labels(kind, "error").inc()
                raise
            finally:
                telemetry.AI_SECONDS.labels(kind).observe(time.monotonic() - t0)
            telemetry.AI.labels(kind, "ok").inc()
            u = (data or {}).get("usageMetadata") or {}
            sp.set_attribute("gen_ai.usage.input_tokens", int(u.get("promptTokenCount") or 0))
            sp.set_attribute("gen_ai.usage.output_tokens", int(u.get("candidatesTokenCount") or 0))
            return data

    def _request_once(self, method, path, body=None, kind="call", model=None, usage_estimate=None):
        url = f"{self.base}/v1beta/{path}"
        # Proxies from the environment (HTTPS_PROXY and friends) are honoured, except for an address on this
        # machine: a proxy elsewhere can't reach our 127.0.0.1, and a NO_PROXY that forgot it would send every
        # call to a local model server or gateway (or the test suite's stand-in) somewhere it can't arrive.
        trust_env = not _loopback(url)
        headers = {"x-goog-api-key": self.key, "Content-Type": "application/json"}
        delay = 1.5
        self._t0 = time.monotonic()
        tries = 1 + int(os.environ.get("RL_GEMINI_RETRIES", "2"))  # quick retries; the job queue does the rest
        last = tries - 1
        for attempt in range(tries):
            try:
                r = httpx.request(method, url, headers=headers, json=body, timeout=self.timeout, trust_env=trust_env)
            except httpx.HTTPError as e:
                if attempt == last:
                    self._log(kind, model, None, False, str(e))
                    raise GeminiError(f"Couldn't reach Gemini: {e}") from e
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < last:
                wait = float(r.headers.get("retry-after") or delay) + random.random()
                time.sleep(min(wait, 30))
                delay *= 2
                continue
            if r.status_code >= 400:
                msg = _err(r)
                if r.status_code != 400:
                    self._log(kind, model, None, False, msg)
                raise GeminiError(msg) if r.status_code != 400 else _BadRequest(msg)
            data = r.json()
            # Embedding answers carry no token count; an estimate (four characters a token) keeps them from
            # being costed at nothing.
            self._log(kind, model, data.get("usageMetadata") or usage_estimate, True, None)
            return data
        raise GeminiError("Gemini kept failing; try again later.")

    def _log(self, kind, model, usage, ok, error):
        if kind == "models":
            return
        try:
            from . import metering
            ms = int((time.monotonic() - getattr(self, "_t0", time.monotonic())) * 1000)
            metering.record(f"ai_{kind}", model, usage, ok, ms, getattr(self, "pages", 0) if kind == "read" else 0)
        except Exception:
            pass

    # ------------------------------------------------------------ models
    def list_models(self):
        out, token = [], None
        for _ in range(10):
            q = "models?pageSize=200" + (f"&pageToken={token}" if token else "")
            data = self._request("GET", q, kind="models")
            for m in data.get("models", []):
                out.append({"name": m["name"].split("/", 1)[-1], "display": m.get("displayName"),
                            "methods": m.get("supportedGenerationMethods") or m.get("supportedActions") or [],
                            "input_limit": m.get("inputTokenLimit"), "description": m.get("description")})
            token = data.get("nextPageToken")
            if not token:
                break
        return out

    # ------------------------------------------------------------ generate
    def generate(self, model, contents, system=None, tools=None, tool_config=None, schema=None, kind="generate"):
        body = {"contents": contents}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = tools
        if tool_config:
            body["toolConfig"] = tool_config
        if schema:
            body["generationConfig"] = {"responseFormat": {"text": {"mimeType": "application/json", "schema": schema}}}
        if self.no_store:
            body["store"] = False
        variants = [body]
        if schema:
            variants.append(_with_gc(body, {"responseMimeType": "application/json", "responseJsonSchema": schema}))
            v3 = _with_gc(body, {"responseMimeType": "application/json"})
            v3["contents"] = contents[:-1] + [_append_text(contents[-1], "\nReply with JSON only, matching this JSON "
                                                                        "Schema:\n" + json.dumps(schema))]
            variants.append(v3)
        last = None
        for i, b in enumerate(variants):
            for drop_store in ((False, True) if "store" in b else (False,)):
                bb = {k: v for k, v in b.items() if not (drop_store and k == "store")}
                try:
                    return self._request("POST", f"models/{model}:generateContent", bb, kind, model)
                except _BadRequest as e:
                    last = e
                    msg = str(e).lower()
                    if "store" in msg and not drop_store and "store" in b:
                        continue
                    if schema and i < len(variants) - 1 and any(t in msg for t in (
                            "responseformat", "response_format", "unknown name", "invalid json payload",
                            "responsejsonschema", "response_json_schema", "schema")):
                        break
                    self._log(kind, model, None, False, str(e))
                    raise GeminiError(str(e)) from e
        self._log(kind, model, None, False, str(last))
        raise GeminiError(str(last))

    def json_call(self, model, parts, schema, system=None, kind="json"):
        data = self.generate(model, [{"role": "user", "parts": parts}], system=system, schema=schema, kind=kind)
        return parse_json(text_of(data)), data

    # ------------------------------------------------------------ embeddings
    def embed(self, texts, model, dims=768, task=None):
        out = []
        legacy = "embedding-001" in model
        for i in range(0, len(texts), 64):
            chunk = texts[i:i + 64]
            reqs = []
            for t in chunk:
                rq = {"model": f"models/{model}", "content": {"parts": [{"text": t[:8000]}]},
                      "outputDimensionality": int(dims)}
                if legacy and task:
                    rq["taskType"] = task
                reqs.append(rq)
            est = {"promptTokenCount": -(-sum(len(t[:8000]) for t in chunk) // 4), "estimated": True}
            data = self._request("POST", f"models/{model}:batchEmbedContents", {"requests": reqs}, "embed", model,
                                 usage_estimate=est)
            embs = data.get("embeddings") or []
            if len(embs) != len(chunk):
                raise GeminiError("Gemini returned the wrong number of embeddings.")
            out += [normalize(e.get("values") or []) for e in embs]
        return out


class _BadRequest(GeminiError):
    pass


def _err(r):
    try:
        e = r.json().get("error", {})
        msg = e.get("message") or r.text
    except ValueError:
        msg = r.text
    hint = {401: " (check the API key)", 403: " (the key may not have Gemini API access)",
            404: " (that model may not exist — pick one in Settings → AI)", 429: " (rate limit or quota reached)"}
    return f"Gemini {r.status_code}: {msg[:400]}{hint.get(r.status_code, '')}"


def _with_gc(body, gc):
    b = dict(body)
    b["generationConfig"] = gc
    return b


def _append_text(content, text):
    c = dict(content)
    c["parts"] = list(content["parts"]) + [{"text": text}]
    return c


def text_of(resp):
    cands = resp.get("candidates") or []
    if not cands:
        fb = (resp.get("promptFeedback") or {}).get("blockReason")
        raise GeminiError(f"Gemini returned nothing{f' (blocked: {fb})' if fb else ''}.")
    parts = (cands[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


def parse_json(text):
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError as exc:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            return json.loads(m.group(0))
        raise GeminiError("Gemini's reply wasn't valid JSON.") from exc


def normalize(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def pack(v):
    return array.array("f", v).tobytes()


def unpack(b):
    a = array.array("f")
    a.frombytes(b)
    return a


# ------------------------------------------------------------ receipt reading
BOX_FIELDS = ("vendor", "date", "total", "subtotal", "tax", "tip", "fees", "currency", "card_last4",
              "invoice_number", "payment_method")


def receipt_schema(category_keys):
    num = {"type": ["number", "null"]}
    s = {"type": ["string", "null"]}
    conf = {"type": "number", "minimum": 0, "maximum": 1}
    box = {"type": ["object", "null"], "properties": {
        "page": {"type": "integer", "minimum": 0, "description": "Index of the page image the value is on (0 = first)"},
        "box_2d": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4,
                   "description": "[ymin, xmin, ymax, xmax] around the printed value, normalised 0-1000"}},
        "required": ["page", "box_2d"]}
    return {
        "type": "object",
        "properties": {
            "is_receipt": {"type": "boolean", "description": "True if this is a receipt, invoice or proof of payment"},
            "receipt_count": {"type": "integer", "minimum": 0,
                              "description": "How many separate receipts or invoices are in these pages"},
            "vendor": {**s, "description": "Merchant or supplier name as a person would write it"},
            "date": {**s, "description": "Date of purchase or invoice date, YYYY-MM-DD"},
            "currency": {**s, "description": "ISO 4217 code of the amounts, e.g. USD"},
            "total": {**num, "description": "Amount actually paid or due, including tax, tip and fees"},
            "subtotal": {**num, "description": "Amount before tax, tip and fees"},
            "tax": num, "tip": num,
            "fees": {**num, "description": "Service charges, surcharges and other fees, added together"},
            "payment_method": {**s, "description": "card, cash, bank transfer, … as printed"},
            "card_last4": {**s, "description": "Last four digits of the payment card if printed"},
            "invoice_number": s,
            "category": {"type": "string", "enum": list(category_keys)},
            "line_items": {"type": "array", "maxItems": 40, "items": {
                "type": "object", "properties": {"description": {"type": "string"}, "amount": num},
                "required": ["description"]}},
            "confidence": {"type": "object", "properties": {k: conf for k in
                                                            ("vendor", "date", "total", "currency", "category",
                                                             "subtotal", "tax", "tip")},
                           "required": ["vendor", "date", "total", "currency", "category"]},
            "boxes": {"type": "object", "properties": {k: box for k in BOX_FIELDS},
                      "description": "Where each value is printed"},
            "notes": {**s, "description": "Anything a reviewer should know (handwritten tip, partial refund, foreign "
                                         "currency, multiple receipts in one image)"},
        },
        "required": ["is_receipt", "vendor", "date", "currency", "total", "category", "confidence", "boxes"],
    }


def _image_part(data, mime):
    if Image and (len(data) > 3_500_000 or mime in ("image/heic", "image/webp", "image/gif", "image/png")):
        try:
            img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
            img.thumbnail((2400, 2400))
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=88)
            data, mime = buf.getvalue(), "image/jpeg"
        except Exception:
            pass
    return {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}}


def boxes_from(data, pages=1) -> dict:
    """Gemini's [ymin, xmin, ymax, xmax] on a 0-1000 grid -> {field: {page, box: [x, y, w, h] in 0-1}}."""
    out = {}
    for k, b in (data.get("boxes") or {}).items():
        if not isinstance(b, dict) or not b.get("box_2d"):
            continue
        try:
            y0, x0, y1, x1 = (max(0, min(1000, int(v))) / 1000 for v in b["box_2d"])
            page = max(0, min(pages - 1, int(b.get("page") or 0)))
        except (TypeError, ValueError):
            continue
        if x1 > x0 and y1 > y0:
            out[k] = {"page": page, "box": [round(x0, 4), round(y0, 4), round(x1 - x0, 4), round(y1 - y0, 4)]}
    return out


def read_receipt(page_images, text, categories, home_currency, model, client=None):
    """Read one line's pages. page_images: JPEG bytes of each page as the viewer shows it, so the boxes Gemini
    returns line up with what a person sees. Falls back to the text for email and HTML receipts."""
    client = client or Client()
    cats = "\n".join(f"- {c['key']}: {c['name']}" + (f" ({c['keywords']})" if c.get("keywords") else "")
                     for c in categories)
    prompt = (f"Read this document and extract the expense details. Today is {db.today()}; the "
              f"claimant's home currency is {home_currency}. Use null for anything you can't read. Pick the folder "
              f"that fits best from:\n{cats}\nConfidence is your probability (0-1) that each field is exactly right. "
              f"For every value you report, give its box on the page image it appears on (page index from 0, "
              f"box_2d as [ymin, xmin, ymax, xmax] on a 0-1000 grid). Count separate receipts in receipt_count.")
    from .config import MAX_INPUT_CHARS
    parts = []
    for i, img in enumerate(page_images[:8]):
        parts.append({"text": f"Page {i}"})
        parts.append(_image_part(img, "image/jpeg"))
    if not parts:
        if not text:
            raise GeminiError("Nothing readable in this file.")
        truncated = len(text or "") > MAX_INPUT_CHARS
        body = (text or "")[:MAX_INPUT_CHARS]
        if truncated:
            body += f"\n[... truncated to {MAX_INPUT_CHARS} characters ...]"
        parts.append({"text": "Document text:\n" + body})
    parts.append({"text": prompt})
    client.pages = max(1, len(page_images))
    data, raw = client.json_call(model, parts, receipt_schema([c["key"] for c in categories]),
                                 system="You are a meticulous bookkeeper reading receipts and invoices.", kind="read")
    data["boxes"] = boxes_from(data, max(1, len(page_images)))
    return data, raw


def find_receipts(page_images, model, client=None):
    """Which pages belong together (spec item 74): a list of groups of page indexes, one per receipt."""
    client = client or Client()
    schema = {"type": "object", "properties": {"receipts": {"type": "array", "items": {
        "type": "object", "properties": {
            "pages": {"type": "array", "items": {"type": "integer", "minimum": 0}},
            "vendor": {"type": ["string", "null"]}, "total": {"type": ["number", "null"]}},
        "required": ["pages"]}}}, "required": ["receipts"]}
    parts = []
    for i, img in enumerate(page_images[:50]):
        parts.append({"text": f"Page {i}"})
        parts.append(_image_part(img, "image/jpeg"))
    parts.append({"text": "These pages were scanned together. Group them into separate receipts or invoices: each "
                          "group lists the page indexes of one document, in order. A continuation page belongs with "
                          "the page before it."})
    client.pages = len(page_images)
    data, _ = client.json_call(model, parts, schema, kind="split")
    return data.get("receipts") or []


REDACT_LABELS = ["card_number", "account_number", "home_address", "phone", "email", "person_name", "signature", "other"]


def suggest_redactions(image_bytes, model, client=None):
    client = client or Client()
    schema = {"type": "object", "properties": {"boxes": {"type": "array", "maxItems": 20, "items": {
        "type": "object", "properties": {
            "label": {"type": "string", "enum": REDACT_LABELS},
            "box_2d": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4}},
        "required": ["label", "box_2d"]}}}, "required": ["boxes"]}
    prompt = ("Find personal details on this receipt that should be hidden before sending it to an employer or "
              "client: card or account numbers (even partial), the cardholder's home address, personal phone "
              "numbers and email addresses, signatures. Never include the merchant's name or address, dates, items "
              "or totals. Return each as box_2d [ymin, xmin, ymax, xmax] normalised to 0-1000.")
    data, _ = client.json_call(model, [_image_part(image_bytes, "image/jpeg"), {"text": prompt}], schema, kind="redact")
    boxes = []
    for b in data.get("boxes", []):
        try:
            y0, x0, y1, x1 = (max(0, min(1000, int(v))) / 1000 for v in b["box_2d"])
        except (KeyError, TypeError, ValueError):
            continue
        if x1 > x0 and y1 > y0:
            pad = 0.006
            boxes.append({"label": b.get("label", "other"),
                          "box": [max(0, x0 - pad), max(0, y0 - pad), min(1, x1 - x0 + 2 * pad), min(1, y1 - y0 + 2 * pad)]})
    return boxes


def pick_model(models, want, purpose="generate"):
    """Use the configured model if the key can see it; otherwise the newest Flash-class model."""
    names = {m["name"] for m in models}
    if want in names:
        return want
    meth = "embedContent" if purpose == "embed" else "generateContent"
    usable = [m["name"] for m in models if any(meth.lower() in x.lower() for x in m["methods"])]
    if purpose == "embed":
        pref = [n for n in usable if "embedding" in n]
    else:
        pref = [n for n in usable if "flash" in n and not re.search(r"lite|live|tts|image|audio|transcribe|robotics", n)]
    def ver(n):
        m = re.search(r"(\d+(?:\.\d+)?)", n)
        return (float(m.group(1)) if m else 0, "preview" not in n)
    pref.sort(key=ver, reverse=True)
    return pref[0] if pref else (usable[0] if usable else want)
