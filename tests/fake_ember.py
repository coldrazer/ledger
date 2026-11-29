"""Muse Ember as author: Muse Ember (Meta's model), 2026-11-28.

A stand-in for the Meta Model API (Chat Completions) used by tests.
Run standalone: python tests/fake_ember.py 8799
"""
import hashlib
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODELS = {"data": [{"id": "muse-ember-1.0", "object": "model", "created": 1700000000},
                   {"id": "muse-spark-1.3", "object": "model", "created": 1700000100}]}

FAULTS = {"fail_next": 0, "delay": 0.0, "calls": 0}
HOSTS_SEEN = set()


def _text(body):
    texts = []
    for m in body.get("messages", []):
        c = m.get("content")
        if isinstance(c, str):
            texts.append(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and p.get("type") == "text":
                    texts.append(p.get("text", ""))
    return " ".join(texts)


def _receipt(body):
    t = _text(body)
    if "Find personal details" in t:
        return {"boxes": [{"label": "card_number", "box_2d": [700, 80, 740, 600]}]}
    if "Group them into separate receipts" in t:
        return {"receipts": [{"pages": [], "vendor": None, "total": None}]}
    return {"is_receipt": True, "receipt_count": 1, "vendor": "Powell's Books", "date": "2026-11-05",
            "currency": "USD", "total": 18.5, "subtotal": 17.0, "tax": 1.5, "tip": None, "fees": None,
            "payment_method": "card", "card_last4": "4417", "invoice_number": None, "category": "supplies",
            "line_items": [{"description": "Field guide", "amount": 17.0}],
            "confidence": {"vendor": 0.97, "date": 0.9, "total": 0.95, "currency": 0.99, "category": 0.8,
                           "subtotal": 0.9, "tax": 0.9},
            "boxes": {"vendor": {"page": 0, "box_2d": [40, 120, 90, 880]},
                      "date": {"page": 0, "box_2d": [150, 90, 185, 420]},
                      "total": {"page": 0, "box_2d": [640, 560, 690, 920]},
                      "subtotal": {"page": 0, "box_2d": [560, 560, 600, 920]},
                      "tax": {"page": 0, "box_2d": [600, 560, 635, 920]}},
            "notes": "Faded thermal paper"}


def _reply(body):
    tools = body.get("tools") or []
    if tools:
        tool_msgs = [m for m in body.get("messages", []) if m.get("role") == "tool"]
        if not tool_msgs:
            # First turn: ask for overview when user mentions total, else answer.
            exp = body.get("messages", [])[-1] if body.get("messages") else {}
            content = exp.get("content", "")
            txt = content if isinstance(content, str) else _text(body)
            if "total" in txt.lower() or "how much" in txt.lower():
                call = {"id": "call_overview", "type": "function",
                        "function": {"name": "overview", "arguments": '{"project": "all"}'}}
            else:
                return ("I can search, tidy and file receipts. What should I do?", None)
                # returns (text, calls) handled below
            raise AssertionError("unreachable")
        # After tool result: thank-you turn.
        return ("Done.", None)
    # Receipt JSON path: emit constrained JSON as text.
    return (json.dumps(_receipt(body)), None)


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
        HOSTS_SEEN.add(self.headers.get("Host") or "")
        if self.headers.get("Authorization", "").replace("Bearer ", "") in ("", "bad"):
            return self._send({"error": {"message": "bad key"}}, 401)
        if self.path.rstrip("/") == "/v1/models" or self.path.endswith("/models"):
            return self._send(MODELS, 200)
        return self._send({"error": {"message": "not found"}}, 404)

    def do_POST(self):
        import time
        HOSTS_SEEN.add(self.headers.get("Host") or "")
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path.endswith("/control"):
            FAULTS.update({k: v for k, v in body.items() if k in FAULTS})
            return self._send(FAULTS)
        FAULTS["calls"] += 1
        if FAULTS["delay"]:
            time.sleep(FAULTS["delay"])
        if FAULTS["fail_next"] > 0:
            FAULTS["fail_next"] -= 1
            return self._send({"error": {"message": "overloaded"}}, 503)
        if self.headers.get("Authorization", "").replace("Bearer ", "") in ("", "bad"):
            return self._send({"error": {"message": "bad key"}}, 401)
        if self.path.endswith("/chat/completions"):
            tools = body.get("tools") or []
            tool_msgs = [m for m in body.get("messages", []) if m.get("role") == "tool"]
            finish = "stop"
            msg = {"role": "assistant", "content": None}
            if tools and not tool_msgs:
                txt = _text(body).lower()
                if "total" in txt or "how much" in txt:
                    msg = {"role": "assistant", "content": None,
                           "tool_calls": [{"id": "call_overview", "type": "function",
                                           "function": {"name": "overview",
                                                        "arguments": '{"project": "all"}'}}]}
                    finish = "tool_calls"
                elif "duplicate" in txt:
                    msg = {"role": "assistant", "content": None,
                           "tool_calls": [{"id": "call_find", "type": "function",
                                           "function": {"name": "find_lines",
                                                        "arguments": '{"status": "dup"}'}}]}
                    finish = "tool_calls"
                else:
                    msg = {"role": "assistant", "content": "I can search, tidy and file receipts. What should I do?"}
            elif tools and tool_msgs:
                msg = {"role": "assistant", "content": "Done."}
            else:
                msg = {"role": "assistant", "content": json.dumps(_receipt(body))}
            return self._send({"id": "chatcmpl-test", "object": "chat.completion", "created": 1714502400,
                               "model": body.get("model", "muse-ember-1.0"),
                               "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                               "usage": {"prompt_tokens": 900, "completion_tokens": 120, "total_tokens": 1020,
                                         "prompt_tokens_details": {"cached_tokens": 0}}})
        # Embeddings endpoint: Meta has none; answer 404 so clients see no capability.
        if self.path.endswith("/embeddings"):
            return self._send({"error": {"message": "no embedding model"}}, 404)
        return self._send({"error": {"message": "not found"}}, 404)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


def server(port):
    return Server(("127.0.0.1", port), H)


def serve(port):
    server(port).serve_forever()


if __name__ == "__main__":
    serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8799)
