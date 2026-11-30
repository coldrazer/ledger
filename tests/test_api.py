"""The HTTP API: onboarding, auth, uploads (idempotent), edits (If-Match), exports, jobs, events, AI, webhook."""
import base64
import hashlib
import hmac
import io
import json
import os
import time
import zipfile

from receipt_ledger import ai, db, importers, jobs, mcp_server, migrate
from tests.conftest import H, make_image, make_pdf, make_pdf_pages, onboard


def up(client, name, data, mime="image/jpeg", **extra):
    r = client.post("/api/uploads", files={"file": (name, data, mime)}, data=extra, headers=H)
    assert r.status_code == 200, r.text
    return r.json()[0]


def test_onboarding_personal_and_csrf(client):
    st = client.get("/api/state").json()
    assert not st["onboarded"] and st["inbox_default"]
    assert client.post("/api/onboarding", json={"name": "x"}).status_code == 403  # no x-rl header
    onboard(client)
    st = client.get("/api/state").json()
    assert st["onboarded"] and st["user"]["name"] == "Lennie" and st["user"]["role"] == "owner"
    assert st["active_project_id"]
    assert client.post("/api/onboarding", json={"name": "again"}, headers=H).status_code == 409
    r = client.get("/api/state")
    assert r.headers["x-request-id"] and "script-src 'self'" in r.headers["content-security-policy"]


def test_business_login_and_reviewer_flow(client):
    onboard(client, mode="business", pin="1357", reviewer={"name": "Sam", "pin": "2468"})
    client.cookies.clear()
    st = client.get("/api/state").json()
    assert st["needs_login"] and {u["name"] for u in st["users"]} == {"Lennie", "Sam"}
    lennie = next(u for u in st["users"] if u["name"] == "Lennie")
    sam = next(u for u in st["users"] if u["name"] == "Sam")
    assert client.post("/api/login", json={"user_id": lennie["id"], "pin": "0000"}, headers=H).status_code == 401
    assert client.post("/api/login", json={"user_id": lennie["id"], "pin": "1357"}, headers=H).status_code == 200
    pid = client.get("/api/state").json()["active_project_id"]
    eid = up(client, "2026-11-03_lyft_38.12.jpg", make_image("l"))["entry_id"]
    r = client.post(f"/api/projects/{pid}/submit", json={"force": True}, headers=H)
    assert r.status_code == 400 and r.json()["detail"]["blockers"][0]["code"] == "unverified"
    client.post(f"/api/entries/{eid}/verify", json={}, headers=H)
    assert client.post(f"/api/projects/{pid}/submit", json={}, headers=H).json()["status"] == "ready_for_review"
    assert client.post(f"/api/projects/{pid}/decide", json={"decision": "approved"}, headers=H).status_code == 403
    client.post("/api/logout", headers=H)
    client.post("/api/login", json={"user_id": sam["id"], "pin": "2468"}, headers=H)
    r = client.post(f"/api/projects/{pid}/decide", json={"decision": "approved"}, headers=H).json()
    assert r["status"] == "approved_locked" and r["status_label"] == "Approved & Locked"


