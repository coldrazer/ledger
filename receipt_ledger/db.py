"""Database access for SQLite (the Mac app, one organization) and PostgreSQL (the hosted service, many).

Code everywhere writes plain SQL with `?` placeholders and gets dict rows back. With PostgreSQL the adapter
converts placeholders and, before each statement, makes sure the connection carries the current
organization (`app.org_id`), which row-level security uses to show and accept only that organization's rows.
"""
import contextvars
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from . import secrets_store
from .config import paths

SCHEMA_VERSION = 2
SCHEMA_DIR = Path(__file__).parent / "schema"
_local = threading.local()
_lock = threading.RLock()
_state = {"url": None}

# The single-organization app is organization 1. The hosted service has no default: a code path that forgets to name
# an organization runs as organization 0, which owns nothing, so row-level security shows it nothing and refuses its
# writes, instead of quietly acting for whichever customer happens to be number 1.
current_org: contextvars.ContextVar[int] = contextvars.ContextVar(
    "rl_org", default=0 if os.environ.get("RL_HOSTED") == "1" else 1)
correlation: contextvars.ContextVar[str | None] = contextvars.ContextVar("rl_correlation", default=None)

GUARD_MESSAGES = {"The audit log is append-only", "That project is locked", "This line belongs to a locked project",
                  "Submitted versions are frozen"}


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# Two clocks, on purpose: timestamps the app stores are UTC (now()); calendar dates a person sees or types (a receipt's
# date, "paid on", backup names, the last-30-days window) are this computer's own local date. Both are explicit.
def local_now() -> datetime:
    return datetime.now().astimezone()


def today() -> str:
    return local_now().date().isoformat()


def days_ago(n: int) -> date:
    return local_now().date() - timedelta(days=n)


def dialect() -> str:
    url = _state["url"] or ""
    return "postgres" if url.startswith(("postgres://", "postgresql://")) else "sqlite"


def is_pg() -> bool:
    return dialect() == "postgres"


# ---------------------------------------------------------------- connections
@lru_cache(maxsize=4096)
def _pg_sql(sql: str) -> str:
    out, inq = [], False
    for ch in sql:
        if ch == "'":
            inq = not inq
            out.append(ch)
        elif ch == "?" and not inq:
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
    return "".join(out)


class Cursor:
    """Results are read in full as soon as a statement runs. With SQLite in WAL mode, a half-read SELECT keeps a read
    snapshot open on its connection, and that connection's next write can then fail at once with "database is locked"
    (SQLITE_BUSY_SNAPSHOT) instead of waiting its turn. Materialising rows closes the statement immediately."""

    def __init__(self, rows, rowcount):
        self._rows, self._i, self._rowcount = rows, 0, rowcount

    def fetchone(self):
        if self._i < len(self._rows):
            self._i += 1
            return self._rows[self._i - 1]
        return None

    def fetchall(self):
        out, self._i = self._rows[self._i:], len(self._rows)
        return out

    def __iter__(self):
        while self._i < len(self._rows):
            self._i += 1
            yield self._rows[self._i - 1]

    @property
    def rowcount(self):
        return self._rowcount


def _drain(cur):
    rows = [dict(r) for r in cur.fetchall()] if cur.description else []
    n = cur.rowcount
    try:
        cur.close()
    except Exception:
        pass
    return Cursor(rows, n)


class Conn:
    """A thin wrapper so SQLite and psycopg look the same to the rest of the app."""

    def __init__(self, raw, pg: bool):
        self.raw, self.pg = raw, pg
        self._org = None
        self._depth = 0

    def _ensure_org(self):
        org = current_org.get()
        if self.pg and org != self._org:
            self.raw.execute("SELECT set_config('app.org_id', %s, false)", (str(org),))
            self._org = org

    def execute(self, sql: str, params=()):
        params = list(params) if params else []
        if self.pg:
            self._ensure_org()
            return _drain(self.raw.execute(_pg_sql(sql), params) if params else self.raw.execute(sql))
        return _drain(self.raw.execute(sql, params))

    def script(self, sql: str):
        if self.pg:
            self._ensure_org()
            self.raw.execute(sql)
        else:
            self.raw.executescript(sql)

    def insert(self, table: str, row: dict, returning: str | None = "id"):
        cols = list(row)
        sql = f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' * len(cols))})"
        if returning:
            sql += f" RETURNING {returning}"
        cur = self.execute(sql, [row[k] for k in cols])
        return cur.fetchone()[returning] if returning else None

    @property
    def in_transaction(self) -> bool:
        return self._depth > 0

    def close(self):
        try:
            self.raw.close()
        except Exception:
            pass


