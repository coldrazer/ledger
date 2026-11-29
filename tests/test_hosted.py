"""The hosted service: settings no customer may aim at the server, the private-network guard, S3 storage with
presigned uploads (moto), and two customers kept apart over HTTP (PostgreSQL row-level security)."""
import base64
import hashlib
import json
import socket
import warnings

import pytest

from receipt_ledger import db, importers, netguard, storage
from tests.conftest import H, as_owner, make_image

PW = "correct horse battery"


# ---------------------------------------------------------------- the private-network guard
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "10.0.0.5", "172.16.3.4", "192.168.1.1", "169.254.169.254",
                                  "100.64.0.1", "0.0.0.0", "::1", "::ffff:127.0.0.1", "fd00::1", "224.0.0.1"])
def test_private_addresses_are_refused(host):
    with pytest.raises(netguard.Blocked):
        netguard.check(host, 993)


def test_public_address_passes_and_connection_is_pinned():
    assert netguard.check("8.8.8.8", 993)[0][1][0] == "8.8.8.8"
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen = {}

    class Ctx:   # stands in for TLS: records the name the certificate would be checked against
        def wrap_socket(self, sock, server_hostname):
            seen["sni"] = server_hostname
            return sock

    m = netguard.PinnedIMAP4_SSL.__new__(netguard.PinnedIMAP4_SSL)
    m.host, m.ssl_context = "imap.example.com", Ctx()
    m._address = (socket.AF_INET, srv.getsockname())     # the address that was checked, not a fresh DNS answer
    sock = m._create_socket(5)
    conn, _ = srv.accept()
    assert seen["sni"] == "imap.example.com"
    for s in (sock, conn, srv):
        s.close()


# ---------------------------------------------------------------- hosted settings, in-process
@pytest.fixture()
def hosted(tmp_path, monkeypatch, db_url):
    """The app as the hosted service runs it (sign-up, secure cookies over HTTPS, locked settings)."""
    from fastapi.testclient import TestClient
    from receipt_ledger import server
    monkeypatch.setenv("RL_NO_WORKERS", "1")
    monkeypatch.setenv("RL_HOSTED", "1")
    monkeypatch.setattr(server, "HOSTED", True)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    storage.use(storage.LocalStorage())
    db.configure(tmp_path / "home", url=db_url)
    if db_url:
        monkeypatch.setenv("RL_DATABASE_URL", db_url)
    with TestClient(server.app, base_url="https://testserver") as c:
        yield c


def signup(app, email, org, mode="business"):
    app.cookies.clear()
    r = app.post("/api/signup", json={"email": email, "password": PW, "name": email.split("@")[0].title(),
                                      "org_name": org, "mode": mode}, headers=H)
    assert r.status_code == 200 and r.json()["check_email"], r.text
    assert app.get("/api/state").json()["user"] is None          # nothing works until the address is confirmed
    r = app.post("/api/signup/confirm", json={"token": mailed_token(email)}, headers=H)
    assert r.status_code == 200, r.text
    assert app.get("/api/state").json()["user"]["email"] == email
    with as_owner():
        return db.conn().execute("SELECT m.org_id FROM memberships m JOIN users u ON u.id=m.user_id WHERE u.email=?",
                                 (email,)).fetchone()["org_id"]


def mailed_token(email, kind="confirm-email"):
    """The token from the newest link mailed to this address (the log backend keeps mail in the outbox)."""
    import re
    with as_owner():
        m = db.conn().execute("SELECT body FROM outbox WHERE to_addr=? ORDER BY id DESC LIMIT 1", (email,)).fetchone()
    return re.search(rf"/{kind}\?token=([\w-]+)", m["body"]).group(1)