def test_upload_edit_conflict_export_verify(client):
    onboard(client)
    pdf = make_pdf(["Hotel Lucia", "Total: $438.00"])
    h = {**H, "Idempotency-Key": "upload-1"}
    first = client.post("/api/uploads", files={"file": ("Invoice_HotelLucia_2026-11-03_438.00.pdf", pdf,
                                                        "application/pdf")}, headers=h).json()
    again = client.post("/api/uploads", files={"file": ("Invoice_HotelLucia_2026-11-03_438.00.pdf", pdf,
                                                        "application/pdf")}, headers=h)
    assert again.headers.get("idempotent-replay") == "true" and again.json() == first
    eid = first[0]["entry_id"]
    r = client.get(f"/api/entries/{eid}")
    e, etag = r.json(), r.headers["etag"]
    assert e["vendor"] == "Hotel Lucia" and e["total_cents"] == 43800 and e["rec"] == "REC-001"
    assert client.get(f"/api/files/{e['file_sha']}/thumb").status_code == 200
    assert client.get(f"/api/files/{e['file_sha']}/pages/0").headers["content-type"] == "image/jpeg"
    assert client.get(f"/api/files/{e['file_sha']}/pages").json()[0]["width"] > 0
    assert client.get(f"/api/files/{e['file_sha']}").headers["content-disposition"].startswith("attachment")
    ok = client.patch(f"/api/entries/{eid}", json={"purpose": "Client workshop"}, headers={**H, "If-Match": etag})
    assert ok.status_code == 200
    stale = client.patch(f"/api/entries/{eid}", json={"purpose": "older"}, headers={**H, "If-Match": etag})
    assert stale.status_code == 412 and stale.json()["detail"]["purpose"] == "Client workshop"
    r = client.put(f"/api/entries/{eid}/allocations", json={"allocations": [
        {"category_key": "lodging", "amount_cents": 38000}, {"category_key": "meals", "amount_cents": 5800}]}, headers=H)
    assert r.status_code == 200 and len(r.json()["allocations"]) == 2
    m = client.post("/api/entries", json={"kind": "mileage", "date": "2026-11-05", "miles": "10"}, headers=H).json()
    assert m["rec"] == "REC-002" and m["total_cents"] == 760
    pid = client.get("/api/state").json()["active_project_id"]
    z = client.get(f"/api/projects/{pid}/export/zip")
    assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
    v = client.post("/api/verify", files={"file": ("p.zip", z.content, "application/zip")}, headers=H).json()
    assert v["ok"] and len(v["lines"]) == 2
    for fmt in ("pdf", "xlsx", "quickbooks3", "xero", "generic"):
        assert client.get(f"/api/projects/{pid}/export/{fmt}").status_code == 200, fmt
    prev = client.get(f"/api/projects/{pid}/preview").json()
    assert [l["rec"] for l in prev["lines"]] == ["REC-001", "REC-002"] and prev["lines"][0]["first_page"] == 2
    assert client.post("/api/audit/verify", headers=H).json()["ok"]
    hist = client.get(f"/api/entries/{eid}/history").json()
    assert any(h["action"] == "entry.allocations" for h in hist) and hist[0]["correlation_id"]


def test_zip_upload_preflight_and_rotation(client):
    onboard(client)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a/2026-11-03_cafe_8.40.jpg", make_image("a"))
        z.writestr("b/2026-11-04_deli_12.10.jpg", make_image("b"))
        z.writestr("__MACOSX/._junk", b"x")
    r = client.post("/api/uploads", files={"file": ("batch.zip", buf.getvalue(), "application/zip")}, headers=H).json()
    assert len(r) == 2 and all(x.get("entry_id") for x in r)
    sha = hashlib.sha256(make_image("a")).hexdigest()
    known = client.post("/api/uploads/preflight", json={"shas": [sha, "0" * 64]}, headers=H).json()["known"]
    assert list(known) == [sha] and known[sha]["rec"] == "REC-001"
    file_sha = r[0]["sha"]
    assert client.post(f"/api/files/{file_sha}/pages/0/rotate", json={"degrees": 90}, headers=H).json()["rotation"] == 90


def test_split_endpoint_and_bulk(client):
    onboard(client)
    pdf = make_pdf_pages([["ACME", "2026-11-03", "Total: $12.00"], ["BLUE CAB", "2026-11-04", "Total: $30.00"]])
    eid = up(client, "batch.pdf", pdf, "application/pdf")["entry_id"]
    s = client.get(f"/api/entries/{eid}/split").json()
    assert s["groups"] == [[0], [1]]
    out = client.post(f"/api/entries/{eid}/split", json={"groups": s["groups"]}, headers=H).json()
    ids = [eid, *out["created"]]
    r = client.post("/api/entries/bulk", json={"ids": ids, "action": "verify"}, headers=H).json()
    assert r["done"] == 2
    assert all(e["verification_status"] == "verified" for e in client.get("/api/entries").json())


def test_reconcile_endpoints(client):
    onboard(client)
    up(client, "lyft_2026-11-03_38.12.jpg", make_image("l"))
    csv = b"Date,Description,Amount\n11/03/2026,LYFT *RIDE,-38.12\n11/04/2026,MYSTERY CAFE,-9.00\n"
    r = client.post("/api/reconcile/import", files={"file": ("card.csv", csv, "text/csv")}, headers=H).json()
    assert r["matched"] == 1
    lid = client.get("/api/reconcile").json()["unmatched"][0]["id"]
    m = client.post(f"/api/reconcile/lines/{lid}/missing", json={"reason": "Lost it"}, headers=H).json()
    assert m["kind"] == "missing" and m["missing_reason"] == "Lost it"