def _open() -> Conn:
    if is_pg():
        import psycopg
        from psycopg.rows import dict_row
        raw = psycopg.connect(_state["url"], autocommit=True, row_factory=dict_row)
        return Conn(raw, True)
    raw = sqlite3.connect(str(paths.db), timeout=15, isolation_level=None, check_same_thread=False)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA journal_mode=WAL")
    raw.execute("PRAGMA foreign_keys=ON")
    raw.execute("PRAGMA busy_timeout=15000")
    try:
        import sqlite_vec
        sqlite_vec.load(raw)
    except Exception:
        pass  # extension optional; brute-force fallback in vectors.py
    try:
        os.chmod(paths.db, 0o600)
    except OSError:
        pass
    return Conn(raw, False)


def conn() -> Conn:
    key = _state["url"] or str(paths.db)
    c = getattr(_local, "conn", None)
    if c is None or getattr(_local, "key", None) != key:
        c = _open()
        _local.conn, _local.key = c, key
    return c


def configure(root=None, url=None):
    """Point the app at a data folder (and optionally a PostgreSQL URL), then create or migrate the schema."""
    if root is not None:
        paths.set_root(root)
    paths.ensure()
    _state["url"] = url if url is not None else os.environ.get("RL_DATABASE_URL") or None
    old = getattr(_local, "conn", None)
    if old is not None:
        old.close()
    _local.__dict__.clear()
    c = conn()
    from . import migrate
    with _lock:
        migrate.ensure_schema(c)
    if not is_pg():
        move_secrets_to_keychain(c)
    return c


def disconnect():
    """Close this thread's connection (tests, and before copying a PostgreSQL template)."""
    old = getattr(_local, "conn", None)
    if old is not None:
        old.close()
    _local.__dict__.clear()


def schema_sql(kind: str) -> str:
    """tables.sql with the per-database macros filled in, plus that database's guards."""
    body = (SCHEMA_DIR / "tables.sql").read_text()
    if kind == "postgres":
        body = (body.replace("{{PK}}", "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY")
                .replace("{{ORG}}", "org_id BIGINT NOT NULL DEFAULT (current_setting('app.org_id', true)::bigint) "
                                    "REFERENCES organizations(id)")
                .replace("{{BLOB}}", "BYTEA"))
        return body + "\n" + (SCHEMA_DIR / "postgres_extra.sql").read_text()
    body = (body.replace("{{PK}}", "INTEGER PRIMARY KEY")
            .replace("{{ORG}}", "org_id BIGINT NOT NULL DEFAULT 1 REFERENCES organizations(id)")
            .replace("{{BLOB}}", "BLOB"))
    return body + "\n" + (SCHEMA_DIR / "sqlite_extra.sql").read_text()


@contextmanager
def tx(c=None):
    """One write transaction. SQLite takes the write lock up front (BEGIN IMMEDIATE); nested use joins the
    outer transaction."""
    c = c or conn()
    if c._depth:
        c._depth += 1
        try:
            yield c
        finally:
            c._depth -= 1
        return
    if c.pg:
        c._ensure_org()
        c.raw.execute("BEGIN")
    else:
        c.raw.execute("BEGIN IMMEDIATE")
    c._depth = 1
    try:
        yield c
        c.raw.execute("COMMIT")
    except BaseException:
        try:
            c.raw.execute("ROLLBACK")
        finally:
            # A rollback also undoes any set_config() made inside the transaction, so forget which organization
            # the connection carries; the next statement sets it again. Otherwise a block that switched organization
            # and then failed would leave the connection quietly scoped to the old one while we believed the new.
            c._org = None
        raise
    finally:
        c._depth = 0


@contextmanager
def use_org(org_id: int):
    """Run a block as one organization (background jobs, webhooks, the hosted login)."""
    tok = current_org.set(int(org_id))
    try:
        yield
    finally:
        current_org.reset(tok)


def rows(cur) -> list[dict]:
    return cur.fetchall()