def test_hosted_settings_cannot_reach_the_server(hosted, tmp_path):
    signup(hosted, "avery@example.com", "Avery Co")
    for k, v in (("watch_folders", ["/etc"]), ("watch_enabled", True), ("ai_base_url", "http://169.254.169.254"),
                 ("lan_access", True)):
        r = hosted.patch("/api/settings", json={k: v}, headers=H)
        assert r.status_code == 403, (k, r.text)
    s = hosted.get("/api/settings").json()
    assert "paths" not in s and set(s["locked"]) >= {"watch_folders", "ai_base_url"}
    assert hosted.patch("/api/settings", json={**{k: s[k] for k in s["locked"] if k in s}, "org_name": "Avery & Co"},
                        headers=H).status_code == 200          # saving the page back unchanged is fine
    for host in ("127.0.0.1", "169.254.169.254", "localhost", "10.1.2.3"):
        r = hosted.patch("/api/settings", json={"imap_host": host}, headers=H)
        assert r.status_code == 400 and "private" in r.json()["error"], host
    sysinfo = hosted.get("/api/system").json()
    assert "paths" not in sysinfo and "vault_bytes" not in sysinfo and sysinfo["hosted"]
    # even a row written behind the app's back is ignored: the hosted value wins
    (tmp_path / "secret.txt").write_text("server file")
    with db.tx():
        db.conn().execute("UPDATE settings SET value=? WHERE key='watch_folders'", (json.dumps([str(tmp_path)]),))
        db.conn().execute("INSERT INTO settings(key,value,secret,updated_at) VALUES('ai_base_url','\"http://10.0.0.1\"',0,?) "
                          "ON CONFLICT(org_id,key) DO UPDATE SET value=excluded.value", (db.now(),))
    assert db.get_setting("watch_folders") == [] and "googleapis" in db.get_setting("ai_base_url")
    assert importers.scan_folders()["new"] == 0
    assert hosted.post("/api/onboarding", json={"mode": "personal", "name": "x"}, headers=H).status_code == 404
    assert hosted.post("/api/reset", json={"confirm": "DELETE EVERYTHING"}, headers=H).status_code == 404


# ---------------------------------------------------------------- S3 (moto)
@pytest.fixture(scope="module")
def s3_url():
    pytest.importorskip("flask_cors", reason="moto[server] is not installed")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        from moto.server import ThreadedMotoServer
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    srv.start()
    yield f"http://127.0.0.1:{port}"
    srv.stop()


@pytest.fixture()
def bucket(s3_url, monkeypatch):
    import boto3
    for k, v in (("AWS_ACCESS_KEY_ID", "test"), ("AWS_SECRET_ACCESS_KEY", "test"), ("AWS_DEFAULT_REGION", "us-east-1")):
        monkeypatch.setenv(k, v)
    name = "rl-" + hashlib.sha256(str(id(monkeypatch)).encode()).hexdigest()[:12]
    client = boto3.client("s3", endpoint_url=s3_url, region_name="us-east-1")
    client.create_bucket(Bucket=name)
    return storage.S3Storage(bucket=name, prefix="tenant-data", endpoint=s3_url, region="us-east-1"), client


def test_s3_storage_and_presigned_upload_policy(bucket):
    import httpx
    st, s3 = bucket
    st.put("vault/ab/abc", b"receipt bytes", "image/jpeg")
    assert st.exists("vault/ab/abc") and st.get("vault/ab/abc") == b"receipt bytes" and not st.exists("nope")
    head = s3.head_object(Bucket=st.bucket, Key="tenant-data/vault/ab/abc")
    assert head["ServerSideEncryption"] == "AES256" and head["ContentType"] == "image/jpeg"
    st.delete("vault/ab/abc")
    assert not st.exists("vault/ab/abc")

    post = st.presign_put("incoming/7/" + "a" * 64, "image/jpeg", 25 * 2**20)
    policy = json.loads(base64.b64decode(post["fields"]["policy"]))
    conds = policy["conditions"]   # what S3 itself enforces: type, size cap, encryption, the exact key
    assert ["content-length-range", 1, 25 * 2**20] in conds
    assert {"Content-Type": "image/jpeg"} in conds and {"x-amz-server-side-encryption": "AES256"} in conds
    assert {"key": "tenant-data/incoming/7/" + "a" * 64} in conds and {"bucket": st.bucket} in conds
    r = httpx.post(post["url"], data=post["fields"], files={"file": ("r.jpg", b"jpeg!", "image/jpeg")})
    assert r.status_code in (200, 201, 204) and st.get("incoming/7/" + "a" * 64) == b"jpeg!"
    from urllib.parse import parse_qs, urlsplit
    url = st.presign_get("vault/x", 'Lardo "receipt";\r\n.pdf')
    cd = parse_qs(urlsplit(url).query)["response-content-disposition"][0]
    assert cd.startswith('attachment; filename="Lardo receipt.pdf"; filename*=UTF-8\'\'') and "\r" not in cd