def test_watch_folder_import_and_email_parsing(client):
    onboard(client)
    inbox = db.paths.root / "Inbox"
    inbox.mkdir(exist_ok=True)
    f = inbox / "2026-11-05_staples_27.48.jpg"
    f.write_bytes(make_image("staples"))
    old = time.time() - 30
    os.utime(f, (old, old))
    res = importers.scan_folders()
    assert res["new"] == 1 and not f.exists() and list((inbox / "Filed").rglob("*.jpg"))
    assert importers.scan_folders()["new"] == 0
    e = client.get("/api/entries").json()[0]
    assert e["file"]["channel"] == "folder"
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"] = "Figma <billing@figma.com>"
    m["Date"] = "Wed, 04 Nov 2026 10:00:00 -0800"
    m["Subject"] = "Your receipt"
    m["Message-ID"] = "<abc@figma.com>"
    m.set_content("Thanks! Total: $45.00")
    m.add_attachment(make_pdf(["Figma", "Total: $45.00"]), maintype="application", subtype="pdf",
                     filename="figma-invoice.pdf")
    atts, meta = importers.message_parts(m.as_bytes())
    assert meta["vendor"] == "Figma" and meta["date"] == "2026-11-04" and atts[0][0] == "figma-invoice.pdf"


def test_inbound_email_webhook(client):
    onboard(client)
    info = client.get("/api/inbound/secret").json()
    p = client.get("/api/projects").json()[0]
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"] = "Uber Receipts <noreply@uber.com>"
    m["Message-ID"] = "<trip-1@uber.com>"
    m["Subject"] = "Your Tuesday trip"
    m.set_content("Total: $23.10")
    m.add_attachment(make_pdf(["Uber", "Total: $23.10"]), maintype="application", subtype="pdf", filename="trip.pdf")
    body = json.dumps({"raw": base64.b64encode(m.as_bytes()).decode()}).encode()
    bare = "sha256=" + hmac.new(info["secret"].encode(), body, hashlib.sha256).hexdigest()
    # a signature without a time could be replayed forever, so it's refused even when correct
    assert client.post(f"/api/inbound/{p['email_token']}", content=body, headers={"X-RL-Signature": bare}
                       ).status_code == 401
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(info["secret"].encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    signed = {"X-RL-Signature": sig, "X-RL-Timestamp": ts}
    assert client.post(f"/api/inbound/{p['email_token']}", content=body,
                       headers={"X-RL-Signature": "sha256=bad", "X-RL-Timestamp": ts}).status_code == 401
    r = client.post(f"/api/inbound/{p['email_token']}", content=body, headers=signed).json()
    assert len(r["entries"]) == 1
    e = client.get(f"/api/entries/{r['entries'][0]}").json()
    assert e["project_id"] == p["id"] and e["file"]["channel"] == "webhook"
    again = client.post(f"/api/inbound/{p['email_token']}", content=body, headers=signed).json()
    assert again["duplicate"]
    assert client.post("/api/inbound/nope-nope-nope", content=body, headers=signed).status_code == 404


def test_ai_reading_boxes_search_pilot(client, fake_port):
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}",
                                        "ai_control": "assist"}, headers=H)
    t = client.post("/api/settings/ai/test", json={}, headers=H).json()
    assert t["read"] == "gemini-3.8-flash" and t["embed"] == "gemini-embedding-2"
    eid = up(client, "scan_0042.jpg", make_image("faded"))["entry_id"]
    assert client.get(f"/api/entries/{eid}").json()["ai_state"] == "queued"
    assert jobs.run_pending() >= 1
    e = client.get(f"/api/entries/{eid}").json()
    assert e["vendor"] == "Powell's Books" and e["total_cents"] == 1850 and e["math_status"] == "ok"
    assert e["fields"]["total_cents"]["box"] == [0.56, 0.64, 0.36, 0.05] and "Check category, date" in e["reasons"]
    x = client.get(f"/api/entries/{eid}/extraction").json()
    assert x["fields"]["vendor"] == "Powell's Books" and x["tokens_in"] == 900
    usage = client.get("/api/usage").json()
    read = next(r for r in usage["rows"] if r["kind"] == "ai_read")
    assert read["pages"] == 1 and read["tokens_in"] == 900 and usage["pages_today"] == 1
    # a person's edits are never overwritten by a later read
    client.patch(f"/api/entries/{eid}", json={"vendor": "Powell's City of Books"}, headers=H)
    ai.read(eid)
    e = client.get(f"/api/entries/{eid}").json()
    assert e["vendor"] == "Powell's City of Books" and e["fields"]["vendor"]["source"] == "user"
    hits = client.get("/api/search/semantic", params={"q": "field guide book"}).json()
    assert hits and hits[0]["id"] == eid
    assert client.get("/api/search", params={"q": "powell"}).json()[0]["id"] == eid
    img = make_image("dup")
    for n in ("lyft_2026-11-03_38.12.jpg", "lyft_2026-11-03_38.12 (1).jpg"):
        client.post("/api/uploads", files={"file": (n, img, "image/jpeg")}, headers=H)
    jobs.run_pending()
    r = client.post("/api/ai/chat", json={"message": "Delete the duplicate receipts"}, headers=H).json()
    assert r["pending"] and "Delete" in r["pending"]["summary"]
    cid = r["conversation_id"]
    r = client.post("/api/ai/resolve", json={"conversation_id": cid, "approve": True}, headers=H).json()
    assert r["pending"] is None and "Deleted 1" in r["transcript"][-1]["text"]
    convs = client.get("/api/ai/conversations").json()
    assert convs and convs[0]["id"] == cid and "duplicate" in convs[0]["title"]
    assert client.get("/api/overview").json()["dups"] == 0
    actor = db.conn().execute("SELECT actor FROM audit_events WHERE action='entry.delete'").fetchone()["actor"]
    assert actor.startswith("ai:gemini-3.8-flash|user:")
    client.patch("/api/settings", json={"ai_control": "off"}, headers=H)
    assert client.post("/api/ai/chat", json={"message": "hi"}, headers=H).status_code == 403


