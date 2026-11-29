"""A stand-in for the Gemini REST API used by tests and the browser walkthrough.
Run standalone:  python tests/fake_gemini.py 8799   then set Settings → AI → base URL."""
import hashlib
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODELS = [
    {"name": "models/gemini-3.8-flash", "displayName": "Gemini 3.8 Flash",
     "supportedGenerationMethods": ["generateContent", "countTokens"]},
    {"name": "models/gemini-4-argon", "displayName": "Gemini 4 Argon", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-3.5-flash-lite", "displayName": "Gemini 3.5 Flash-Lite",
     "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-embedding-2", "displayName": "Gemini Embedding 2",
     "supportedGenerationMethods": ["embedContent", "batchEmbedContents"]},
]


def vec(text, dims):
    words = re.findall(r"[a-z]+", text.lower())
    v = [0.0] * dims
    for w in words:
        h = int(hashlib.md5(w.encode()).hexdigest(), 16)
        v[h % dims] += 1.0
    return v


FAULTS = {"fail_next": 0, "delay": 0.0, "calls": 0}
# VARY: read different (but repeatable) receipts from different images, so a multi-file walkthrough doesn't see every
# receipt as a duplicate of the first. Off by default: the unit tests expect one fixed receipt.
VARY = {"on": False}
SHOPS = ["Blue Star Donuts", "Radio Cab", "Ace Hardware", "Lardo", "Multnomah Whiskey Library", "Stumptown Coffee",
         "Hotel Lucia", "Fred Meyer", "Pine State Biscuits", "Union Station Parking", "Kinko Copy", "Moda Center"]


def receipt_reply(body):
    texts = " ".join(p.get("text", "") for c in body["contents"] for p in c.get("parts", []))
    images = sum(1 for c in body["contents"] for p in c.get("parts", []) if "inlineData" in p)
    data = {"is_receipt": True, "receipt_count": 1, "vendor": "Powell's Books", "date": "2026-11-05",
            "currency": "USD", "total": 18.5, "subtotal": 17.0, "tax": 1.5, "tip": None, "fees": None,
            "payment_method": "card", "card_last4": "4417", "invoice_number": None, "category": "supplies",
            "line_items": [{"description": "Field guide", "amount": 17.0}],
            "confidence": {"vendor": 0.97, "date": 0.62 if images else 0.9, "total": 0.95, "currency": 0.99,
                           "category": 0.8, "subtotal": 0.9, "tax": 0.9},
            "boxes": {"vendor": {"page": 0, "box_2d": [40, 120, 90, 880]},
                      "date": {"page": 0, "box_2d": [150, 90, 185, 420]},
                      "total": {"page": 0, "box_2d": [640, 560, 690, 920]},
                      "subtotal": {"page": 0, "box_2d": [560, 560, 600, 920]},
                      "tax": {"page": 0, "box_2d": [600, 560, 635, 920]}},
            "notes": "Faded thermal paper"}
    if VARY["on"] and images and "Find personal details" not in texts and "Group them" not in texts:
        first = next(p["inlineData"]["data"] for c in body["contents"] for p in c.get("parts", []) if "inlineData" in p)
        h = int(hashlib.sha1(first.encode()).hexdigest(), 16)
        sub = 500 + h % 9000
        tax = sub * 8 // 100
        data.update(vendor=SHOPS[h % len(SHOPS)], date=f"2026-11-0{1 + h % 9}", subtotal=sub / 100, tax=tax / 100,
                    total=(sub + tax) / 100, line_items=[], card_last4=None, category="travel",
                    confidence={"vendor": 0.96, "date": 0.93, "total": 0.97, "currency": 0.99, "category": 0.92,
                                "subtotal": 0.94, "tax": 0.94})
    if "Find personal details" in texts:
        data = {"boxes": [{"label": "card_number", "box_2d": [700, 80, 740, 600]}]}
    elif "Group them into separate receipts" in texts:
        data = {"receipts": [{"pages": [i], "vendor": None, "total": None} for i in range(images)]}
    return {"candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(data)}]},
                            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 900, "candidatesTokenCount": 120}}