# ---------------------------------------------------------------- two customers over HTTP (PostgreSQL)
def test_two_hosted_customers_over_http(any_pg, tmp_path, monkeypatch, bucket):
    from fastapi.testclient import TestClient
    from receipt_ledger import server
    st, _ = bucket
    url = any_pg.fresh()
    monkeypatch.setenv("RL_NO_WORKERS", "1")
    monkeypatch.setenv("RL_HOSTED", "1")
    monkeypatch.setenv("RL_DATABASE_URL", url)
    monkeypatch.setattr(server, "HOSTED", True)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    storage.use(st)
    db.configure(tmp_path / "home", url=url)
    try:
        with TestClient(server.app, base_url="https://testserver") as app:
            got = {}
            for who, org in (("avery@example.com", "Avery Co"), ("blake@example.com", "Birch Ltd")):
                oid = signup(app, who, org)
                pid = app.post("/api/projects", json={"title": f"{org} trip"}, headers=H).json()["id"]
                data = make_image(f"receipt of {org}")
                sha = hashlib.sha256(data).hexdigest()
                pre = app.post("/api/uploads/presign", json={"files": [{"sha256": sha, "type": "image/jpeg"}]},
                               headers=H).json()
                assert pre["direct"] and pre["uploads"][0]["key"] == f"incoming/{oid}/{sha}"
                import httpx
                p = pre["uploads"][0]["post"]
                assert httpx.post(p["url"], data=p["fields"], files={"file": ("r.jpg", data, "image/jpeg")}).status_code < 300
                fin = app.post("/api/uploads/finalize", json={"project_id": pid, "uploads": [{
                    "key": pre["uploads"][0]["key"], "sha256": sha, "name": f"2026-11-05_{org.split()[0]}_27.48.jpg",
                    "type": "image/jpeg"}]}, headers=H).json()
                eid = fin[0]["entry_id"]
                assert app.get(f"/api/entries/{eid}").json()["project_id"] == pid
                got[who] = {"org": oid, "eid": eid, "sha": sha, "pid": pid, "cookie": app.cookies.get("rl_session")}
            a, b = got["avery@example.com"], got["blake@example.com"]
            assert a["org"] != b["org"]
            app.cookies.clear()
            app.cookies.set("rl_session", b["cookie"])          # Blake, from Birch Ltd, tries Avery's things
            assert [e["id"] for e in app.get("/api/entries").json()] == [b["eid"]]
            assert app.get(f"/api/entries/{a['eid']}").status_code == 404
            assert app.patch(f"/api/entries/{a['eid']}", json={"note": "mine now"}, headers=H).status_code == 404
            assert app.delete(f"/api/entries/{a['eid']}", headers=H).status_code == 404
            assert app.get(f"/api/projects/{a['pid']}").status_code == 404
            for path in ("", "/thumb", "/text", "/pages/0"):
                assert app.get(f"/api/files/{a['sha']}{path}").status_code == 404, path
            assert app.get(f"/api/files/{a['sha']}/pages").json() == []
            assert app.get("/api/search", params={"q": "Avery"}).json() == []
            stolen = app.post("/api/uploads/finalize", json={"uploads": [{"key": f"incoming/{a['org']}/{a['sha']}",
                                                                          "sha256": a["sha"], "name": "x.jpg"}]}, headers=H)
            assert stolen.json()[0]["error"] == "Unknown upload"
            assert app.get(f"/api/files/{b['sha']}").status_code == 200      # Blake's own file is fine
            # Avery's view is untouched
            app.cookies.clear()
            app.cookies.set("rl_session", a["cookie"])
            e = app.get(f"/api/entries/{a['eid']}").json()
            assert e["note"] in (None, "") and e["vendor"]
            assert app.post("/api/audit/verify", headers=H).json()["ok"]
    finally:
        db.disconnect()
        any_pg.drop(url)