def test_jobs_retry_dead_letter_and_controls(client, fake_port):
    from tests import fake_gemini
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}"},
                 headers=H)
    fake_gemini.FAULTS.update(fail_next=50)
    eid = up(client, "2026-11-05_x.jpg", make_image("retry"))["entry_id"]
    client.post("/api/queue/pause", json={}, headers=H)
    assert jobs.run_pending() == 0
    client.post("/api/queue/resume", json={}, headers=H)
    c = db.conn()
    for _ in range(6):  # each attempt fails; make the retry due now instead of waiting out the backoff
        jobs.run_pending()
        with db.tx(c):
            c.execute("UPDATE jobs SET run_after='2000-01-01T00:00:00+00:00' WHERE status='queued'")
    dead = client.get("/api/jobs", params={"status": "dead"}).json()["jobs"]
    assert dead and dead[0]["kind"] == "read" and dead[0]["attempts"] == 4
    assert client.get(f"/api/entries/{eid}").json()["ai_state"] == "error"
    fake_gemini.FAULTS.update(fail_next=0)
    assert client.post(f"/api/jobs/{dead[0]['id']}/retry", headers=H).json()["ok"]
    jobs.run_pending()
    assert client.get(f"/api/entries/{eid}").json()["ai_state"] == "done"


def test_events_stream_and_download_links(client):
    onboard(client)
    eid = up(client, "2026-11-03_shop_10.00.jpg", make_image("ev"))["entry_id"]
    recent = client.get("/api/events/recent").json()
    assert any(e["type"] == "upload" and e["data"]["entry_id"] == eid for e in recent)
    pid = client.get("/api/state").json()["active_project_id"]
    client.post(f"/api/entries/{eid}/verify", json={}, headers=H)
    client.post(f"/api/projects/{pid}/submit", json={}, headers=H)
    jobs.run_pending()
    pk = client.get(f"/api/projects/{pid}/packets").json()[0]
    assert pk["status"] == "ready"
    link = client.post(f"/api/packets/{pk['id']}/link", json={"kind": "zip"}, headers=H).json()
    assert link["expires_in"] == 300
    client.cookies.clear()
    d = client.get(link["url"])
    assert d.status_code == 200 and d.content[:2] == b"PK"
    assert client.get(link["url"][:-2] + "00").status_code == 403


