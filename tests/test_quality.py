"""Proof-of-quality suite (spec items 87, 89, 90): database constraints and REC sequences under concurrency, fault
injection (crashed workers, repeated uploads and webhooks, OCR timeouts, stale edits), export safety, and sealed
versions that never change once submitted."""
import csv
import hashlib
import hmac
import io
import json
import re
import threading
import zipfile

import pytest
from pypdf import PdfReader

from receipt_ledger import audit, db, jobs, ledger, money, packet, projects
from tests.conftest import webhook_headers, A, H, make_image, onboard

LETTERS = "abcdefghijklmnopqrstuvwxyz"


def word(n):
    out = ""
    while True:
        n, r = divmod(n, 26)
        out += LETTERS[r]
        if not n:
            return out


def line(project_id, n, total=1000, **extra):
    return ledger.add_line("missing", {"vendor": f"Vendor {word(n)}", "txn_date": "2026-11-05", "total_cents": total,
                                       "missing_reason": "test", "project_id": project_id, **extra}, A)


# ---------------------------------------------------------------- 87: REC sequences under concurrency
def test_rec_numbers_never_collide_under_concurrent_inserts(app_db, owner, project):
    errors, n_threads, per = [], 6, 8

    def work(k):
        try:
            for i in range(per):
                line(project["id"], k * 100 + i)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=work, args=(k,)) for k in range(n_threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors, errors
    recs = sorted(r["rec_no"] for r in app_db.execute("SELECT rec_no FROM ledger_entries WHERE project_id=?",
                                                      (project["id"],)))
    assert recs == list(range(1, n_threads * per + 1))           # unique and contiguous: no gaps, no repeats
    assert app_db.execute("SELECT rec_seq FROM projects WHERE id=?", (project["id"],)).fetchone()["rec_seq"] == len(recs)


def test_mixed_readers_and_writers_never_see_database_is_locked(app_db, owner, project):
    """Threads interleaving half-read queries with writes (the WAL pattern that used to fail with "database is
    locked" instead of waiting) all finish."""
    for i in range(10):
        line(project["id"], 500 + i)
    errors = []

    def work(k):
        try:
            for i in range(12):
                rows = ledger.list_entries(project=str(project["id"]))
                cur = db.conn().execute("SELECT id FROM ledger_entries ORDER BY id")
                first = cur.fetchone()                              # deliberately leave the rest unread
                ledger.update_entry(rows[(k + i) % len(rows)]["id"], {"note": f"t{k}-{i}"}, A)
                line(project["id"], 1000 + k * 100 + i)
                assert first
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    ts = [threading.Thread(target=work, args=(k,)) for k in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors, errors[:3]


def test_duplicate_rec_number_refused_by_the_database(app_db, owner, project):
    e = line(project["id"], 1)
    with pytest.raises(db.integrity_errors()):
        app_db.execute("UPDATE ledger_entries SET rec_no=? WHERE id<>? AND project_id=?", (e["rec_no"], e["id"],
                                                                                           project["id"]))
        app_db.execute("INSERT INTO ledger_entries(org_id,project_id,rec_no,kind,total_cents,created_at,updated_at) "
                       "VALUES(1,?,?,'receipt',1,'x','x')", (project["id"], e["rec_no"]))


# ---------------------------------------------------------------- 87: the constraint matrix
def test_constraint_matrix(app_db, owner, project):
    """Every guard the database itself enforces, attempted with raw SQL (as if the app had a bug)."""
    r = ledger.ingest(make_image("matrix"), "2026-11-05_staples_27.48.jpg", A)
    eid = r["entry_id"]
    ledger.update_entry(eid, {"vendor": "Staples Downtown", "txn_date": "2026-11-05", "total": "27.48"}, A)
    ledger.set_allocations(eid, [{"category_key": "supplies", "amount_cents": 2000},
                                 {"category_key": "meals", "amount_cents": 748, "allocation_type": "personal"}], A)
    ledger.verify_entry(eid, owner, A)
    with pytest.raises(db.integrity_errors()):                    # a missing-receipt line needs a reason (CHECK)
        app_db.execute("INSERT INTO ledger_entries(org_id,project_id,kind,total_cents,created_at,updated_at) "
                       "VALUES(1,?,'missing',5,'x','x')", (project["id"],))
    projects.submit_project(project["id"], owner, A)
    for table in ("ledger_allocations", "entry_page_links", "entry_fields"):   # every attempt has rows to hit
        assert app_db.execute(f"SELECT count(*) AS n FROM {table} WHERE entry_id=?", (eid,)).fetchone()["n"], table
    for table in ("project_versions", "packet_entry_snapshots", "audit_events"):
        assert app_db.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"], table
    attempts = [
        ("UPDATE ledger_entries SET total_cents=1 WHERE id=?", (eid,)),
        ("UPDATE ledger_entries SET deleted_at='now' WHERE id=?", (eid,)),
        ("DELETE FROM ledger_entries WHERE id=?", (eid,)),
        ("INSERT INTO ledger_entries(org_id,project_id,kind,total_cents,created_at,updated_at) VALUES(1,?,'receipt',5,'x','x')",
         (project["id"],)),
        ("UPDATE ledger_allocations SET amount_cents=1 WHERE entry_id=?", (eid,)),
        ("DELETE FROM ledger_allocations WHERE entry_id=?", (eid,)),
        ("INSERT INTO ledger_allocations(entry_id,amount_cents,category_key,allocation_type,ord,created_at) "
         "VALUES(?,1,'meals','business',9,'x')", (eid,)),
        ("DELETE FROM entry_page_links WHERE entry_id=?", (eid,)),
        ("UPDATE entry_fields SET value='x' WHERE entry_id=?", (eid,)),
        ("UPDATE project_versions SET seal='forged'", ()),
        ("UPDATE project_versions SET total_cents=1", ()),
        ("DELETE FROM project_versions", ()),
        ("UPDATE packet_entry_snapshots SET snapshot='{}'", ()),
        ("DELETE FROM packet_entry_snapshots", ()),
        ("UPDATE audit_events SET data='{}'", ()),
        ("DELETE FROM audit_events", ()),
    ]
    failed_open = []
    for sql, args in attempts:
        try:
            with db.tx(app_db):
                n = app_db.execute(sql, args).rowcount
        except db.integrity_errors() as e:
            assert db.guard_message(e), sql
            continue
        if n:
            failed_open.append(sql)
    assert not failed_open, f"these went through on a locked project: {failed_open}"
    assert audit.verify()["ok"]


# ---------------------------------------------------------------- 89: fault injection
def test_worker_crash_mid_batch_recovers_without_duplicates(client, fake_port):
    """Five receipts queued; the worker dies holding two of them. A restart puts them back; each is read once."""
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}"}, headers=H)
    ids = [client.post("/api/uploads", files=[("file", (f"2026-11-0{i}_r.jpg", make_image(f"crash{i}"), "image/jpeg"))],
                       headers=H).json()[0]["entry_id"] for i in range(1, 6)]
    c = db.conn()
    with db.tx(c):   # a crash: two jobs left 'running' by a worker that no longer exists, claimed long ago
        c.execute("UPDATE jobs SET status='running', locked_by='dead-worker', locked_at='2000-01-01T00:00:00+00:00' "
                  "WHERE id IN (SELECT id FROM jobs WHERE kind='read' ORDER BY id LIMIT 2)")
    jobs.run_pending()
    stuck = c.execute("SELECT count(*) AS n FROM jobs WHERE status='running'").fetchone()["n"]
    assert stuck == 2                                              # not touched until recovery
    assert jobs.recover_stale() == 2
    jobs.run_pending()
    for eid in ids:
        e = client.get(f"/api/entries/{eid}").json()
        assert e["ai_state"] == "done", e["ai_state"]
    n_lines = c.execute("SELECT count(*) AS n FROM ledger_entries WHERE deleted_at IS NULL").fetchone()["n"]
    assert n_lines == 5
    per_entry = c.execute("SELECT entry_id, count(*) AS n FROM extractions GROUP BY entry_id").fetchall()
    assert all(r["n"] == 1 for r in per_entry) and len(per_entry) == 5


def test_duplicate_upload_completions_make_one_line(client):
    onboard(client)
    img = make_image("same-key")
    hdr = {**H, "Idempotency-Key": "up-123"}
    results = []

    def send():
        results.append(client.post("/api/uploads", files=[("file", ("2026-11-05_a.jpg", img, "image/jpeg"))],
                                   headers=hdr).json())

    ts = [threading.Thread(target=send) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len({json.dumps(r, sort_keys=True) for r in results}) == 1      # every retry got the same answer
    c = db.conn()
    assert c.execute("SELECT count(*) AS n FROM ledger_entries").fetchone()["n"] == 1
    # the same file again without a key is recognised before it inflates the total
    again = client.post("/api/uploads", files=[("file", ("copy.jpg", img, "image/jpeg"))], headers=H).json()[0]
    e = client.get(f"/api/entries/{again['entry_id']}").json()
    assert e["status"] == "dup" and e["claim_cents"] == 0


def test_repeated_email_webhook_files_once(client):
    onboard(client)
    info = client.get("/api/inbound/secret").json()
    body = json.dumps({"message_id": "<abc@mail>", "subject": "Your receipt", "from": "shop@example.com",
                       "attachments": [{"filename": "receipt.jpg", "content_type": "image/jpeg",
                                        "content_base64": __import__("base64").b64encode(make_image("hook")).decode()}]}).encode()
    for _ in range(3):
        r = client.post(f"/api/inbound/{info['token']}", content=body,
                        headers=webhook_headers(info["secret"], body))
        assert r.status_code == 200, r.text
    assert db.conn().execute("SELECT count(*) AS n FROM ledger_entries").fetchone()["n"] == 1
    bad = client.post(f"/api/inbound/{info['token']}", content=body,
                      headers={"Content-Type": "application/json", "X-RL-Signature": "sha256=" + "0" * 64})
    assert bad.status_code in (401, 403)
    # timestamped signatures: fresh is accepted, a captured one replayed after five minutes is refused
    import time
    from receipt_ledger import importers
    now = int(time.time())
    signed = lambda ts: "sha256=" + hmac.new(info["secret"].encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()  # noqa: E731
    assert importers.check_signature(body, signed(now), info["secret"], timestamp=str(now))
    assert not importers.check_signature(body, signed(now - 301), info["secret"], timestamp=str(now - 301))
    bare = "sha256=" + hmac.new(info["secret"].encode(), body, hashlib.sha256).hexdigest()
    assert not importers.check_signature(body, bare, info["secret"], require_timestamp=True)
    old = client.post(f"/api/inbound/{info['token']}", content=body, headers={
        "Content-Type": "application/json", "X-RL-Signature": signed(now - 3600), "X-RL-Timestamp": str(now - 3600)})
    assert old.status_code == 401


def test_ocr_timeout_retries_then_dead_letters_then_replays(client, fake_port, monkeypatch):
    from tests import fake_gemini
    monkeypatch.setenv("RL_GEMINI_TIMEOUT", "0.3")
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}"}, headers=H)
    fake_gemini.FAULTS.update(delay=1.0)
    try:
        eid = client.post("/api/uploads", files=[("file", ("2026-11-05_slow.jpg", make_image("slow"), "image/jpeg"))],
                          headers=H).json()[0]["entry_id"]
        c = db.conn()
        for _ in range(6):
            jobs.run_pending()
            with db.tx(c):
                c.execute("UPDATE jobs SET run_after='2000-01-01T00:00:00+00:00' WHERE status='queued'")
        dead = client.get("/api/jobs", params={"status": "dead"}).json()["jobs"]
        assert dead and dead[0]["kind"] == "read" and "Couldn't reach Gemini" in (dead[0]["last_error"] or "")
        assert client.get(f"/api/entries/{eid}").json()["ai_state"] == "error"
    finally:
        fake_gemini.FAULTS.update(delay=0.0)
    monkeypatch.setenv("RL_GEMINI_TIMEOUT", "30")       # the provider is back (its backlog drains in a moment)
    assert client.post("/api/jobs/replay-dead", json={}, headers=H).json()["replayed"] >= 1
    jobs.run_pending()
    e = client.get(f"/api/entries/{eid}").json()
    assert e["ai_state"] == "done" and e["vendor"] == "Powell's Books"
    assert db.conn().execute("SELECT count(*) AS n FROM ledger_entries").fetchone()["n"] == 1


def test_stale_if_match_is_refused_with_the_current_row(client):
    onboard(client)
    eid = client.post("/api/uploads", files=[("file", ("2026-11-05_x.jpg", make_image("stale"), "image/jpeg"))],
                      headers=H).json()[0]["entry_id"]
    v = client.get(f"/api/entries/{eid}").json()["row_version"]
    assert client.patch(f"/api/entries/{eid}", json={"note": "first"}, headers={**H, "If-Match": f'"v{v}"'}).status_code == 200
    r = client.patch(f"/api/entries/{eid}", json={"note": "second"}, headers={**H, "If-Match": f'"v{v}"'})
    assert r.status_code == 412 and r.json()["detail"]["note"] == "first"


# ---------------------------------------------------------------- 90: export safety
NASTY = ["=HYPERLINK(\"http://evil\",\"x\")", "+SUM(A1:A9)", "-2+3", "@cmd|' /C calc'!A0", "\t=1+1", "\r=2",
         "../../etc/passwd", 'CON:<>|?*"\\name', "Café, \"quoted\"\nnewline"]


def test_exports_neutralise_formulas_and_sanitise_names(app_db, owner, project):
    for i, v in enumerate(NASTY):
        e = line(project["id"], i, total=1000 + i, purpose=v)
        ledger.update_entry(e["id"], {"vendor": v}, A)
    rows = list(csv.reader(io.StringIO(packet.csv_rows(project["id"]))))
    head, body = rows[0], rows[1:-1]
    for r in body:
        for cell in r:
            assert not cell or cell[0] not in "=+-@\t\r", f"formula-like cell left live: {cell!r}"
    vendors = [r[head.index("vendor")] for r in body]
    assert any(v.startswith("'=HYPERLINK") for v in vendors) and any("Café" in v for v in vendors)
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(packet.xlsx_bytes(project["id"]))).active
    for row in ws.iter_rows(min_row=2):
        for cell in row:   # the only formula is the totals row Excel computes from the numeric amount cells
            if cell.data_type == "f":
                assert re.fullmatch(r"=SUMIFS?\([A-Z]+\d+:[A-Z]+\d+(,[A-Z]+\d+:[A-Z]+\d+,\"<>split\")?\)", cell.value), \
                    f"a formula got into the workbook: {cell.coordinate}={cell.value!r}"
    path, *_ = packet.build_zip(project["id"])
    with zipfile.ZipFile(path) as z:
        for n in z.namelist():
            assert ".." not in n and "\\" not in n and not n.startswith("/"), n
            assert not re.search(r'[<>:"|?*\x00-\x1f]', n), n
            assert n.count("/") <= 1, n


def test_pdf_bookmarks_and_links_land_on_the_right_appendix_page(app_db, owner, project):
    for i in range(3):
        r = ledger.ingest(make_image(f"pg{i}", seed=i), f"2026-11-0{i + 1}_shop{word(i)}_{10 + i}.00.jpg", A)
        ledger.update_entry(r["entry_id"], {"vendor": f"Shop {word(i)}", "txn_date": f"2026-11-0{i + 1}",
                                            "total": f"{10 + i}.00"}, A)
    line(project["id"], 50, total=999)                     # a missing-receipt line gets an affidavit page
    pdf, *_ = packet.build_pdf(project["id"])
    rd = PdfReader(io.BytesIO(pdf))
    texts = [pg.extract_text() or "" for pg in rd.pages]
    items = rd.outline[1]
    assert len(items) == 4
    for item in items:
        rec = item.title.split()[0]
        pno = rd.get_destination_page_number(item)
        assert f"{rec} " in texts[pno] and "Page 1 of" in texts[pno], (rec, pno, texts[pno][:200])
    # the summary's row links go to the same pages as the bookmarks
    targets = set()
    for pg in rd.pages[:2]:
        for a in pg.get("/Annots") or []:
            a = a.get_object()
            if a.get("/Dest") is not None:
                d = a["/Dest"]
                targets.add(rd.get_page_number(d[0].get_object()) if hasattr(d[0], "get_object") else d[0])
    assert targets >= {rd.get_destination_page_number(i) for i in items}


# ---------------------------------------------------------------- 90: sealed versions never change
def test_version_one_survives_reopen_and_resubmit(app_db, owner, project):
    a = line(project["id"], 1, total=1500)
    b = line(project["id"], 2, total=2500)
    for e in (a, b):
        ledger.verify_entry(e["id"], owner, A)
    projects.submit_project(project["id"], owner, A)
    v1 = app_db.execute("SELECT * FROM project_versions WHERE project_id=? AND version=1", (project["id"],)).fetchone()
    snaps = "SELECT * FROM packet_entry_snapshots WHERE project_id=? AND version=1 ORDER BY id"
    snap1 = [dict(r) for r in app_db.execute(snaps, (project["id"],))]
    csv1 = packet.csv_rows(project["id"], version=1)
    projects.reopen_project(project["id"], owner, A)
    ledger.update_entry(a["id"], {"total": "15.75"}, A)
    ledger.delete_entry(b["id"], A)
    c3 = line(project["id"], 3, total=400)
    for e in (a, c3):
        ledger.verify_entry(e["id"], owner, A)
    projects.submit_project(project["id"], owner, A)
    v1_after = app_db.execute("SELECT * FROM project_versions WHERE id=?", (v1["id"],)).fetchone()
    snap1_after = [dict(r) for r in app_db.execute(snaps, (project["id"],))]
    assert dict(v1) == dict(v1_after) and snap1 == snap1_after
    assert packet.csv_rows(project["id"], version=1) == csv1          # version 1 still exports byte for byte
    assert v1["total_cents"] == 4000
    v2 = app_db.execute("SELECT * FROM project_versions WHERE project_id=? AND version=2", (project["id"],)).fetchone()
    assert v2["total_cents"] == 1575 + 400 and v2["seal"] != v1["seal"]
    d = projects.version_diff(project["id"], 2)
    assert len(d["removed"]) == 1 and len(d["changed"]) == 1 and len(d["added"]) == 1
    voids = projects.get_project(project["id"])["voids"]
    assert [v["rec"] for v in voids] == ["REC-002"]                  # the deleted line's number is never reused
    assert money.to_cents(list(csv.reader(io.StringIO(packet.csv_rows(project["id"]))))[-1][8]) == 1975
