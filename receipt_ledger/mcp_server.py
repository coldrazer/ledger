"""A small MCP server (stdio, JSON-RPC 2.0) so Claude or any MCP client can operate Receipt
Ledger with the same tools as the built-in AI pilot. Enabled only while AI control is on.

Claude Desktop config (claude_desktop_config.json):
  "receipt-ledger": {"command": "/path/to/.venv/bin/python", "args": ["-m", "receipt_ledger", "mcp"]}
"""
import json
import sys

from . import __version__, agent, db, ledger

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def _out(msg):
    sys.stdout.write(json.dumps(msg, default=str) + "\n")
    sys.stdout.flush()


def _tools():
    out = []
    for t in agent.TOOLS.values():
        out.append({"name": t["name"], "description": t["description"], "inputSchema": t["schema"],
                    "annotations": {"readOnlyHint": t["level"] == "read",
                                    "destructiveHint": t["level"] == "confirm"}})
    return out


def handle(msg, user):
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        want = params.get("protocolVersion")
        return {"protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "receipt-ledger", "version": __version__},
                "instructions": "Receipt Ledger: projects, ledger lines (REC-###), reconciliation and packets. Read before you write; "
                                "AI clients can't approve or return projects. Amounts are in cents."}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": _tools()}
    if method == "tools/call":
        if db.get_setting("ai_control") not in ("assist", "pilot"):
            return {"content": [{"type": "text", "text": "AI control is off in Receipt Ledger (Settings → AI)."}],
                    "isError": True}
        name = params.get("name")
        res = agent.run_tool(name, params.get("arguments") or {},
                             {"user": user, "conversation": "mcp", "actor": "mcp|" + ledger.actor(user)})
        return {"content": [{"type": "text", "text": json.dumps(res, default=str)}], "isError": "error" in res}
    raise KeyError(method)


def main():
    db.configure()
    user = db.owner()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            _out({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if "id" not in msg:  # notification
            continue
        try:
            _out({"jsonrpc": "2.0", "id": msg["id"], "result": handle(msg, user)})
        except KeyError:
            _out({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "Method not found"}})
        except Exception as e:  # pragma: no cover
            _out({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}})


if __name__ == "__main__":
    main()
