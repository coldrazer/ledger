"""Retention never removes what a packet, a submitted project or another line still relies on, shows what it would
do before doing it, and does clean up what it should. Also the Wi-Fi certificate (tls.py)."""
import os
import stat

import pytest

from receipt_ledger import audit, db, ledger, projects, retention, storage, tls
from tests.conftest import A, make_image, onboard

OLD = "2020-01-01T00:00:00+00:00"


def _line(pid, tag, data=None):
    r = ledger.ingest(data or make_image(tag), f"2026-11-05_{tag}_12.00.jpg", A, project_id=pid)
    return r["entry_id"], r["sha"]


def _forget(eid):
    """Delete a line and pretend it happened long ago."""
    ledger.delete_entry(eid, A)
    with db.tx():
        db.conn().execute("UPDATE ledger_entries SET deleted_at=? WHERE id=?", (OLD, eid))


@pytest.fixture()
def world(client):
    onboard(client)
    owner = db.owner()
    draft = projects.create_project("Draft trip", A)["id"]
    sent = projects.create_project("Approved trip", A)["id"]
    return {"owner": dict(owner), "draft": draft, "sent": sent}


def test_only_old_unreferenced_lines_go(world):
    old, old_sha = _line(world["draft"], "old")
    recent, _ = _line(world["draft"], "recent")
    shared_a, shared_sha = _line(world["draft"], "shared")
    ledger.delete_entry(recent, A)                        # deleted today: kept for the grace period
    _forget(old)
    # a line deleted from a project that was later submitted and approved stays (the database also refuses any
    # change to a locked project's lines, so retention couldn't remove it even by mistake)
    kept, kept_sha = _line(world["sent"], "approved")
    _line(world["sent"], "live")
    _forget(kept)
    projects.submit_project(world["sent"], world["owner"], A, force=True)
    projects.decide_project(world["sent"], "approved", world["owner"], A)
    # a second line still uses the shared file, so the file stays even though one line goes
    dupe = ledger.add_line("missing", {"project_id": world["draft"], "txn_date": "2026-11-05", "vendor": "x",
                                       "total": "1.00", "missing_reason": "lost it"}, A)
    with db.tx():
        db.conn().execute("UPDATE ledger_entries SET display_sha=? WHERE id=?", (shared_sha, dupe["id"]))
    _forget(shared_a)
    p = retention.plan()
    assert set(p["entries"]) == {old, shared_a}
    assert p["files"] == [old_sha]                        # not the shared one, not the approved one
    assert kept not in p["entries"] and kept_sha not in p["files"]


def test_plan_is_a_dry_run_and_apply_does_it(world):
    old, sha = _line(world["draft"], "gone")
    _forget(old)
    key = db.conn().execute("SELECT storage_key FROM source_files WHERE sha256=?", (sha,)).fetchone()["storage_key"]
    assert retention.plan()["entries"] == [old]
    assert db.conn().execute("SELECT 1 FROM ledger_entries WHERE id=?", (old,)).fetchone()   # nothing changed yet
    assert storage.get().exists(key)
    with db.tx():
        c = db.conn()
        c.execute("INSERT INTO sessions(token_hash,user_id,org_id,created_at,expires_at) VALUES('x',?,?,?,?)",
                  (world["owner"]["id"], db.current_org.get(), OLD, OLD))
        c.execute("INSERT INTO idempotency_keys(key,method,path,request_hash,status_code,response,created_at) "
                  "VALUES('old','POST','/x','h',200,'{}',?)", (OLD,))
    out = retention.apply()
    c = db.conn()
    assert out["entries"] == [old] and not c.execute("SELECT 1 FROM ledger_entries WHERE id=?", (old,)).fetchone()
    assert not c.execute("SELECT 1 FROM source_files WHERE sha256=?", (sha,)).fetchone()
    assert not storage.get().exists(key)
    assert not c.execute("SELECT 1 FROM sessions WHERE token_hash='x'").fetchone()
    assert not c.execute("SELECT 1 FROM idempotency_keys WHERE key='old'").fetchone()
    assert audit.verify()["ok"]                            # the chain still checks out, with a record of the run
    assert c.execute("SELECT 1 FROM audit_events WHERE action='retention.apply'").fetchone()
    assert retention.plan()["entries"] == []               # and running it again finds nothing


def test_the_packet_logo_is_never_collected(world, client):
    old, sha = _line(world["draft"], "logo")
    with db.tx():
        db.set_setting("packet_logo_sha", sha)
    _forget(old)
    assert retention.plan()["files"] == []


def test_raw_ai_answers_are_trimmed_not_the_fields(world):
    eid, _ = _line(world["draft"], "ai")
    with db.tx():
        db.conn().execute("INSERT INTO extractions(entry_id,model,raw_json,created_at) VALUES(?,?,?,?)",
                          (eid, "gemini-3.8-flash", '{"vendor": "x"}', OLD))
    assert retention.plan()["raw_extractions"] == 1
    retention.apply()
    r = db.conn().execute("SELECT raw_json FROM extractions WHERE entry_id=?", (eid,)).fetchone()
    assert r["raw_json"] == "{}" and db.conn().execute("SELECT 1 FROM ledger_entries WHERE id=?", (eid,)).fetchone()


def test_retention_endpoint_shows_the_plan(world, client):
    old, _ = _line(world["draft"], "api")
    _forget(old)
    assert client.get("/api/retention").json()["entries"] == 1


# ---------------------------------------------------------------- the Wi-Fi certificate
def test_certificate_names_this_mac_and_its_addresses(tmp_path, monkeypatch):
    from cryptography import x509
    monkeypatch.setattr(tls.paths, "root", tmp_path)
    cert, key = tls.files(["192.168.1.20", "not-an-ip"])
    c = x509.load_pem_x509_certificate(cert.read_bytes())
    san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "192.168.1.20" in {str(a) for a in san.get_values_for_type(x509.IPAddress)}
    assert "localhost" in san.get_values_for_type(x509.DNSName)
    assert c.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    if os.name == "posix":
        assert stat.S_IMODE(key.stat().st_mode) == 0o600 and stat.S_IMODE(key.parent.stat().st_mode) == 0o700
    fp = tls.fingerprint()
    assert len(fp.split(":")) == 32
    # reused while current; a new address or a near expiry makes a new one
    assert tls.files(["192.168.1.20"]) and tls.fingerprint() == fp
    tls.files(["10.0.0.7"])
    assert tls.fingerprint() != fp
    fp2 = tls.fingerprint()
    monkeypatch.setattr(tls, "RENEW_DAYS", 400)
    tls.files(["10.0.0.7"])
    assert tls.fingerprint() != fp2


def test_no_certificate_no_fingerprint(tmp_path, monkeypatch):
    monkeypatch.setattr(tls.paths, "root", tmp_path)
    assert tls.fingerprint() == ""
