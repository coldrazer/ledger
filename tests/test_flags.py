"""Runtime feature flags and queue controls (spec item 100)."""
import base64
import json

import pytest

from receipt_ledger import ai, db, flags, gemini, jobs, ledger
from tests.conftest import webhook_headers, A, H, as_owner, make_image, onboard


@pytest.fixture(autouse=True)
def _fresh_flags(monkeypatch):
    for name in flags.FLAGS:
        monkeypatch.delenv(f"RL_FLAG_{name.upper()}", raising=False)
    flags._cache.clear()
    yield
    flags._cache.clear()


def test_where_a_flag_value_comes_from(app_db, monkeypatch):
    assert flags.resolve("auto_split") == (True, "default")
    monkeypatch.setenv("RL_FLAG_AUTO_SPLIT", "off")
    assert flags.resolve("auto_split") == (False, "environment")
    with as_owner():
        flags.set_for_everyone("auto_split", True)
    assert flags.resolve("auto_split") == (True, "everyone")
    flags.set_for_org("auto_split", False)
    assert flags.resolve("auto_split") == (False, "organization")
    flags.set_for_org("auto_split", None)
    assert flags.resolve("auto_split") == (True, "everyone")
    with pytest.raises(flags.FlagError, match="operator"):
        flags.set_for_org("ai_reading", False)
    with db.tx(app_db):   # an operator-only flag ignores an organization's value even if one is written by hand
        db.set_setting("flags", {"ai_reading": False}, app_db)
    flags._cache.clear()
    assert flags.resolve("ai_reading") == (True, "default")
    with pytest.raises(flags.FlagError, match="No flag"):
        flags.on("teleport")


def test_reading_switched_off_waits_instead_of_failing(client, fake_port):
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}"}, headers=H)
    with as_owner():
        flags.set_for_everyone("ai_reading", False)
    eid = client.post("/api/uploads", files={"file": ("2026-11-05_x_1.00.jpg", make_image("paused"), "image/jpeg")},
                      headers=H).json()[0]["entry_id"]
    jobs.run_pending()
    j = db.conn().execute("SELECT status, attempts FROM jobs WHERE kind='read'").fetchone()
    assert j["status"] == "queued" and j["attempts"] == 0                  # deferred, not burning retries
    assert "paused" in client.get(f"/api/entries/{eid}").json()["ai_error"]
    with as_owner():
        flags.set_for_everyone("ai_reading", None)
    with db.tx():
        db.conn().execute("UPDATE jobs SET run_after='2000-01-01T00:00:00+00:00' WHERE kind='read'")
    jobs.run_pending()
    assert client.get(f"/api/entries/{eid}").json()["vendor"] == "Powell's Books"


def test_ocr_fallback_switches_model_and_endpoint(client, fake_port, monkeypatch):
    onboard(client)
    dead = "http://127.0.0.1:9"   # the primary provider is down
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": dead, "ai_model_fallback": "backup-model"},
                 headers=H)
    monkeypatch.setenv("RL_AI_FALLBACK_BASE_URL", f"http://127.0.0.1:{fake_port}")
    eid = client.post("/api/uploads", files={"file": ("y.jpg", make_image("fallback"), "image/jpeg")},
                      headers=H).json()[0]["entry_id"]
    with as_owner():
        flags.set_for_everyone("ocr_fallback", True)
    ai.read(eid)
    x = db.conn().execute("SELECT model FROM extractions WHERE entry_id=?", (eid,)).fetchone()
    assert x["model"] == "backup-model" and client.get(f"/api/entries/{eid}").json()["vendor"] == "Powell's Books"


def test_email_import_switched_off_is_retried_not_lost(client):
    onboard(client)
    info = client.get("/api/inbound/secret").json()
    body = json.dumps({"message_id": "<flag@mail>", "subject": "Receipt", "attachments": [
        {"filename": "r.jpg", "content_type": "image/jpeg", "content_base64": base64.b64encode(make_image("m")).decode()}]
    }).encode()
    hdr = webhook_headers(info["secret"], body)
    assert client.patch("/api/flags", json={"inbound_email": False}, headers=H).status_code == 200
    r = client.post(f"/api/inbound/{info['token']}", content=body, headers=hdr)
    assert r.status_code == 503 and r.headers["retry-after"] == "600"
    assert db.conn().execute("SELECT count(*) AS n FROM ledger_entries").fetchone()["n"] == 0
    with pytest.raises(ledger.LedgerError, match="paused"):
        from receipt_ledger import importers
        with db.tx():
            db.set_setting("imap_user", "me@example.com")
            db.set_setting("imap_password", "pw")
        importers.imap_sync()
    client.patch("/api/flags", json={"inbound_email": None}, headers=H)
    assert client.post(f"/api/inbound/{info['token']}", content=body, headers=hdr).status_code == 200


def test_auto_split_switch(app_db, owner, project, monkeypatch):
    from tests.conftest import make_pdf_pages
    monkeypatch.setattr(gemini, "configured", lambda c=None: True)
    monkeypatch.setattr(gemini, "read_receipt", lambda *a, **k: ({"is_receipt": True, "receipt_count": 2, "vendor": "Two",
                                                                 "total": 3, "confidence": {}}, {}))
    with db.tx(app_db):
        db.set_setting("split_detect", True, app_db)
    for on, expected in ((False, 0), (True, 1)):
        flags.set_for_org("auto_split", on)
        eid = ledger.ingest(make_pdf_pages([["A 1.00"], ["B 2.00"]]), f"two-{on}.pdf", A)["entry_id"]
        ai.read(eid)
        n = app_db.execute("SELECT count(*) AS n FROM jobs WHERE kind='split_detect' AND entry_id=?", (eid,)).fetchone()["n"]
        assert n == expected


def test_flags_api_and_dead_letter_replay_for_everyone(client):
    onboard(client)
    names = {f["name"]: f for f in client.get("/api/flags").json()}
    assert names["inbound_email"]["tenant"] and not names["ai_reading"]["tenant"]
    assert client.patch("/api/flags", json={"ai_reading": False}, headers=H).status_code == 403
    assert client.patch("/api/flags", json={"auto_split": False}, headers=H).json()[3]["value"] is False
    assert db.conn().execute("SELECT count(*) AS n FROM audit_events WHERE action='flags.update'").fetchone()["n"] == 1
    c = db.conn()

    @jobs.register("flag_probe")
    def _probe(job):
        return {}

    for org in (1, 1):
        with db.use_org(org):
            j = jobs.enqueue("flag_probe")
            with db.tx(c):
                c.execute("UPDATE jobs SET status='dead' WHERE id=?", (j,))
    assert jobs.replay_dead(everywhere=True, kind="nothing-like-this") == 0
    assert jobs.replay_dead(everywhere=True, kind="flag_probe") == 2
    assert jobs.run_pending() == 2
