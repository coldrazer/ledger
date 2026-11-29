import io
import os
from contextlib import contextmanager
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The suite sets up its own world. Settings in the shell that change how the app behaves (a database URL, hosted
# mode, storage, feature flags, an AI address, a telemetry endpoint) are cleared before the app is imported, and
# local addresses are exempted from any proxy, so the same tests pass on any machine. The switches that ask for
# more tests (RL_TEST_PG, RL_E2E and friends) are kept.
KEEP = {"RL_TEST_PG", "RL_PG_BIN", "RL_E2E", "RL_SHOTS", "RL_CHROME"}
for _k in [k for k in os.environ if (k.startswith(("RL_", "OTEL_")) and k not in KEEP) or k in ("GEMINI_API_KEY", "GOOGLE_API_KEY")]:
    del os.environ[_k]
for _k in ("NO_PROXY", "no_proxy"):
    _have = [h for h in os.environ.get(_k, "").split(",") if h.strip()]
    os.environ[_k] = ",".join(dict.fromkeys(_have + ["127.0.0.1", "localhost", "::1"]))
os.environ.setdefault("RL_SANDBOX", "0")       # parse in-process for speed; test_sandbox turns it on
os.environ.setdefault("RL_NO_KEYCHAIN", "1")
os.environ.setdefault("RL_GEMINI_RETRIES", "0")   # retries are the job queue's business in tests
os.environ.setdefault("RL_HASH_ROUNDS", "20000")   # the real 600,000 makes every test sign-in slow

from receipt_ledger import db, ledger, projects, storage  # noqa: E402

A = "test"
H = {"x-rl": "1"}
PG = os.environ.get("RL_TEST_PG") == "1"   # run the suite on PostgreSQL (row-level security in force)


@pytest.fixture(scope="session")
def pg_cluster(tmp_path_factory):
    if not PG:
        yield None
        return
    from tests import pgcluster
    if not pgcluster.available():
        pytest.exit(f"RL_TEST_PG=1 but there is no PostgreSQL in {pgcluster.BIN} (set RL_PG_BIN)", 2)
    cl = pgcluster.Cluster()
    try:
        cl.prepare_template(tmp_path_factory.mktemp("pg-template"))
        yield cl
    finally:
        db.disconnect()
        cl.stop()


@pytest.fixture(scope="session")
def any_pg(pg_cluster, tmp_path_factory):
    """A PostgreSQL cluster whenever one can be had: the suite's own (RL_TEST_PG=1), or a private one if PostgreSQL
    is installed. Tests of the hosted service's tenant walls use it; they skip where there is no PostgreSQL."""
    if pg_cluster:
        yield pg_cluster
        return
    from tests import pgcluster
    if not pgcluster.available():
        pytest.skip("PostgreSQL is not installed")
    cl = pgcluster.Cluster()
    try:
        cl.prepare_template(tmp_path_factory.mktemp("pg-template-any"))
        yield cl
    finally:
        db.disconnect()
        cl.stop()


@pytest.fixture()
def db_url(pg_cluster):
    """"" for SQLite, or a fresh PostgreSQL database (connected as the app role) when RL_TEST_PG=1."""
    if not pg_cluster:
        yield ""
        return
    url = pg_cluster.fresh()
    yield url
    db.disconnect()
    try:
        pg_cluster.drop(url)
    except Exception:  # noqa: BLE001 — a leftover test database is not worth failing a test over
        pass


@pytest.fixture()
def app_db(tmp_path, monkeypatch, db_url):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    storage.use(storage.LocalStorage())
    c = db.configure(tmp_path / "rl", url=db_url)
    with db.tx(c):
        db.add_user("Lennie", "owner", c=c)
    ledger.seed_categories("personal", c)
    return c


@pytest.fixture()
def owner(app_db):
    return db.owner(app_db)


@pytest.fixture()
def project(app_db):
    p = projects.create_project("Portland onsite", A, client_name="Northwind")
    projects.set_active(p["id"])
    return p


@pytest.fixture(scope="session")
def fake_port():
    """The stand-in Gemini, listening before any test talks to it (no fixed sleep: a slow first start, or a slow
    reverse-DNS lookup on some Macs, used to leave the first caller facing a closed port)."""
    from tests import fake_gemini
    srv = fake_gemini.server(0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    deadline = time.monotonic() + 10
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return port
        except OSError as exc:
            if time.monotonic() > deadline:
                raise RuntimeError("the stand-in Gemini server did not start") from exc
            time.sleep(0.05)


@pytest.fixture()
def fake_ai(app_db, fake_port):
    from tests import fake_gemini
    fake_gemini.FAULTS.update(fail_next=0, delay=0.0)
    with db.tx(app_db):
        db.set_setting("ai_key", "test-key", app_db)
        db.set_setting("ai_base_url", f"http://127.0.0.1:{fake_port}", app_db)
    return fake_port


@pytest.fixture()
def client(tmp_path, monkeypatch, db_url):
    monkeypatch.setenv("RL_NO_WORKERS", "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    storage.use(storage.LocalStorage())
    db.configure(tmp_path / "home", url=db_url)
    if db_url:
        monkeypatch.setenv("RL_DATABASE_URL", db_url)   # the server's start-up configure() must find the same database
    from fastapi.testclient import TestClient
    from receipt_ledger import server
    with TestClient(server.app) as c:
        yield c


def refused(fn, pattern):
    """fn() must be refused by the database itself, with a guard message matching pattern (either database)."""
    import re
    with pytest.raises(db.integrity_errors()) as ei:
        fn()
    msg = db.guard_message(ei.value) or str(ei.value)
    assert re.search(pattern, msg), msg
    return msg


@contextmanager
def as_owner():
    """PostgreSQL: run the block on the schema owner's connection (operator commands); SQLite: as is."""
    if not db.is_pg():
        yield
        return
    url, saved = db._state["url"], dict(db._local.__dict__)
    db._local.__dict__.clear()          # set the app's connection aside (still open: fixtures hold it)
    db._state["url"] = url.replace("rl_app@", "rl_owner@")
    try:
        yield
    finally:
        db.disconnect()
        db._state["url"] = url
        db._local.__dict__.update(saved)


def owner_sql(*statements, org=1):
    """PostgreSQL: run statements as the schema owner on the current test database (someone with more access than
    the app, e.g. to tamper with the audit log). Row-level security still applies to the owner (FORCE), so the
    organization is set first."""
    import psycopg
    url = db._state["url"].replace("rl_app@", "rl_owner@")
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("SELECT set_config('app.org_id', %s, false)", (str(org),))
        for s in statements:
            c.execute(s)


def onboard(client, mode="personal", **extra):
    body = {"mode": mode, "name": "Lennie", "home_currency": "USD",
            "first_project": {"title": "Portland onsite", "client_name": "Northwind"},
            "watch_folder": str(db.paths.root / "Inbox"), **extra}
    r = client.post("/api/onboarding", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r


def make_image(text="RECEIPT", color=(250, 250, 245), size=(600, 900), seed=0):
    from PIL import Image, ImageDraw
    img = Image.new("RGB", size, color)
    d = ImageDraw.Draw(img)
    import random
    rnd = random.Random(f"{text}-{seed}")
    for _ in range(14):
        x0, y0 = rnd.randint(0, 400), rnd.randint(0, 800)
        d.rectangle([x0, y0, x0 + rnd.randint(40, 300), y0 + rnd.randint(10, 120)], fill=(rnd.randint(0, 120),) * 3)
    d.text((40, 20), text, fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def make_pdf(lines):
    from fpdf import FPDF
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    for l in lines:
        pdf.cell(0, 8, l, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def make_pdf_pages(pages):
    """pages: a number (blank-ish pages) or a list of line-lists, one per page."""
    from fpdf import FPDF
    pdf = FPDF()
    pdf.set_font("Helvetica", size=12)
    items = [[f"Page {i + 1} total 1.00"] for i in range(pages)] if isinstance(pages, int) else pages
    for lines in items:
        pdf.add_page()
        for l in lines:
            pdf.cell(0, 8, l, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def webhook_headers(secret, body: bytes, ts=None):
    """Headers a mail provider sends: HMAC-SHA256 over "<unix time>.<body>" plus the time."""
    import hashlib
    import hmac
    import time
    ts = str(int(ts if ts is not None else time.time()))
    sig = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-RL-Signature": sig, "X-RL-Timestamp": ts}
