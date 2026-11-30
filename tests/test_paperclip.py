"""Paperclip attachments in AI pilot chat (both providers)."""
import io

H = {"x-rl": "1"}


def _onboard(client):
    r = client.post("/api/onboarding", json={"mode": "personal", "name": "Lennie", "home_currency": "USD",
                                             "first_project": {"title": "Trip", "client_name": "Acme"},
                                             "watch_folder": "/tmp/nope"}, headers=H)
    assert r.status_code == 200, r.text


def test_attachment_types_and_limits(client):
    _onboard(client)
    # AI control is off by default
    r = client.post("/api/ai/attachments", files={"file": ("x.jpg", b"123", "image/jpeg")}, headers=H)
    assert r.status_code in (400, 403), r.text
    # turn control on
    r = client.get("/api/settings", headers=H)
    assert r.status_code == 200

    # bad ext still rejected even when off — enable first then check ext
    from receipt_ledger import db, agent
    c = db.conn()
    with db.tx(c):
        db.set_setting("ai_control", "pilot", c)
    assert agent.mode() == "pilot"

    r = client.post("/api/ai/attachments", files={"file": ("evil.exe", b"MZ", "application/octet-stream")}, headers=H)
    assert r.status_code == 400, r.text
    assert "isn't accepted" in r.text

    r = client.post("/api/ai/attachments", files={"file": ("empty.jpg", b"", "image/jpeg")}, headers=H)
    assert r.status_code == 400, r.text

    r = client.post("/api/ai/attachments", files={"file": ("ok.txt", b"hello", "text/plain")}, headers=H)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["name"] == "ok.txt" and j["ext"] == ".txt" and j["size"] == 5
    assert j["id"]

    # fetch back
    r = client.get(f"/api/ai/attachments/{j['id']}", headers=H)
    assert r.status_code == 200, r.text
    assert r.content == b"hello"

    # attachment survives into chat parts via agent helper
    from receipt_ledger.agent import _attachment_parts
    parts, meta = _attachment_parts([{"id": j["id"], "name": "ok.txt", "mime": "text/plain"}])
    assert meta and meta[0]["name"] == "ok.txt"
    assert any("hello" in p.get("text", "") for p in parts)


def test_chat_requires_msg_or_attachment(client, fake_ai):
    _onboard(client)
    from receipt_ledger import db, agent
    c = db.conn()
    with db.tx(c):
        db.set_setting("ai_control", "assist", c)
    r = client.post("/api/ai/chat", json={"message": "", "conversation_id": None, "attachments": []}, headers=H)
    assert r.status_code == 400, r.text
    assert "message or attach" in r.text


def test_file_attachment_tool_registered_and_described():
    from receipt_ledger import agent
    assert "file_attachment" in agent.TOOLS
    t = agent.TOOLS["file_attachment"]
    assert t["level"] == "write"
    assert "attachment_id" in t["schema"]["properties"]
    s = agent.describe("file_attachment", {"attachment_id": "zzz"})
    assert "zzz" in s
