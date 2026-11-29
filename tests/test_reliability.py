"""Off-loop work, streamed packet checks, private backups, compact listings, and idempotency under concurrency."""
import io
import json
import os
import stat
import threading
import zipfile

import pytest

from receipt_ledger import backups, config, db, packet
from tests.conftest import H, make_image, onboard


def test_packet_check_streams_members(client, monkeypatch):
    onboard(client)
    pid = client.get("/api/state").json()["active_project_id"]
    client.post("/api/entries", json={"kind": "mileage", "date": "2026-11-05", "miles": "10"}, headers=H)
    z = client.get(f"/api/projects/{pid}/export/zip").content
    read_whole = []
    real = zipfile.ZipFile.read
    monkeypatch.setattr(zipfile.ZipFile, "read", lambda self, name, pwd=None: (read_whole.append(name),
                                                                               real(self, name, pwd))[1])
    v = client.post("/api/verify", files={"file": ("p.zip", z, "application/zip")}, headers=H).json()
    assert v["ok"] and read_whole == ["manifest.json"]          # everything else went through the 1 MB reader
    # a file object works as well as bytes (that's what the endpoint passes)
    assert packet.verify_zip(io.BytesIO(z))["ok"]


def test_packet_check_refuses_bombs(client, monkeypatch):
    onboard(client)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({"lines": []}))
        zf.writestr("big.bin", b"\0" * (3 * 1024 * 1024))
    monkeypatch.setattr(packet, "VERIFY_MAX_UNPACKED", 1024 * 1024)
    r = client.post("/api/verify", files={"file": ("p.zip", buf.getvalue(), "application/zip")}, headers=H)
    assert r.status_code == 400 and "too large" in r.json()["error"]
    monkeypatch.setattr(packet, "VERIFY_MAX_ZIP", 100)
    r = client.post("/api/verify", files={"file": ("p.zip", buf.getvalue(), "application/zip")}, headers=H)
    assert r.status_code == 400 and "can't be checked" in r.json()["error"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_backups_are_private(client):
    if db.is_pg():
        pytest.skip("PostgreSQL is backed up by point-in-time recovery")
    onboard(client)
    p = backups.make_backup()
    full = backups.make_backup(full=True)
    for f in (p, full):
        assert stat.S_IMODE(f.stat().st_mode) == 0o600, f
    assert stat.S_IMODE(db.paths.backups.stat().st_mode) == 0o700
    # copies left readable by an older version are tightened at start-up
    os.chmod(p, 0o644)
    os.chmod(db.paths.backups, 0o755)
    config.private(db.paths.backups)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and stat.S_IMODE(db.paths.backups.stat().st_mode) == 0o700


def test_listing_columns_round_trip_and_compress(client):
    onboard(client)
    for i in range(30):
        client.post("/api/entries", json={"kind": "mileage", "date": "2026-11-05", "miles": str(i + 1)}, headers=H)
    client.post("/api/uploads", files={"file": ("2026-11-05_shop_4.00.jpg", make_image("x"), "image/jpeg")}, headers=H)
    plain = client.get("/api/entries?project=all", headers={"accept-encoding": "identity"})
    cols = client.get("/api/entries?project=all&view=columns", headers={"accept-encoding": "gzip"})
    assert cols.headers["content-encoding"] == "gzip" and plain.headers["x-total-count"] == "31"
    t = cols.json()
    back = [dict(zip(t["shapes"][r[0]], r[1:])) for r in t["rows"]]
    assert back == plain.json()            # exact, nulls and nesting included
    assert len(json.dumps(t)) < len(plain.content) * 0.6


def test_simultaneous_retries_do_the_work_once(client):
    onboard(client)
    img = make_image("once")
    results = []

    def send():
        r = client.post("/api/uploads", headers={**H, "Idempotency-Key": "same-key"},
                        files={"file": ("2026-11-05_a_9.00.jpg", img, "image/jpeg")})
        results.append((r.status_code, r.json()))
    ts = [threading.Thread(target=send) for _ in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert {s for s, _ in results} == {200} and len({json.dumps(b, sort_keys=True) for _, b in results}) == 1
    assert db.conn().execute("SELECT count(*) AS n FROM ledger_entries").fetchone()["n"] == 1


def test_a_failed_first_attempt_frees_its_key(client):
    onboard(client)
    bad = client.post("/api/projects", json={"title": "  "}, headers={**H, "Idempotency-Key": "k2"})
    assert bad.status_code == 400
    ok = client.post("/api/projects", json={"title": "Second try"}, headers={**H, "Idempotency-Key": "k2"})
    assert ok.status_code == 200 and ok.json()["title"] == "Second try"
