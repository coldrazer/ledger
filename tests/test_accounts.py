"""Sign-in, sessions and hosted accounts: email confirmation, password reset, a shared escalating throttle,
hash upgrades, idle timeouts, what an anonymous caller can learn, and response headers."""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import pytest

from receipt_ledger import db
from tests.conftest import H, as_owner, onboard
from tests.test_hosted import PW, hosted, mailed_token, signup  # noqa: F401  (fixture)


def outbox(email):
    with as_owner():
        return db.conn().execute("SELECT subject, body FROM outbox WHERE to_addr=? ORDER BY id", (email,)).fetchall()


# ---------------------------------------------------------------- M7 / L4: confirmation, reset, no enumeration
def test_signup_needs_the_emailed_link_and_reveals_nothing(hosted):   # noqa: F811
    first = hosted.post("/api/signup", json={"email": "avery@example.com", "password": PW, "name": "Avery"},
                        headers=H)
    assert first.status_code == 200 and "rl_session" not in first.cookies
    r = hosted.post("/api/login", json={"email": "avery@example.com", "password": PW}, headers=H)
    assert r.status_code == 403 and "Confirm your email" in r.text
    tok = mailed_token("avery@example.com")
    assert hosted.post("/api/signup/confirm", json={"token": tok}, headers=H).status_code == 200
    assert hosted.get("/api/state").json()["user"]["email"] == "avery@example.com"
    assert hosted.post("/api/signup/confirm", json={"token": tok}, headers=H).status_code == 400   # one use
    # signing up again with the same address answers exactly as before; the owner gets an email instead
    hosted.cookies.clear()
    again = hosted.post("/api/signup", json={"email": "avery@example.com", "password": "someone-else-1",
                                             "name": "Mallory"}, headers=H)
    assert again.json() == first.json()
    assert "already has an account" in outbox("avery@example.com")[-1]["body"]
    # the stranger's password didn't take
    assert hosted.post("/api/login", json={"email": "avery@example.com", "password": "someone-else-1"},
                       headers=H).status_code == 401


def test_password_reset(hosted):   # noqa: F811
    signup(hosted, "blake@example.com", "Birch")
    old_cookie = hosted.cookies.get("rl_session")
    unknown = hosted.post("/api/password/forgot", json={"email": "nobody@example.com"}, headers=H).json()
    known = hosted.post("/api/password/forgot", json={"email": "blake@example.com"}, headers=H).json()
    assert unknown == known and not outbox("nobody@example.com")
    tok = mailed_token("blake@example.com", "reset-password")
    hosted.cookies.clear()
    assert hosted.post("/api/password/reset", json={"token": tok, "password": "short"}, headers=H).status_code == 400
    assert hosted.post("/api/password/reset", json={"token": tok, "password": "a-brand-new-pw"},
                       headers=H).status_code == 200
    assert hosted.get("/api/state").json()["user"]["email"] == "blake@example.com"
    hosted.cookies.clear()
    hosted.cookies.set("rl_session", old_cookie)
    assert hosted.get("/api/state").json()["user"] is None              # other sessions were signed out
    hosted.cookies.clear()
    assert hosted.post("/api/login", json={"email": "blake@example.com", "password": PW}, headers=H).status_code == 401
    assert hosted.post("/api/login", json={"email": "blake@example.com", "password": "a-brand-new-pw"},
                       headers=H).status_code == 200
    assert hosted.post("/api/password/reset", json={"token": tok, "password": "again-again-1"},
                       headers=H).status_code == 400                     # one use


def test_hosted_team_members_choose_their_own_password(hosted):   # noqa: F811
    signup(hosted, "casey@example.com", "Cedar")
    assert hosted.post("/api/users", json={"name": "Dana", "email": "dana@example.com", "role": "submitter",
                                           "password": "owner-picked-1"}, headers=H).status_code == 200
    hosted.cookies.clear()
    assert hosted.post("/api/login", json={"email": "dana@example.com", "password": "owner-picked-1"},
                       headers=H).status_code == 401                     # the owner can't pick it for them
    tok = mailed_token("dana@example.com", "reset-password")
    assert hosted.post("/api/password/reset", json={"token": tok, "password": "dana-picked-1"},
                       headers=H).status_code == 200


