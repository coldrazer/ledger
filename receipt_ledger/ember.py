"""Muse Ember as author: Muse Ember (Meta's model), 2026-11-28.

Muse Ember client for the Meta Model API (Chat Completions protocol,
https://api.meta.ai/v1). Same surface as gemini.py so ai.py, agent.py and
server.py run on either provider via provider.py: configured(), Client with
generate / json_call / embed / list_models, plus read_receipt, find_receipts,
suggest_redactions, pick_model, receipt_schema, boxes_from, pack / unpack,
text_of, parse_json, normalize, and EmberError (the GeminiError role).

The schema, boxes and packing helpers are imported from gemini.py where they
are provider-neutral; nothing is copied. Images go as base64 data: URLs in
image_url content blocks; structured output uses response_format json_schema
with a json_object fallback; tool calls use the OpenAI tool_calls shape and
are normalized back to Gemini-style functionCall parts for agent.py.

No embedding model exists in the Meta catalog, so embed() raises EmberError
and meaning search is disabled rather than falling back to Google.
"""
import base64
import json
import logging
import os
import random
import time

import httpx

from . import db, gemini, telemetry

log = logging.getLogger("receipt_ledger.ember")

from .gemini import (  # noqa: F401  (provider-neutral helpers, re-exported for the contract)
    boxes_from,
    normalize,
    pack,
    receipt_schema,
    unpack,
)

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    Image = None


class EmberError(Exception):
    status = 502


def configured(c=None):
    return bool(db.secret("ai_ember_key", c))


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


class _BadRequest(EmberError):
    pass