def one(cur) -> dict | None:
    return cur.fetchone()


def integrity_errors() -> tuple:
    errs = [sqlite3.IntegrityError]
    try:
        import psycopg
        errs += [psycopg.errors.IntegrityError, psycopg.errors.RaiseException, psycopg.errors.InsufficientPrivilege]
    except ImportError:
        pass
    return tuple(errs)


# In PostgreSQL the app's role isn't even granted these, so the refusal comes as a permission error, before the
# trigger that says the same thing in SQLite.
_REVOKED = {"audit_events": "The audit log is append-only", "packet_entry_snapshots": "Submitted versions are frozen"}


def guard_message(e) -> str | None:
    """The plain message of a guard refusal (a trigger, or a privilege the app's role never had), in either database."""
    msg = str(e).strip().splitlines()[0] if str(e).strip() else ""
    for m in GUARD_MESSAGES:
        if msg == m or msg.endswith(m):
            return m
    for table, m in _REVOKED.items():
        if msg == f"permission denied for table {table}":
            return m
    return None


def is_privilege_error(e) -> bool:
    return type(e).__name__ == "InsufficientPrivilege"


def in_clause(n: int) -> str:
    return "(" + ",".join("?" * max(1, n)) + ")"


# ---------------------------------------------------------------- settings (per organization)
DEFAULTS = {
    "onboarded": False,
    "mode": "personal",
    "org_name": "",
    "home_currency": "USD",
    "date_format": "MM/DD/YYYY",
    "active_project_id": None,
    "ai_key": "",
    "ai_base_url": "https://generativelanguage.googleapis.com",
    "ai_model_read": "gemini-3.8-flash",
    "ai_model_pilot": "gemini-3.8-flash",
    "ai_model_embed": "gemini-embedding-2",
    "ai_model_fallback": "gemini-3.1-flash-lite",
    "ai_embed_dims": 768,
    "ai_auto_read": True,
    "ai_auto_embed": True,
    "ai_confidence": 0.9,
    "ai_no_store": True,
    "ai_control": "off",
    "ai_daily_page_cap": 500,
    "ai_provider": "gemini",          # gemini (product build) or ember (Meta Model API); RL_SUBMISSION forces ember
    "ocr_offline_fallback": True,     # PaddleOCR offline OCR when the API key fails (never in submission mode)
    "ai_ember_base_url": "https://api.meta.ai/v1",
    "ai_model_ember": "muse-ember-1.0",
    "ai_ember_key": "",               # secret: MODEL_API_KEY env or the secret store; never logged, never in a URL
    "ai_ember_price_in_per_mtok": 0.10,     # Ember list prices (USD per 1M tokens) — the governor reads these as Decimal
    "ai_ember_price_cached_per_mtok": 0.004,
    "ai_ember_price_out_per_mtok": 0.50,
    "ai_prices": {},   # an organization's own $/1M-token prices by model; Google's published ones apply otherwise
    "watch_enabled": True,
    "watch_folders": [],
    "watch_interval": 30,
    "watch_after": "move",
    "notify": True,
    "imap_enabled": False,
    "imap_host": "imap.gmail.com",
    "imap_port": 993,
    "imap_user": "",
    "imap_password": "",
    "imap_folder": "[Gmail]/All Mail",
    "imap_terms": "receipt OR invoice OR \"order confirmation\" OR \"payment received\"",
    "imap_days": 30,
    "imap_last_sync": None,
    "mileage_rates": [
        {"from": "2026-01-01", "rate": "0.725", "note": "IRS Notice 2026-10"},
        {"from": "2026-07-01", "rate": "0.76", "note": "IRS Announcement 2026-11"},
    ],
    "perdiem_presets": [],
    "lan_access": False,
    "lan_https": True,
    "require_login": False,
    "allow_self_approval": True,
    "team_visibility": "own",
    "export_preset": "generic",
    "export_date_format": "MM/DD/YYYY",
    "export_redact": True,
    "export_include_originals": False,
    "dup_dhash_threshold": 8,
    "match_days": 3,
    "rec_prefix": "REC-",
    "packet_logo_sha": None,
    "packet_show_tips": True,
    "packet_show_fees": True,
    "packet_footer": "",
    "require_memo": False,
    "fx_source": "ecb",
    "fx_auto": True,
    "split_detect": True,
    "queue_paused": False,
    "queue_fast_workers": 2,
    "queue_bulk_workers": 1,
    "retention_deleted_days": 90,
    "retention_jobs_days": 30,
    "retention_raw_days": 365,
    "backup_auto": True,
    "backup_keep": 14,
    "backup_last": None,
    "demo_mode": False,
    "theme": "glass",
    "meta_app_id": "",
    "meta_app_secret": "",
    "sso_domain": "",
    "sso_enabled": False,
}
SECRET_KEYS = {"ai_key", "ai_ember_key", "imap_password", "meta_app_secret"}