# ---------------------------------------------------------------- L1: throttle and hash strength
def test_throttle_is_shared_and_escalates(client):
    onboard(client, mode="business", pin="4826")
    owner = client.get("/api/users").json()[0]["id"]
    client.cookies.clear()
    for _ in range(4):
        assert client.post("/api/login", json={"user_id": owner, "pin": "0000"}, headers=H).status_code == 401
    assert client.post("/api/login", json={"user_id": owner, "pin": "0000"}, headers=H).status_code == 401
    assert client.post("/api/login", json={"user_id": owner, "pin": "4826"}, headers=H).status_code == 429
    # the lock lives in the database, so another server instance (a fresh connection) sees it too
    db.disconnect()
    r = db.conn().execute("SELECT fails, locked_until FROM login_throttle WHERE key=?", (f"acct:{owner}",)).fetchone()
    assert r["fails"] == 5 and r["locked_until"]
    first = datetime.fromisoformat(r["locked_until"])
    with db.tx():   # let the lock lapse, then miss once more: the wait doubles
        db.conn().execute("UPDATE login_throttle SET locked_until=NULL WHERE key=?", (f"acct:{owner}",))
    t0 = datetime.now(timezone.utc)
    assert client.post("/api/login", json={"user_id": owner, "pin": "0000"}, headers=H).status_code == 401
    second = datetime.fromisoformat(db.conn().execute("SELECT locked_until FROM login_throttle WHERE key=?",
                                                      (f"acct:{owner}",)).fetchone()["locked_until"])
    assert second - t0 > timedelta(seconds=100) and first


def test_old_hashes_upgrade_at_sign_in(client):
    onboard(client, mode="business", pin="4826")
    owner = client.get("/api/users").json()[0]["id"]
    salt = secrets.token_bytes(16)
    weak = f"pbkdf2$1000${salt.hex()}${hashlib.pbkdf2_hmac('sha256', b'4826', salt, 1000).hex()}"
    with db.tx():
        db.conn().execute("UPDATE users SET pin_hash=? WHERE id=?", (weak, owner))
    client.cookies.clear()
    assert client.post("/api/login", json={"user_id": owner, "pin": "4826"}, headers=H).status_code == 200
    now = db.conn().execute("SELECT pin_hash FROM users WHERE id=?", (owner,)).fetchone()["pin_hash"]
    assert now.split("$")[1] == str(db.ROUNDS) and db.check_secret("4826", now)


def test_production_rounds_default():
    import importlib
    import os
    saved = os.environ.pop("RL_HASH_ROUNDS")
    try:
        assert importlib.reload(db).ROUNDS == 600_000
    finally:
        os.environ["RL_HASH_ROUNDS"] = saved
        importlib.reload(db)


# ---------------------------------------------------------------- L2: idle and absolute session limits
def test_idle_sessions_end(client, monkeypatch):
    onboard(client, mode="business", pin="4826")
    assert client.get("/api/state").json()["user"]
    idle, absolute = db.session_limits()
    assert idle == timedelta(days=7) and absolute == timedelta(days=30)
    monkeypatch.setattr(db, "hosted", lambda: True)
    assert db.session_limits() == (timedelta(hours=12), timedelta(days=7))
    monkeypatch.undo()
    old = (datetime.now(timezone.utc) - timedelta(days=8)).replace(microsecond=0).isoformat()
    with db.tx():
        db.conn().execute("UPDATE sessions SET last_seen=?", (old,))
    assert client.get("/api/state").json()["user"] is None


# ---------------------------------------------------------------- L3 / L8
def test_anonymous_state_lists_names_only(client):
    onboard(client, mode="business", pin="4826", reviewer={"name": "Sam", "pin": "2468"})
    client.cookies.clear()
    st = client.get("/api/state")
    assert all(set(u) == {"id", "name", "has_pin"} for u in st.json()["users"])
    h = st.headers
    assert h["cross-origin-opener-policy"] == "same-origin" and "camera=(self)" in h["permissions-policy"]
    assert h["cross-origin-resource-policy"] == "same-origin"


@pytest.mark.parametrize("path", ["/api/signup/confirm", "/api/password/forgot", "/api/password/reset"])
def test_account_links_are_hosted_only(client, path):
    assert client.post(path, json={}, headers=H).status_code == 404