def text_of(resp):
    cands = resp.get("candidates") or []
    if not cands:
        raise EmberError("Ember returned nothing.")
    parts = (cands[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


def parse_json(text):
    try:
        return gemini.parse_json(text)
    except gemini.GeminiError as e:
        raise EmberError(str(e)) from e


def _usage_of(data) -> tuple[int, int, int]:
    """(prompt_tokens, cached_tokens, completion_tokens) from a Chat Completions response."""
    u = (data or {}).get("usage") or {}
    pt = int(u.get("prompt_tokens") or 0)
    ct = int(u.get("completion_tokens") or 0)
    cached = 0
    det = u.get("prompt_tokens_details") or {}
    if isinstance(det, dict):
        cached = int(det.get("cached_tokens") or 0)
    return pt, cached, ct


class Client:
    def __init__(self, key=None, base=None, c=None, timeout=None):
        self.key = key or db.secret("ai_ember_key", c)
        if not self.key:
            raise EmberError("Add a Muse Ember API key in Settings → AI first.")
        if db.submission() and base:
            # RL_SUBMISSION: the endpoint is the configured Meta base; a fallback base is a rule breach.
            log.warning("ember: ignoring base override in submission mode")
            base = None
        base = (base or os.environ.get("RL_EMBER_BASE_URL")
                or db.get_setting("ai_ember_base_url", c) or "https://api.meta.ai/v1")
        self.base = str(base).rstrip("/")
        self.no_store = bool(db.get_setting("ai_no_store", c))
        self.timeout = timeout or float(os.environ.get("RL_EMBER_TIMEOUT") or 120)
        self.c = c

    # ------------------------------------------------------------ transport
    def _estimate(self, body) -> int:
        """Prompt tokens, estimated: 4 chars a token + 1200 per image (documented heuristic)."""
        try:
            s = json.dumps(body)
        except TypeError:
            s = str(body)
        images = s.count("image_url") + s.count("data:image")
        return max(1, len(s) // 4 + images * 1200)

    def _prompt_text(self, body) -> str:
        out = []
        for m in (body or {}).get("messages", []):
            c = m.get("content")
            if isinstance(c, str):
                out.append(c)
            elif isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and p.get("type") == "text":
                        out.append(p.get("text", ""))
            if m.get("role") == "tool":
                out.append(str(c)[:2000])
        return "\n".join(out)[:50000]

    def _request(self, method, path, body=None, kind="call", model=None, usage_estimate=None):
        with telemetry.span(f"ember {kind}", **{"gen_ai.system": "ember", "gen_ai.request.model": model}) as sp:
            t0 = time.monotonic()
            call_id = None
            if kind != "models":
                from . import governor, metering
                est = usage_estimate or self._estimate(body)
                try:
                    call_id = governor.reserve(est, model or "", kind, int(metering.current_project.get() or 0),
                                               self._prompt_text(body), c=self.c)
                except governor.GovernorRefused:
                    raise
                except Exception:
                    call_id = None
            try:
                data = self._request_once(method, path, body, kind, model)
            except Exception:
                telemetry.AI.labels(kind, "error").inc()
                if call_id is not None:
                    from . import governor
                    try:
                        governor.settle(call_id, 0, 0, 0, c=self.c, reported=False,
                                        error="call failed", latency_ms=int((time.monotonic() - t0) * 1000))
                    except Exception:
                        pass
                raise
            finally:
                telemetry.AI_SECONDS.labels(kind).observe(time.monotonic() - t0)
            telemetry.AI.labels(kind, "ok").inc()
            pt, cached, ct = _usage_of(data)
            sp.set_attribute("gen_ai.usage.input_tokens", pt)
            sp.set_attribute("gen_ai.usage.output_tokens", ct)
            if call_id is not None:
                from . import governor, metering
                try:
                    governor.settle(call_id, pt, cached, ct, c=self.c,
                                    latency_ms=int((time.monotonic() - t0) * 1000))
                except Exception:
                    pass
                try:
                    usage = {"promptTokenCount": pt, "candidatesTokenCount": ct,
                             "cachedContentTokenCount": cached}
                    metering.record(f"ai_{kind}", model, usage, True,
                                    int((time.monotonic() - t0) * 1000),
                                    getattr(self, "pages", 0) if kind == "read" else 0, c=self.c)
                except Exception:
                    pass
            return data

    def _request_once(self, method, path, body=None, kind="call", model=None):
        url = f"{self.base}/{path.lstrip('/')}"
        trust_env = not _loopback(url)
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}
        delay = 1.5
        tries = 1 + int(os.environ.get("RL_EMBER_RETRIES", "2"))
        last = tries - 1
        for attempt in range(tries):
            try:
                r = httpx.request(method, url, headers=headers, json=body,
                                  timeout=self.timeout, trust_env=trust_env)
            except httpx.HTTPError as e:
                if attempt == last:
                    raise EmberError(f"Couldn't reach Ember: {e}") from e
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
                raise EmberError(msg) if r.status_code != 400 else _BadRequest(msg)
            return r.json()
        raise EmberError("Ember kept failing; try again later.")

    # ------------------------------------------------------------ models
    def list_models(self):
        data = self._request("GET", "models", kind="models")
        items = data.get("data") or []
        return [{"name": m.get("id"), "display": m.get("id"),
                 "methods": ["generateContent"], "input_limit": None,
                 "description": m.get("object") or ""} for m in items]

    # ------------------------------------------------------------ generate
    def generate(self, model, contents, system=None, tools=None, tool_config=None, schema=None, kind="generate"):
        msgs = _messages(contents, system=system)
        variants = []
        base = {"model": model, "messages": msgs}
        t = _tools(tools)
        if t:
            base["tools"] = t
        if schema:
            base["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "receipt", "schema": schema}}
            variants.append(dict(base))
            fb = dict(base)
            fb["response_format"] = {"type": "json_object"}
            variants.append(fb)
            fb2 = dict(base)
            fb2.pop("response_format", None)
            variants.append(fb2)
        else:
            variants.append(base)
        last = None
        for i, b in enumerate(variants):
            try:
                data = self._request("POST", "chat/completions", b, kind, model)
                return _normalize(data, model, kind)
            except _BadRequest as e:
                last = e
                if schema and i < len(variants) - 1:
                    continue
                raise EmberError(str(e)) from e
        raise EmberError(str(last))

    def json_call(self, model, parts, schema, system=None, kind="json"):
        data = self.generate(model, [{"role": "user", "parts": parts}], system=system, schema=schema, kind=kind)
        return parse_json(text_of(data)), data

    # ------------------------------------------------------------ embeddings
    def embed(self, texts, model, dims=768, task=None):
        raise EmberError("No embedding model in the Meta Model API catalog; "
                         "meaning search is disabled (see provider.py).")


def _err(r):
    try:
        e = r.json()
        msg = (e.get("message") or (e.get("error") or {}).get("message") or r.text)
    except ValueError:
        msg = r.text
    hint = {401: " (check the API key)", 403: " (the key may not have Ember access)",
            404: " (that model may not exist — pick one in Settings → AI)", 429: " (rate limit)"}
    return f"Ember {r.status_code}: {str(msg)[:400]}{hint.get(r.status_code, '')}"


def _messages(contents, system=None):
    """Gemini contents (paths parts) -> Chat Completions messages."""
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    for content in contents or []:
        role = content.get("role", "user")
        parts = content.get("parts") or []
        if role == "model" and any("functionCall" in p for p in parts):
            text = "".join(p.get("text", "") for p in parts if "text" in p)
            calls = []
            for p in parts:
                if "functionCall" in p:
                    fc = p["functionCall"]
                    args = fc.get("args") or {}
                    calls.append({"id": fc.get("id") or fc.get("name"), "type": "function",
                                  "function": {"name": fc.get("name"),
                                               "arguments": json.dumps(args)}})
            m = {"role": "assistant", "content": text or None}
            if calls:
                m["tool_calls"] = calls
            msgs.append(m)
            continue
        if role == "user" and any("functionResponse" in p for p in parts):
            for p in parts:
                if "functionResponse" in p:
                    fr = p["functionResponse"]
                    resp = fr.get("response") or {}
                    msgs.append({"role": "tool", "tool_call_id": fr.get("id") or fr.get("name"),
                                 "content": json.dumps(resp)[:24000]})
                elif "text" in p:
                    msgs.append({"role": "user", "content": p["text"]})
            continue
        chat_role = "assistant" if role == "model" else "user"
        blocks, texts, has_image = [], [], False
        for p in parts:
            if "text" in p:
                blocks.append({"type": "text", "text": p["text"]})
                texts.append(p["text"])
            elif "inlineData" in p:
                d = p["inlineData"]
                blocks.append({"type": "image_url",
                               "image_url": {"url": f"data:{d.get('mimeType', 'image/jpeg')};base64,{d.get('data', '')}"}})
                has_image = True
        if not blocks:
            continue
        if has_image:
            msgs.append({"role": chat_role, "content": blocks})
        else:
            msgs.append({"role": chat_role, "content": "\n".join(texts)})
    return msgs


def _tools(tools):
    if not tools:
        return None
    if any(isinstance(t, dict) and t.get("type") == "function" for t in tools):
        return tools
    out = []
    for grp in tools:
        for d in grp.get("functionDeclarations", []):
            out.append({"type": "function",
                        "function": {"name": d.get("name"), "description": d.get("description", ""),
                                     "parameters": d.get("parametersJsonSchema") or d.get("parameters")
                                     or {"type": "object", "properties": {}}}})
    return out or None


def _normalize(data, model, kind) -> dict:
    """Chat Completions response -> Gemini-shaped dict for agent.py / ai.py."""
    choices = (data or {}).get("choices") or []
    if not choices:
        raise EmberError("Ember returned nothing.")
    msg = choices[0].get("message") or {}
    fr = choices[0].get("finish_reason") or "STOP"
    parts = []
    text = msg.get("content")
    if text:
        parts.append({"text": text})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except (ValueError, TypeError):
            args = {}
        parts.append({"functionCall": {"name": fn.get("name"), "args": args, "id": tc.get("id")}})
    if not parts:
        parts.append({"text": ""})
    pt, cached, ct = _usage_of(data)
    return {"candidates": [{"content": {"role": "model", "parts": parts},
                            "finishReason": "TOOL_CALLS" if fr == "tool_calls" else "STOP"}],
            "usageMetadata": {"promptTokenCount": pt, "candidatesTokenCount": ct,
                              "cachedContentTokenCount": cached, "thoughtsTokenCount": 0},
            "model": data.get("model", model), "kind": kind}


def read_receipt(page_images, text, categories, home_currency, model, client=None):
    """Same shape ai.py consumes: fields with confidence and a box, via receipt_schema."""
    client = client or Client()
    return gemini.read_receipt(page_images, text, categories, home_currency, model, client=client)


def find_receipts(page_images, model, client=None):
    client = client or Client()
    return gemini.find_receipts(page_images, model, client=client)


def suggest_redactions(image_bytes, model, client=None):
    client = client or Client()
    return gemini.suggest_redactions(image_bytes, model, client=client)


def pick_model(models, want, purpose="generate"):
    return gemini.pick_model(models, want, purpose)


def validate_model(c=None) -> str:
    """Log the exact model ID the API accepts; refuse to guess a correction."""
    configured_model = db.get_setting("ai_model_ember", c) or "muse-ember-1.0"
    client = Client(c=c)
    models = client.list_models()
    names = {m["name"] for m in models}
    if configured_model in names:
        log.info("ember: model %s confirmed by the account's model list", configured_model)
        return configured_model
    log.warning("ember: configured model %s not in model list %s — refusing to guess",
                configured_model, sorted(names)[:20])
    raise EmberError(f"Model {configured_model!r} is not in the Meta model list; "
                     "pick a listed ID in Settings → AI.")