def submission() -> bool:
    return os.environ.get("RL_SUBMISSION") == "1"


_EMBER_PRICES = {"ai_ember_price_in_per_mtok": 0.10, "ai_ember_price_cached_per_mtok": 0.004,
                 "ai_ember_price_out_per_mtok": 0.50}


# Settings that reach this machine's own files or network. On the hosted service no customer may aim them: a watched
# folder would import the server's own files, and a custom AI address would make the server call into its private
# network. There they always read as below, whatever a row says (RL_AI_BASE_URL lets the operator point at a proxy).
def hosted() -> bool:
    return os.environ.get("RL_HOSTED") == "1"


def _hosted_locked() -> dict:
    return {"ai_base_url": os.environ.get("RL_AI_BASE_URL") or DEFAULTS["ai_base_url"],
            "ai_ember_base_url": os.environ.get("RL_EMBER_BASE_URL") or DEFAULTS["ai_ember_base_url"],
            "watch_enabled": False,
            "watch_folders": [], "lan_access": False, "lan_https": True, "backup_auto": False}


HOSTED_LOCKED = {"ai_base_url", "ai_ember_base_url", "watch_enabled", "watch_folders", "watch_interval", "watch_after",
                 "lan_access", "lan_https", "backup_auto", "backup_keep"}


def get_setting(key, c=None):
    # Submission mode (RL_SUBMISSION=1): Ember prices and reading model so a fresh setup prices correctly.
    if submission():
        if key == "ai_provider":
            return "ember"
        if key == "ai_model_read":
            return get_setting("ai_model_ember", c)
        if key in _EMBER_PRICES:
            return _EMBER_PRICES[key]
    if key in HOSTED_LOCKED and hosted():
        return _hosted_locked().get(key, DEFAULTS.get(key))
    c = c or conn()
    r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if r is None:
        return json.loads(json.dumps(DEFAULTS.get(key)))  # a copy
    v = json.loads(r["value"])
    if key in secrets_store.KEYS and v == secrets_store.MARKER:
        return secrets_store.get(paths.root, key) or ""
    return v


def env_override(key):
    if key == "ai_key":
        return os.environ.get("GEMINI_API_KEY") or os.environ.get("RL_GEMINI_API_KEY")
    if key == "ai_ember_key":
        return (os.environ.get("MODEL_API_KEY") or os.environ.get("EMBER_API_KEY")
                or os.environ.get("META_MODEL_API_KEY") or os.environ.get("RL_EMBER_API_KEY"))
    if key == "ai_ember_base_url":
        return os.environ.get("RL_EMBER_BASE_URL")
    return None


def secret(key, c=None):
    return get_setting(key, c) or env_override(key)


def set_setting(key, value, c=None):
    c = c or conn()
    if key in secrets_store.KEYS and not is_pg() and secrets_store.put(paths.root, key, value or ""):
        value = secrets_store.MARKER if value else ""
    c.execute("INSERT INTO settings(key,value,secret,updated_at) VALUES(?,?,?,?) "
              "ON CONFLICT(org_id, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
              (key, json.dumps(value), int(key in SECRET_KEYS), now()))


def all_settings(c=None):
    """Settings for the UI. Secrets are never returned, only whether they are set."""
    c = c or conn()
    stored = {r["key"]: json.loads(r["value"]) for r in c.execute("SELECT key, value FROM settings")}
    out = {k: stored.get(k, json.loads(json.dumps(v))) for k, v in DEFAULTS.items()}
    for k in SECRET_KEYS:
        saved = get_setting(k, c)
        env_v = env_override(k)
        v = saved or env_v
        out[k] = {"set": bool(v), "hint": ("…" + v[-4:]) if v else "", "from_env": bool(not saved and env_v)}
    return out