def pilot_reply(body):
    contents = body["contents"]
    last = contents[-1]
    fr = [p["functionResponse"] for p in last.get("parts", []) if "functionResponse" in p]
    user_text = next((p.get("text", "") for c in reversed(contents) if c["role"] == "user"
                      for p in c.get("parts", []) if "text" in p), "")

    def call(name, args):
        return {"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"id": f"call-{name}", "name": name, "args": args}, "thoughtSignature": "c2lnbmF0dXJl"}]},
            "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 1500, "candidatesTokenCount": 40}}

    def say(text):
        return {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 1600, "candidatesTokenCount": 30}}

    # every model turn that called a tool must be echoed back with its signature
    for c in contents:
        if c["role"] == "model":
            for p in c.get("parts", []):
                if "functionCall" in p and p.get("thoughtSignature") != "c2lnbmF0dXJl":
                    return {"error": {"code": 400, "message": "Missing thought signature"}}
    if not fr:
        if "duplicate" in user_text.lower():
            return call("find_lines", {"status": "dup"})
        if "total" in user_text.lower() or "how much" in user_text.lower():
            return call("overview", {"project": "all"})
        return say("I can search, tidy and file receipts. What should I do?")
    f = fr[0]
    if f["name"] == "overview":
        res = f["response"].get("result", {})
        return say(f"You have {res.get('claimable')} lines ready to claim, totalling "
                   f"${(res.get('total_cents') or 0) / 100:,.2f}.")
    if f["name"] == "find_lines":
        ids = [r["id"] for r in f["response"].get("result", {}).get("lines", [])]
        if not ids:
            return say("There are no duplicates right now.")
        return call("delete_lines", {"ids": ids})
    if f["name"] == "delete_lines":
        if "error" in f["response"]:
            return say("OK, I left the duplicates alone.")
        return say(f"Deleted {f['response']['result']['deleted']} duplicate receipt(s).")
    return say("Done.")


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.headers.get("x-goog-api-key") in (None, "", "bad"):
            return self._send({"error": {"code": 401, "message": "API key not valid"}}, 401)
        if "/v1beta/models" in self.path:
            return self._send({"models": MODELS})
        self._send({"error": {"message": "not found"}}, 404)

    def do_POST(self):
        import time
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/control":  # tests inject faults: {"fail_next": 2, "delay": 0.5}
            FAULTS.update({k: v for k, v in body.items() if k in FAULTS})
            return self._send(FAULTS)
        FAULTS["calls"] += 1
        if FAULTS["delay"]:
            time.sleep(FAULTS["delay"])
        if FAULTS["fail_next"] > 0:
            FAULTS["fail_next"] -= 1
            return self._send({"error": {"code": 503, "message": "The model is overloaded"}}, 503)
        if self.headers.get("x-goog-api-key") in (None, "", "bad"):
            return self._send({"error": {"code": 401, "message": "API key not valid"}}, 401)
        if self.path.endswith(":batchEmbedContents"):
            return self._send({"embeddings": [{"values": vec(r["content"]["parts"][0]["text"],
                                                             r.get("outputDimensionality", 768))}
                                              for r in body["requests"]]})
        if self.path.endswith(":generateContent"):
            res = pilot_reply(body) if body.get("tools") else receipt_reply(body)
            return self._send(res, 400 if "error" in res else 200)
        self._send({"error": {"message": "not found"}}, 404)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):   # skip HTTPServer's getfqdn(), a reverse-DNS lookup that can stall for seconds
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


def server(port):
    """Bound and listening when this returns (port 0 = any free port: read it from server_address)."""
    return Server(("127.0.0.1", port), H)


def serve(port):
    server(port).serve_forever()


if __name__ == "__main__":
    serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8799)