def test_backups_restore_drill_retention_sample(client):
    onboard(client)
    r = client.post("/api/sample/load", headers=H).json()
    assert r["project_id"]
    if db.is_pg():   # the hosted database is backed up by point-in-time recovery, not by the app
        r = client.post("/api/backups", json={}, headers=H)
        assert r.status_code == 400 and "point-in-time recovery" in r.json()["error"]
        assert client.get("/api/backup").status_code == 400
    else:
        rep = client.post("/api/backups", json={}, headers=H).json()
        assert rep["ok"] and rep["integrity"] == "ok" and rep["audit_chain"] and rep["counts"]["ledger_entries"] >= 10
        assert client.get("/api/backups").json()["last"]["ok"]
        b = client.get("/api/backup")
        assert b.status_code == 200 and b.content[:15] == b"SQLite format 3"
    assert client.get("/api/retention").json()["entries"] == 0
    assert client.post("/api/sample/clear", headers=H).json()["cleared"] >= 10


def test_mcp_server_protocol(client):
    onboard(client)
    with db.tx():
        db.set_setting("ai_control", "pilot")
    u = db.owner()
    init = mcp_server.handle({"method": "initialize", "id": 1, "params": {"protocolVersion": "2025-06-18"}}, u)
    assert init["protocolVersion"] == "2025-06-18" and init["serverInfo"]["name"] == "receipt-ledger"
    names = {t["name"] for t in mcp_server.handle({"method": "tools/list", "id": 2}, u)["tools"]}
    assert {"find_lines", "submit_project", "delete_lines", "split_pages"} <= names
    assert not any("approve" in n or "decide" in n for n in names)
    res = mcp_server.handle({"method": "tools/call", "id": 3, "params": {"name": "overview", "arguments": {}}}, u)
    assert res["isError"] is False and json.loads(res["content"][0]["text"])["result"]["count"] == 0


def test_security_headers_and_upload_limit(client, monkeypatch):
    from receipt_ledger import server
    onboard(client)
    monkeypatch.setattr(server, "UPLOADS_PER_MINUTE", 0)
    server._upload_log.clear()
    assert client.post("/api/uploads", headers=H, files={"file": ("a.jpg", make_image("x"), "image/jpeg")}
                       ).status_code == 429
    assert client.get("/healthz").json()["ok"] and client.get("/readyz").json()["schema"] == migrate.latest()


def test_onboarding_requires_project_and_has_no_sample(client):
    r1 = client.post("/api/onboarding", json={"mode": "personal", "name": "Lennie"}, headers=H)
    assert r1.status_code == 400
    assert not client.get("/api/state").json()["onboarded"]

    r2 = client.post("/api/onboarding", json={
        "mode": "personal",
        "name": "Lennie",
        "first_project": {"title": "   "},
    }, headers=H)
    assert r2.status_code == 400
    assert not client.get("/api/state").json()["onboarded"]

    r3 = client.post("/api/onboarding", json={
        "mode": "personal",
        "name": "Lennie",
        "first_project": {"title": "Q4 Travel"},
        "sample": True,
    }, headers=H)
    assert r3.status_code == 200, r3.text
    st = client.get("/api/state").json()
    assert st["onboarded"] is True and st["demo"] is False
    projs = client.get("/api/projects").json()
    assert len(projs) == 1
    assert projs[0]["title"] == "Q4 Travel"


def test_onboarding_demo_mode_with_real_key(client):
    r = client.post("/api/onboarding", json={
        "demo": True,
        "ai_provider": "ember",
        "ai_ember_key": "real-demo-key-9999",
        "ai_control": "assist",
    }, headers=H)
    assert r.status_code == 200, r.text
    st = client.get("/api/state").json()
    assert st["onboarded"] is True
    assert st["demo"] is True
    assert st["mode"] == "personal"
    assert st["ai"]["configured"] is True
    assert st["ai"]["provider"] == "ember"
    s = client.get("/api/settings").json()
    assert s["ai_ember_key"]["set"] is True
    assert s["ai_ember_key"]["hint"] == "…9999"
    projs = client.get("/api/projects").json()
    assert len(projs) == 1
    assert projs[0]["count"] >= 10