def move_secrets_to_keychain(c=None):
    """Secrets saved before the Keychain was available move there on start-up. (Never in PostgreSQL: there the
    secrets stay in each organization's own settings rows, behind row-level security.)"""
    if is_pg() or not secrets_store.backend():
        return 0
    c = c or conn()
    moved = 0
    for key in secrets_store.KEYS:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if r and json.loads(r["value"]) not in ("", None, secrets_store.MARKER):
            with tx(c):
                set_setting(key, json.loads(r["value"]), c)
            moved += 1
    return moved


# ---------------------------------------------------------------- people & auth
ROUNDS = int(os.environ.get("RL_HASH_ROUNDS") or 600_000)   # PBKDF2-SHA256; older hashes upgrade at next sign-in


def hash_secret(pin: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, ROUNDS)
    return f"pbkdf2${ROUNDS}${salt.hex()}${h.hex()}"


def check_secret(pin: str, stored: str | None) -> bool:
    if not stored or not pin:
        return False
    try:
        _, it, salt, h = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(got.hex(), h)
    except (ValueError, TypeError):
        return False


def needs_rehash(stored: str | None) -> bool:
    try:
        return int(stored.split("$")[1]) < ROUNDS
    except (AttributeError, IndexError, ValueError):
        return False


hash_pin, check_pin = hash_secret, check_secret


def _th(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def session_limits():
    """(idle, absolute) lifetimes. Hosted: 12 hours idle, 7 days at most. On your own computer: 7 days, 30 days."""
    h = hosted()
    idle = float(os.environ.get("RL_SESSION_IDLE_HOURS") or (12 if h else 24 * 7))
    days = float(os.environ.get("RL_SESSION_DAYS") or (7 if h else 30))
    return timedelta(hours=idle), timedelta(days=days)


def _iso(t):
    return t.replace(microsecond=0).isoformat()


def create_session(user_id, org_id=None, days=None, c=None):
    c = c or conn()
    token = secrets.token_urlsafe(32)
    t = datetime.now(timezone.utc)
    life = timedelta(days=days) if days is not None else session_limits()[1]
    c.execute("INSERT INTO sessions(token_hash,user_id,org_id,created_at,expires_at,last_seen) VALUES(?,?,?,?,?,?)",
              (_th(token), user_id, org_id or current_org.get(), _iso(t), _iso(t + life), _iso(t)))
    return token


def session_lookup(token, c=None):
    """The signed-in user with their role in the session's organization, or None. A session also ends after it sits
    unused for the idle limit; use moves last_seen forward (at most once a minute, to keep reads cheap)."""
    if not token:
        return None
    c = c or conn()
    t = datetime.now(timezone.utc)
    idle = session_limits()[0]
    r = c.execute(
        "SELECT u.id, u.name, u.email, u.pin_hash, u.password_hash, m.role, m.org_id, s.last_seen, s.created_at "
        "FROM sessions s JOIN users u ON u.id=s.user_id JOIN memberships m ON m.user_id=s.user_id AND "
        "m.org_id=s.org_id WHERE s.token_hash=? AND s.expires_at>? AND m.active=1", (_th(token), _iso(t))).fetchone()
    if not r:
        return None
    seen = r["last_seen"] or r["created_at"]
    if seen and seen < _iso(t - idle):
        with tx(c):
            c.execute("DELETE FROM sessions WHERE token_hash=?", (_th(token),))
        return None
    if not seen or seen < _iso(t - timedelta(minutes=1)):
        with tx(c):
            c.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (_iso(t), _th(token)))
    return {k: r[k] for k in ("id", "name", "email", "pin_hash", "password_hash", "role", "org_id")}


# ---------------------------------------------------------------- sign-in throttle (shared by every instance)
THROTTLE = {"acct": 5, "ip": 30}   # free tries before a lock; each further miss doubles the wait (1 min .. 1 h)


def throttle_wait(keys, c=None) -> int:
    """Seconds until any of these keys may try again (0 = now)."""
    c = c or conn()
    t = _iso(datetime.now(timezone.utc))
    waits = []
    for k in keys:
        r = c.execute("SELECT locked_until FROM login_throttle WHERE key=?", (k,)).fetchone()
        if r and r["locked_until"] and r["locked_until"] > t:
            waits.append((datetime.fromisoformat(r["locked_until"]) - datetime.fromisoformat(t)).total_seconds())
    return int(max(waits)) + 1 if waits else 0


def throttle_fail(keys, c=None):
    c = c or conn()
    t = datetime.now(timezone.utc)
    with tx(c):
        for k in keys:
            r = c.execute("SELECT fails, last_at FROM login_throttle WHERE key=?", (k,)).fetchone()
            fails = (r["fails"] if r and r["last_at"] and r["last_at"] > _iso(t - timedelta(days=1)) else 0) + 1
            free = THROTTLE.get(k.split(":", 1)[0], 5)
            until = _iso(t + timedelta(seconds=min(3600, 60 * 2 ** (fails - free)))) if fails >= free else None
            c.execute("INSERT INTO login_throttle(key,fails,last_at,locked_until) VALUES(?,?,?,?) ON CONFLICT(key) "
                      "DO UPDATE SET fails=excluded.fails, last_at=excluded.last_at, "
                      "locked_until=excluded.locked_until", (k, fails, _iso(t), until))


def throttle_clear(keys, c=None):
    c = c or conn()
    with tx(c):
        for k in keys:
            c.execute("DELETE FROM login_throttle WHERE key=?", (k,))


def drop_session(token, c=None):
    (c or conn()).execute("DELETE FROM sessions WHERE token_hash=?", (_th(token),))


def new_api_token(user_id=None, label="API", c=None):
    c = c or conn()
    token = "rl_" + secrets.token_urlsafe(32)
    c.execute("INSERT INTO api_tokens(token_hash,org_id,user_id,label,created_at) VALUES(?,?,?,?,?)",
              (_th(token), current_org.get(), user_id, label, now()))
    return token


def revoke_api_tokens(c=None):
    (c or conn()).execute("DELETE FROM api_tokens WHERE org_id=?", (current_org.get(),))


def api_token_lookup(token, c=None):
    if not token:
        return None
    c = c or conn()
    r = c.execute("SELECT org_id, user_id FROM api_tokens WHERE token_hash=?", (_th(token),)).fetchone()
    if r:
        c.execute("UPDATE api_tokens SET last_used_at=? WHERE token_hash=?", (now(), _th(token)))
    return r


def has_api_token(c=None) -> bool:
    return bool((c or conn()).execute("SELECT 1 FROM api_tokens WHERE org_id=?", (current_org.get(),)).fetchone())


def members(c=None, include_inactive=True):
    c = c or conn()
    q = ("SELECT u.id, u.name, u.email, u.pin_hash, u.password_hash, m.role, m.active, m.deactivated_at, m.org_id "
         "FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.org_id=?")
    if not include_inactive:
        q += " AND m.active=1"
    return c.execute(q + " ORDER BY u.id", (current_org.get(),)).fetchall()


def member(user_id, c=None):
    c = c or conn()
    return c.execute("SELECT u.id, u.name, u.email, u.pin_hash, u.password_hash, m.role, m.active, m.org_id "
                     "FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.org_id=? AND u.id=?",
                     (current_org.get(), user_id)).fetchone()


def owner(c=None):
    c = c or conn()
    return c.execute("SELECT u.id, u.name, u.email, u.pin_hash, u.password_hash, m.role, m.org_id "
                     "FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.org_id=? AND m.role='owner' "
                     "AND m.active=1 ORDER BY u.id LIMIT 1", (current_org.get(),)).fetchone()


def add_user(name, role="submitter", email=None, pin=None, password=None, c=None):
    c = c or conn()
    uid = c.insert("users", {"name": name.strip()[:80], "email": (email or "").strip().lower() or None,
                             "pin_hash": hash_secret(pin) if pin else None,
                             "password_hash": hash_secret(password) if password else None, "created_at": now()})
    c.execute("INSERT INTO memberships(org_id,user_id,role,active,created_at) VALUES(?,?,?,1,?)",
              (current_org.get(), uid, role, now()))
    return uid


def public_user(u):
    if not u:
        return None
    return {"id": u["id"], "name": u["name"], "email": u.get("email"), "role": u.get("role"),
            "active": bool(u.get("active", 1)), "has_pin": bool(u.get("pin_hash")),
            "has_password": bool(u.get("password_hash"))}
