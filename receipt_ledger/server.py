"""Receipt Ledger HTTP API and app shell (FastAPI).

Edits carry the version they were made against (If-Match: "v<row_version>"); a stale write gets 412 with the
current row. Uploads and other creating calls accept an Idempotency-Key header, so a retried request returns
the first response instead of creating a second copy. Every response has an X-Request-ID that also appears in
the audit log and the logs. Live progress streams from /api/events (Server-Sent Events)."""
import asyncio
import hashlib
import io
import json
import hmac
import os
import socket
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware

from . import (__version__, agent, ai, audit, backups, db, ember, events, flags, fx, gemini, governor, importers, pricing, jobs,
               ledger, logs, mailer, netguard, provider, visibility, metering, migrate, money, packet, pages, parsing, policy,
               projects, reconcile, retention, sandbox, splitter, storage, telemetry, vault)
from .config import MAX_UPLOAD_BYTES, paths

STATIC = Path(__file__).parent / "static"
APP_DIR = STATIC / "app"
PORT = int(os.environ.get("RL_PORT", "8787"))
HOSTED = os.environ.get("RL_HOSTED") == "1"
_bg: dict = {"watcher": None, "scheduler": None}
log = logs.install(os.environ.get("RL_LOG_LEVEL", "WARNING"), json_lines=HOSTED)


def _scheduler(stop: threading.Event):
    """Housekeeping on a timer: the daily backup and restore drill, weekly exchange rates, retention."""
    while not stop.is_set():
        try:
            for org in db.conn().execute("SELECT id FROM organizations").fetchall():
                with db.use_org(org["id"]):
                    c = db.conn()
                    if not db.get_setting("onboarded", c):
                        continue
                    backups.schedule_if_due(c)
                    jobs.enqueue("retention", {}, lane="bulk", idempotency_key=f"retention:{db.today()}", c=c)
                    if db.get_setting("fx_auto", c):
                        jobs.enqueue("fx_refresh", {}, lane="bulk", idempotency_key=f"fx:{db.today()[:8]}"
                                     f"{int(db.today()[8:]) // 7}", c=c)
        except Exception as e:
            log.warning("scheduler: %s", e)
        stop.wait(600)


@jobs.register("fx_refresh", lane="bulk", max_attempts=1)
def _fx_job(job):
    try:
        return {"rates": fx.refresh()}
    except fx.FXError as e:
        return {"skipped": str(e)}  # offline is normal; rates can also be imported or typed


@asynccontextmanager
async def lifespan(_app):
    db.configure()
    try:
        c0 = db.conn()
        try:
            n = governor.sweep_orphans(c0)
            if n:
                log.warning("governor: orphan sweep settled %d reservation(s)", n)
        except Exception as e:
            log.warning("governor: orphan sweep skipped (%s)", e)
        warn = provider.submission_config_warning(c0)
        if warn:
            log.warning(warn)
        if provider.name(c0) == "ember" and ember.configured(c0):
            try:
                log.info("ember: %s", ember.validate_model(c0))
            except Exception as e:
                log.warning("ember: model validation failed (%s)", e)
    except Exception as e:
        log.warning("startup checks skipped (%s)", e)
    stop = threading.Event()
    if os.environ.get("RL_NO_WORKERS") != "1":
        jobs.start()
        if not HOSTED:
            _bg["watcher"] = importers.Watcher()
            _bg["watcher"].start()
        _bg["scheduler"] = threading.Thread(target=_scheduler, args=(stop,), name="rl-scheduler", daemon=True)
        _bg["scheduler"].start()
    yield
    stop.set()
    if _bg["watcher"]:
        _bg["watcher"].stop.set()
    jobs.stop()


app = FastAPI(title="Receipt Ledger", version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json",
              lifespan=lifespan)


# ------------------------------------------------------------ errors
@app.exception_handler(ledger.LedgerError)
def _ledger_err(_, e: ledger.LedgerError):
    return JSONResponse({"error": str(e), "detail": e.detail}, status_code=e.status)


@app.exception_handler(gemini.GeminiError)
def _gem_err(_, e):
    return JSONResponse({"error": str(e)}, status_code=502)


@app.exception_handler(ember.EmberError)
def _ember_err(_, e):
    return JSONResponse({"error": str(e)}, status_code=502)


@app.exception_handler(governor.GovernorRefused)
def _gov_err(_, e):
    return JSONResponse({"error": str(e)}, status_code=503)


@app.exception_handler(money.MoneyError)
def _money_err(_, e):
    return JSONResponse({"error": str(e)}, status_code=400)


@app.exception_handler(fx.FXError)
def _fx_err(_, e):
    return JSONResponse({"error": str(e)}, status_code=502)


@app.exception_handler(backups.BackupError)
def _bk_err(_, e):
    return JSONResponse({"error": str(e)}, status_code=400)


@app.exception_handler(sandbox.SandboxError)
def _sb_err(_, e):
    return JSONResponse({"error": str(e)}, status_code=400)


@app.exception_handler(migrate.MigrationError)
def _mig_err(_, e):
    return JSONResponse({"error": str(e)}, status_code=503)


for _exc in db.integrity_errors():
    @app.exception_handler(_exc)
    def _int_err(_, e):
        g = db.guard_message(e)
        if g:
            return JSONResponse({"error": g + "."}, status_code=409)
        if db.is_privilege_error(e):   # a deployment problem, not the user's: say so, and log it loudly
            log.error("database privilege missing: %s", str(e).splitlines()[0])
            return JSONResponse({"error": "The database refused a change the app is allowed to make. An administrator "
                                          "needs to run `rl migrate --app-role <role>`."}, status_code=500)
        return JSONResponse({"error": f"That conflicts with existing data ({str(e).splitlines()[0]})."}, status_code=409)


# ------------------------------------------------------------ host, CSRF, CSP, request ids, upload limit
def local_names():
    names = {"localhost", "127.0.0.1", "::1", "[::1]"}
    try:
        h = socket.gethostname()
        names |= {h.lower(), f"{h.lower()}.local", h.lower().split(".")[0] + ".local"}
    except OSError:
        pass
    return names | set(lan_ips())


def lan_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127.") and ":" not in i)


ALLOWED_HOSTS = None
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
       "img-src 'self' data: blob:; connect-src 'self'; worker-src 'self' blob:; object-src 'none'; base-uri 'none'; "
       "frame-ancestors 'none'; form-action 'self'")
UPLOADS_PER_MINUTE = int(os.environ.get("RL_UPLOADS_PER_MINUTE", "60"))
_upload_log: dict = {}
CSRF_EXEMPT = ("/api/inbound/",)


def _upload_allowed(request) -> bool:
    key = request.cookies.get("rl_session") or request.headers.get("authorization") or \
        (request.client.host if request.client else "?")
    now = time.monotonic()
    hits = [t for t in _upload_log.get(key, []) if now - t < 60]
    if len(hits) >= UPLOADS_PER_MINUTE:
        _upload_log[key] = hits
        return False
    hits.append(now)
    _upload_log[key] = hits
    if len(_upload_log) > 5000:
        _upload_log.clear()
    return True


# Listings are large and repetitive JSON (6,000 lines: 6.6 MB, about 0.4 MB compressed). Event streams are skipped.
app.add_middleware(GZipMiddleware, minimum_size=2048, compresslevel=5)


@app.middleware("http")
async def guard(request: Request, call_next):
    global ALLOWED_HOSTS
    if ALLOWED_HOSTS is None:
        ALLOWED_HOSTS = local_names() | set(filter(None, os.environ.get("RL_ALLOWED_HOSTS", "").lower().split(",")))
    host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower() if request.headers.get("host") \
        else ""
    if host and host not in ALLOWED_HOSTS and host != "testserver" and not HOSTED:
        return JSONResponse({"error": "Unknown host"}, status_code=403)
    path = request.url.path
    if path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS") and \
            not path.startswith(CSRF_EXEMPT):
        auth_h = request.headers.get("authorization", "")
        if not auth_h.lower().startswith("bearer ") and request.headers.get("x-rl") != "1":
            return JSONResponse({"error": "Missing request header"}, status_code=403)
    if path.endswith(("/upload", "/uploads")) and request.method == "POST" and not _upload_allowed(request):
        return JSONResponse({"error": "Too many uploads at once. Wait a minute and try again."}, status_code=429,
                            headers={"Retry-After": "30"})
    rid = (request.headers.get("x-request-id") or "")[:64] or uuid.uuid4().hex[:16]
    tok = db.correlation.set(rid)
    t0 = time.monotonic()
    route = "unmatched"
    try:
        with telemetry.span(f"{request.method} {path}", **{"http.method": request.method}) as sp:
            resp = await call_next(request)
            r = request.scope.get("route")
            route = getattr(r, "path", None) or ("static" if not path.startswith(("/api/", "/metrics")) else "unmatched")
            sp.update_name(f"{request.method} {route}")
            sp.set_attribute("http.route", route)
            sp.set_attribute("http.status_code", resp.status_code)
    finally:
        db.correlation.reset(tok)
    telemetry.HTTP.labels(request.method, route, str(resp.status_code)).inc()
    telemetry.HTTP_SECONDS.labels(route).observe(time.monotonic() - t0)
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    resp.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(self), geolocation=(), payment=(), "
                                                  "usb=(), interest-cohort=()")
    resp.headers["X-Request-ID"] = rid
    if HOSTED:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp


# ------------------------------------------------------------ auth
class Ctx:
    def __init__(self, user, via=None):
        self.user = user
        self.via = via
        self.actor = ledger.actor(user, via)


def _is_local(request: Request):
    return (not HOSTED) and request.client and request.client.host in ("127.0.0.1", "::1", "localhost", "testclient")


def current(request: Request):
    """Who is calling, from an API token, the session cookie, or (personal mode on this Mac) nobody needed."""
    c = db.conn()
    auth_h = request.headers.get("authorization", "")
    if auth_h.lower().startswith("bearer "):
        t = db.api_token_lookup(auth_h[7:].strip(), c)
        if not t:
            raise HTTPException(401, "Invalid API token")
        with db.use_org(t["org_id"]):
            u = (db.member(t["user_id"], c) if t["user_id"] else None) or db.owner(c)
        return Ctx(u, "api") if u else None
    u = db.session_lookup(request.cookies.get("rl_session"), c)
    if u:
        return Ctx(u)
    if _is_local(request) and db.get_setting("mode", c) == "personal" and not db.get_setting("require_login", c):
        o = db.owner(c)
        if o:
            return Ctx(o)
    return None


async def auth(request: Request):
    """Resolves the caller off the event loop, then sets their organization in this request's own context, so
    every query the endpoint runs (and row-level security in PostgreSQL) is scoped to it."""
    ctx = await run_in_threadpool(current, request)
    if not ctx or not ctx.user:
        raise HTTPException(401, "Sign in first")
    db.current_org.set(int(ctx.user.get("org_id") or (0 if HOSTED else 1)))
    # a context variable set inside the worker thread wouldn't come back out, so decide there and set it here
    visibility.viewer.set(await run_in_threadpool(_scope, request, ctx))
    pid = request.path_params.get("pid") or request.query_params.get("project")
    telemetry.tag(org_id=db.current_org.get(), project_id=int(pid) if str(pid or "").isdigit() else None)
    return ctx


def _scope(request: Request, ctx: Ctx):
    """Submitters in a business org see only their own projects and lines (see visibility.py)."""
    c = db.conn()
    v = ctx.user if visibility.scoped(ctx.user, c) else None
    sha = request.path_params.get("sha")
    if v and sha:
        tok = visibility.viewer.set(v)
        try:
            if not visibility.file_ok(sha, c):
                raise HTTPException(404, "No such file")
        finally:
            visibility.viewer.reset(tok)
    return v


def owner_only(ctx: Ctx = Depends(auth)):
    if ctx.user["role"] not in ("owner", "admin"):
        raise HTTPException(403, "Only the owner or an admin can do that")
    return ctx


def if_match(request: Request):
    """The row_version from an If-Match header ("v12" or 12), or None."""
    h = (request.headers.get("if-match") or "").strip().strip('"').lstrip("Ww/").strip('"')
    if not h:
        return None
    try:
        return int(h.lstrip("v"))
    except ValueError as exc:
        raise HTTPException(400, "If-Match must look like \"v12\"") from exc


def fast_json(obj, headers=None):
    """A JSON response without FastAPI's per-value encoder walk (which cost ~70% of a 6,000-line listing)."""
    return Response(json.dumps(obj, default=str, separators=(",", ":")), media_type="application/json",
                    headers=headers)


def columns(rows):
    """Lines as a column table: key names once per shape instead of once per line (an exact round trip; the app
    turns them back into objects). {"shapes": [[keys...]], "rows": [[shape, v1, v2...]]}"""
    shapes, index, out = [], {}, []
    for r in rows:
        keys = tuple(r)
        i = index.get(keys)
        if i is None:
            i = index[keys] = len(shapes)
            shapes.append(list(keys))
        out.append([i, *r.values()])
    return {"shapes": shapes, "rows": out}


def tagged(obj):
    return JSONResponse(json.loads(json.dumps(obj, default=str)), headers={"ETag": f'"v{obj["row_version"]}"'})


def idempotent(request: Request, request_hash: str, fn):
    """Run fn once per Idempotency-Key; repeats get the stored response (spec item 62). The key is claimed in the
    database before the work starts, so retries that arrive while the first is still running (on any instance)
    wait for its answer instead of doing the work again."""
    key = (request.headers.get("idempotency-key") or "").strip()[:120]
    if not key:
        return fn()
    c = db.conn()
    with db.tx(c):
        mine = c.execute("INSERT INTO idempotency_keys(key,method,path,request_hash,status_code,response,created_at) "
                         "VALUES(?,?,?,?,NULL,NULL,?) ON CONFLICT DO NOTHING",
                         (key, request.method, request.url.path, request_hash, db.now())).rowcount == 1
    if not mine:
        deadline = time.monotonic() + 120
        while True:
            r = c.execute("SELECT * FROM idempotency_keys WHERE key=?", (key,)).fetchone()
            if r and r["request_hash"] != request_hash:
                raise HTTPException(422, "That Idempotency-Key was already used for a different request.")
            if r and r["status_code"] is not None:
                return JSONResponse(json.loads(r["response"] or "null"), status_code=r["status_code"],
                                    headers={"Idempotent-Replay": "true"})
            if not r:          # the first attempt failed and let go of the key: this one does the work
                return idempotent(request, request_hash, fn)
            if time.monotonic() > deadline:
                raise HTTPException(409, "The first request with this Idempotency-Key is still running.")
            time.sleep(0.05)
    try:
        out = fn()
    except BaseException:
        with db.tx(c):     # a failure isn't an answer: free the key so a retry can try again
            c.execute("DELETE FROM idempotency_keys WHERE key=? AND status_code IS NULL", (key,))
        raise
    body = json.loads(json.dumps(out, default=str))
    with db.tx(c):
        c.execute("UPDATE idempotency_keys SET status_code=200, response=? WHERE key=?", (json.dumps(body), key))
    return body


def _ascii(s):
    return "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\' else "_" for ch in (s or "file"))[:120]


def _set_session(resp, token):
    resp.set_cookie("rl_session", token, httponly=True, samesite="strict", max_age=30 * 86400, secure=HOSTED)


# ------------------------------------------------------------ app shell
def _index_html():
    p = APP_DIR / "index.html"
    if p.exists():
        return p.read_text()
    return ("<!doctype html><meta charset=utf-8><title>Receipt Ledger</title><body style='font:16px system-ui;"
            "padding:40px'><h1>Receipt Ledger</h1><p>The web app hasn't been built. Run <code>npm run build</code> "
            "in <code>web/</code>.</p>")


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(_index_html(), headers={"Cache-Control": "no-store"})


@app.get("/assets/{name:path}")
def assets(name: str):
    p = (APP_DIR / "assets" / name).resolve()
    if (APP_DIR / "assets").resolve() not in p.parents or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/favicon.svg")
def favicon():
    p = APP_DIR / "favicon.svg"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/svg+xml")


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": __version__}


@app.get("/metrics")
def metrics(request: Request):
    """Prometheus metrics. With RL_METRICS_TOKEN set, only for `Authorization: Bearer <token>`; without it, only for
    this computer (never on the hosted service, where the caller's address comes from a proxy header)."""
    tok = os.environ.get("RL_METRICS_TOKEN")
    if tok:
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {tok}".encode()):
            raise HTTPException(401, "Metrics need the metrics token")
    elif not _is_local(request):
        raise HTTPException(404, "Not found")
    return Response(telemetry.render(), media_type=telemetry.CONTENT_TYPE_LATEST)


@app.get("/readyz")
def readyz():
    """Ready only when the database answers and its schema is the one this code expects, so a load balancer never
    sends traffic to an instance that started before `rl migrate` ran."""
    c = db.conn()
    c.execute("SELECT 1").fetchone()
    v = migrate.version(c)
    body = {"ok": v >= migrate.latest(), "schema": v, "expected": migrate.latest(), "dialect": db.dialect()}
    return JSONResponse(body, status_code=200 if body["ok"] else 503)


@app.get("/api/state")
def state(request: Request):
    c = db.conn()
    ctx = current(request)
    onboarded = bool(db.get_setting("onboarded", c))
    # Before sign-in, the PIN picker on this computer needs names to choose from; nothing more (no email or role),
    # and the hosted service (email sign-in) lists nobody.
    users = [{"id": u["id"], "name": u["name"], "has_pin": bool(u["pin_hash"])}
             for u in db.members(c, include_inactive=False)] if onboarded and not ctx and not HOSTED else []
    return {
        "version": __version__, "onboarded": onboarded, "demo": bool(db.get_setting("demo_mode", c)),
        "mode": db.get_setting("mode", c), "hosted": HOSTED,
        "org_name": db.get_setting("org_name", c), "home_currency": db.get_setting("home_currency", c),
        "user": db.public_user(ctx.user) if ctx else None, "needs_login": onboarded and not ctx, "users": users,
        "local": bool(_is_local(request)), "theme": db.get_setting("theme", c),
        "ai": {"configured": provider.configured(c), "control": db.get_setting("ai_control", c),
               "provider": provider.name(c), "submission": provider.submission(),
               "warning": provider.submission_config_warning(c) or None},
        "active_project_id": ledger.default_project(c) if onboarded else None,
        "rec_prefix": db.get_setting("rec_prefix", c),
        "inbox_default": str(paths.inbox) if not onboarded else None,
        "sso": {"enabled": bool(db.get_setting("sso_enabled", c) and db.get_setting("meta_app_id", c)), "provider": "facebook"},
    }


@app.post("/api/login")
def login(request: Request, body: dict = Body(...)):
    """Sign in with email + password (hosted) or a person + PIN (on a computer). Misses are counted in the database
    per account and per address, so the lock holds across every server instance and doubles each time."""
    c = db.conn()
    who = str(body.get("email") or body.get("user_id") or "").strip().lower()
    ip = request.client.host if request.client else "?"
    keys = [f"acct:{who}", f"ip:{ip}"]
    wait = db.throttle_wait(keys, c)
    if wait:
        raise HTTPException(429, f"Too many tries. Wait {wait // 60 + 1} minute{'s' if wait > 60 else ''}.")
    u, secret_col = None, None
    if body.get("email"):
        r = c.execute("SELECT * FROM users WHERE email=?", (who,)).fetchone()
        if r and db.check_secret(str(body.get("password") or ""), r["password_hash"]):
            m = c.execute("SELECT org_id, role FROM memberships WHERE user_id=? AND active=1 ORDER BY org_id LIMIT 1",
                          (r["id"],)).fetchone()
            if m:
                db.current_org.set(m["org_id"])
                u, secret_col = dict(r) | {"role": m["role"], "org_id": m["org_id"]}, "password_hash"
    else:
        r = db.member(int(body.get("user_id") or 0), c) if str(body.get("user_id") or "").isdigit() else None
        if r and r["active"] and db.check_secret(str(body.get("pin") or ""), r["pin_hash"]):
            u, secret_col = r, "pin_hash"
    if not u:
        db.throttle_fail(keys, c)
        raise HTTPException(401, "That didn't match.")
    db.throttle_clear(keys[:1], c)
    if HOSTED and secret_col == "password_hash" and not u.get("email_verified_at"):
        _send_token(c, u, "verify")
        raise HTTPException(403, "Confirm your email first. We've sent a new link.")
    with db.tx(c):
        if db.needs_rehash(u[secret_col]):
            secret = body.get("password") if secret_col == "password_hash" else body.get("pin")
            c.execute(f"UPDATE users SET {secret_col}=? WHERE id=?", (db.hash_secret(str(secret)), u["id"]))
        token = db.create_session(u["id"], u.get("org_id") or db.current_org.get(), c=c)
    resp = JSONResponse({"ok": True, "user": db.public_user(u)})
    _set_session(resp, token)
    return resp


# ------------------------------------------------------------ email confirmation and password reset (hosted)
TOKEN_LIFE = {"verify": 24, "reset": 1, "invite": 72}   # hours


def _send_token(c, u, purpose, letter=None):
    """A one-use link for this person, emailed to them. Older unused links of the same kind stop working."""
    import secrets as _s
    from datetime import datetime, timedelta, timezone
    token = _s.token_urlsafe(32)
    exp = (datetime.now(timezone.utc) + timedelta(hours=TOKEN_LIFE[purpose])).replace(microsecond=0).isoformat()
    with db.tx(c):
        c.execute("UPDATE email_tokens SET used_at=? WHERE user_id=? AND purpose=? AND used_at IS NULL",
                  (db.now(), u["id"], purpose))
        c.execute("INSERT INTO email_tokens(token_hash,user_id,purpose,created_at,expires_at) VALUES(?,?,?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), u["id"], purpose, db.now(), exp))
    (letter or {"verify": mailer.verify, "reset": mailer.reset, "invite": mailer.invite}[purpose])(u["email"], token, c)
    return token


def _use_token(c, token, *purposes):
    h = hashlib.sha256(str(token or "").encode()).hexdigest()
    r = c.execute("SELECT * FROM email_tokens WHERE token_hash=?", (h,)).fetchone()
    r = r if r and r["purpose"] in purposes else None
    if not r or r["used_at"] or r["expires_at"] <= db.now():
        raise ledger.LedgerError("That link has expired or was already used. Ask for a new one.")
    with db.tx(c):
        c.execute("UPDATE email_tokens SET used_at=? WHERE token_hash=?", (db.now(), h))
    return c.execute("SELECT * FROM users WHERE id=?", (r["user_id"],)).fetchone()


def _sign_in_after_link(c, u):
    m = c.execute("SELECT org_id FROM memberships WHERE user_id=? AND active=1 ORDER BY org_id LIMIT 1",
                  (u["id"],)).fetchone()
    if not m:
        return JSONResponse({"ok": True})
    with db.use_org(m["org_id"]):
        with db.tx(c):
            token = db.create_session(u["id"], m["org_id"], c=c)
    resp = JSONResponse({"ok": True})
    _set_session(resp, token)
    return resp


@app.post("/api/signup/confirm")
def signup_confirm(body: dict = Body(...)):
    if not HOSTED:
        raise HTTPException(404, "Not available")
    c = db.conn()
    u = _use_token(c, body.get("token"), "verify")
    with db.tx(c):
        c.execute("UPDATE users SET email_verified_at=coalesce(email_verified_at, ?) WHERE id=?", (db.now(), u["id"]))
    return _sign_in_after_link(c, u)


@app.post("/api/password/forgot")
def password_forgot(request: Request, body: dict = Body(...)):
    """Always answers the same way, so it can't be used to find out who has an account."""
    if not HOSTED:
        raise HTTPException(404, "Not available")
    c = db.conn()
    email = (body.get("email") or "").strip().lower()
    keys = [f"reset:{email}", f"ip:{request.client.host if request.client else '?'}"]
    if email and not db.throttle_wait(keys, c):
        db.throttle_fail(keys[:1], c)     # at most a few reset emails per address per hour
        u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if u:
            _send_token(c, u, "reset")
    return {"ok": True, "message": "If that address has an account, we've emailed it a link."}


@app.post("/api/password/reset")
def password_reset(body: dict = Body(...)):
    if not HOSTED:
        raise HTTPException(404, "Not available")
    pw = str(body.get("password") or "")
    if len(pw) < 10:
        raise ledger.LedgerError("Passwords need at least 10 characters.")
    c = db.conn()
    u = _use_token(c, body.get("token"), "reset", "invite")
    with db.tx(c):
        c.execute("UPDATE users SET password_hash=?, email_verified_at=coalesce(email_verified_at, ?) WHERE id=?",
                  (db.hash_secret(pw), db.now(), u["id"]))
        c.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))     # signed out everywhere else
    db.throttle_clear([f"acct:{u['email']}"], c)
    return _sign_in_after_link(c, u)


def complete_sso(email: str, name: str | None = None, c=None):
    """Create/find the user for a Meta (Facebook Login) email and open a session (#8)."""
    c = c or db.conn()
    email = (email or "").strip().lower()
    domain = (db.get_setting("sso_domain", c) or "").strip().lower().lstrip("@")
    if not email or "@" not in email:
        raise ledger.LedgerError("Your Facebook account has no email; add one to sign in.")
    if domain and not email.endswith(f"@{domain}"):
        raise ledger.LedgerError("That Facebook account isn't part of this workspace.")
    have = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if have:
        uid = have["id"]
    else:
        with db.tx(c):
            uid = db.add_user(name or email.split("@")[0], "submitter", email, None, c=c)
            c.execute("UPDATE users SET email_verified_at=? WHERE id=?", (db.now(), uid))
    with db.tx(c):
        token = db.create_session(uid, c=c)
    return uid, token


def _sso_client():
    from authlib.integrations.starlette_client import OAuth
    oauth = OAuth()
    oauth.register(name="facebook", client_id=db.get_setting("meta_app_id"),
                   client_secret=db.secret("meta_app_secret"),
                   authorize_url="https://www.facebook.com/v22.0/oauth/dialog",
                   access_token_url="https://graph.facebook.com/v22.0/oauth/access_token",
                   api_base_url="https://graph.facebook.com/v22.0/",
                   client_kwargs={"scope": "email public_profile"})
    return oauth.create_client("facebook")


@app.get("/api/auth/sso/start")
async def sso_start(request: Request):
    """Meta (Facebook Login) OAuth start via Authlib."""
    if not db.get_setting("sso_enabled") or not db.get_setting("meta_app_id"):
        raise HTTPException(404, "Not available")
    redirect = str(request.base_url).rstrip("/") + "/api/auth/sso/callback"
    client = _sso_client()
    data = await client.create_authorization_url(redirect)
    if isinstance(data, dict):
        url = data.get("url") or data.get("uri")
        state = data.get("state")
        verifier = data.get("code_verifier") or data.get("verifier")
    else:
        url, state, verifier = data
    db.conn().execute("CREATE TABLE IF NOT EXISTS sso_states(state TEXT PRIMARY KEY, verifier TEXT, created_at TEXT)")
    with db.tx():
        db.conn().execute("INSERT OR REPLACE INTO sso_states VALUES(?,?,?)", (state, verifier or "", db.now()))
        db.conn().execute("DELETE FROM sso_states WHERE created_at < ?", (db.days_ago(1).isoformat(),))
    return RedirectResponse(url)


@app.get("/api/auth/sso/callback")
async def sso_callback(code: str, request: Request):
    """Meta (Facebook Login) OAuth callback via Authlib: code -> token -> /me."""
    if not db.get_setting("sso_enabled") or not db.get_setting("meta_app_id"):
        raise HTTPException(404, "Not available")
    state = request.query_params.get("state")
    verifier = None
    if state:
        c = db.conn()
        try:
            c.execute("CREATE TABLE IF NOT EXISTS sso_states(state TEXT PRIMARY KEY, verifier TEXT, created_at TEXT)")
            row = c.execute("SELECT verifier FROM sso_states WHERE state=?", (state,)).fetchone()
            if row:
                verifier = row["verifier"]
            with db.tx(c):
                c.execute("DELETE FROM sso_states WHERE state=?", (state,))
        except Exception:
            pass
    redirect = str(request.base_url).rstrip("/") + "/api/auth/sso/callback"
    client = _sso_client()
    kwargs = {"code": code, "redirect_uri": redirect}
    if verifier:
        kwargs["code_verifier"] = verifier
    token = None
    try:
        token = await client.fetch_access_token(**kwargs)
    except Exception:
        token = None
    if not token or not token.get("access_token"):
        # Fallback: Graph accepts the exchange as a GET; keeps login working if token-endpoint auth differs.
        import httpx
        try:
            r = httpx.get("https://graph.facebook.com/v22.0/oauth/access_token",
                          params={"client_id": db.get_setting("meta_app_id"), "redirect_uri": redirect,
                                  "client_secret": db.secret("meta_app_secret"), "code": code}, timeout=20)
            token = r.json() if r.status_code == 200 else None
        except Exception:
            token = None
    if not token or not token.get("access_token"):
        raise HTTPException(502, "Facebook sign-in failed.")
    try:
        info = await client.userinfo(token=token)
        info = dict(info) if not isinstance(info, dict) else info
    except Exception:
        import httpx
        u = httpx.get("https://graph.facebook.com/v22.0/me",
                      params={"fields": "id,name,email", "access_token": token["access_token"]}, timeout=20)
        info = u.json() if u.status_code == 200 else {}
    if not info.get("email"):
        raise HTTPException(401, "That Facebook account has no email.")
    _uid, token = complete_sso(info.get("email", ""), info.get("name"))
    resp = RedirectResponse(url="/", status_code=303)
    _set_session(resp, token)
    return resp


@app.post("/api/logout")
def logout(request: Request):
    db.drop_session(request.cookies.get("rl_session"))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("rl_session")
    return resp


# ------------------------------------------------------------ onboarding / sign-up
@app.post("/api/onboarding/test-key")
def onboarding_test_key(request: Request, body: dict = Body(...)):
    if db.get_setting("onboarded") and not current(request):
        raise HTTPException(401, "Sign in first")
    return ai.check_key(body.get("key") or None,
                        provider_name=body.get("provider") or body.get("ai_provider"),
                        base_url=body.get("base_url") or body.get("ai_ember_base_url"),
                        model=body.get("model") or body.get("ai_model_ember"))


def _setup_org(c, body, mode, owner_id):
    for k in ("org_name", "home_currency"):
        if body.get(k):
            db.set_setting(k, body[k].strip() if isinstance(body[k], str) else body[k], c)
    db.set_setting("mode", mode, c)
    db.set_setting("require_login", mode == "business" or HOSTED, c)
    db.set_setting("allow_self_approval", mode == "personal", c)
    c.execute("UPDATE organizations SET mode=?, name=coalesce(?, name) WHERE id=?",
              (mode, (body.get("org_name") or "").strip() or None, db.current_org.get()))


@app.post("/api/onboarding")
def onboarding(request: Request, body: dict = Body(...)):
    c = db.conn()
    if HOSTED:
        raise HTTPException(404, "Use sign-up on the hosted service")
    if db.get_setting("onboarded", c):
        raise HTTPException(409, "Already set up")
    if not _is_local(request):
        raise HTTPException(403, "Finish setup on the computer running Receipt Ledger.")
    is_demo = bool(body.get("demo"))
    mode = "personal" if is_demo else (body.get("mode") if body.get("mode") in ("personal", "business") else "personal")
    name = (body.get("name") or "").strip() or ("Demo User" if is_demo else "")
    if not name:
        raise ledger.LedgerError("Tell us your name.")
    pin = "" if is_demo else str(body.get("pin") or "").strip()
    if mode == "business" and len(pin) < 4:
        raise ledger.LedgerError("Business mode needs a PIN of at least 4 digits.")
    fp = body.get("first_project") or body.get("first_claim") or {}
    first_title = (fp.get("title") or "").strip() if isinstance(fp, dict) else ""
    if not is_demo and not first_title:
        raise ledger.LedgerError("Enter a project name.")
    setup_body = ({**body, "org_name": (body.get("org_name") or "").strip() or "Demo Workspace"}
                  if is_demo else body)
    with db.tx(c):
        c.execute("DELETE FROM memberships WHERE org_id=?", (db.current_org.get(),))
        oid = db.add_user(name, "owner", body.get("email"), pin or None, c=c)
        rv = body.get("reviewer") or body.get("approver") or {}
        if mode == "business" and (rv.get("name") or "").strip():
            rp = str(rv.get("pin") or "").strip()
            db.add_user(rv["name"], "reviewer", rv.get("email"), rp if len(rp) >= 4 else None, c=c)
        _setup_org(c, setup_body, mode, oid)
        db.set_setting("demo_mode", is_demo, c)
    folders = body.get("folders") or [{"key": k, "name": n, "color": col, "keywords": parsing.DEFAULT_KEYWORDS.get(k)}
                                      for k, n, col in parsing.CATEGORY_PRESETS[mode]]
    ledger.save_categories(folders, "setup", c)
    policy.replace_policies(body.get("policies") if body.get("policies") is not None else policy.PRESETS[mode], c)
    with db.tx(c):
        if body.get("ai_key"):
            db.set_setting("ai_key", body["ai_key"].strip(), c)
        if body.get("ai_ember_key"):
            db.set_setting("ai_ember_key", body["ai_ember_key"].strip(), c)
        if body.get("ai_provider") in ("gemini", "ember"):
            db.set_setting("ai_provider", body["ai_provider"], c)
        for k in ("ai_model_read", "ai_model_pilot", "ai_model_embed", "ai_model_ember", "ai_ember_base_url",
                  "date_format", "rec_prefix", "ai_daily_page_cap", "ai_confidence", "export_preset"):
            if body.get(k) not in (None, ""):
                db.set_setting(k, body[k], c)
        for k in ("ai_auto_read", "ai_auto_embed", "ai_no_store", "watch_enabled", "fx_auto", "split_detect", "require_memo"):
            if body.get(k) is not None:
                db.set_setting(k, bool(body[k]), c)
        if body.get("ai_control") in ("off", "assist", "pilot"):
            db.set_setting("ai_control", body["ai_control"], c)
        folder = (body.get("watch_folder") or str(paths.inbox)).strip()
        db.set_setting("watch_folders", [folder], c)
        if body.get("theme") in ("glass", "editorial"):
            db.set_setting("theme", body["theme"], c)
    try:
        Path(folder).expanduser().mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    imap = body.get("imap") or {}
    if imap.get("user") and imap.get("password"):
        with db.tx(c):
            for k in ("host", "user", "folder"):
                if imap.get(k):
                    db.set_setting(f"imap_{k}", imap[k], c)
            db.set_setting("imap_password", imap["password"], c)
            db.set_setting("imap_enabled", True, c)
    o = db.owner(c)
    if is_demo:
        from . import sample
        sample.load(ledger.actor(o))
    else:
        p = projects.create_project(first_title, ledger.actor(o), client_name=fp.get("client_name"),
                                    purpose=fp.get("purpose"), submitter_id=o["id"], c=c)
        projects.set_active(p["id"], c)
    with db.tx(c):
        db.set_setting("onboarded", True, c)
        audit.log(ledger.actor(o), "app.setup", "settings", None, {"mode": mode, "demo": is_demo}, c)
        token = db.create_session(o["id"], c=c)
    resp = JSONResponse({"ok": True})
    _set_session(resp, token)
    return resp


@app.post("/api/signup")
def signup(request: Request, body: dict = Body(...)):
    """Hosted: a new organization with its owner. The account works once its email is confirmed. The answer is the
    same whether or not the address already has an account; that person gets an email saying so instead."""
    if not HOSTED:
        raise HTTPException(404, "Not available")
    email = (body.get("email") or "").strip().lower()
    pw = str(body.get("password") or "")
    name = (body.get("name") or "").strip()
    org = (body.get("org_name") or "").strip() or f"{name}'s team"
    if not email or "@" not in email or len(pw) < 10 or not name:
        raise ledger.LedgerError("Enter your name, email and a password of at least 10 characters.")
    c = db.conn()
    done = {"ok": True, "check_email": True,
            "message": f"Check {email} for a link to confirm your address. It works for 24 hours."}
    keys = [f"signup:{email}", f"ip:{request.client.host if request.client else '?'}"]
    if db.throttle_wait(keys, c):
        return done
    db.throttle_fail(keys[:1], c)
    have = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if have:
        if have["email_verified_at"]:
            _send_token(c, have, "reset", letter=mailer.already)
        else:
            _send_token(c, have, "verify")
        return done
    import secrets as _s
    with db.tx(c):
        oid = c.insert("organizations", {"name": org[:120], "mode": "business" if body.get("mode") == "business"
                                         else "personal", "inbound_token": _s.token_hex(12), "created_at": db.now()})
    with db.use_org(oid):
        with db.tx(c):
            uid = db.add_user(name, "owner", email, password=pw, c=c)
            _setup_org(c, body | {"org_name": org}, "business" if body.get("mode") == "business" else "personal", uid)
        mode = db.get_setting("mode", c)
        ledger.save_categories([{"key": k, "name": n, "color": col, "keywords": parsing.DEFAULT_KEYWORDS.get(k)}
                                for k, n, col in parsing.CATEGORY_PRESETS[mode]], "setup", c)
        policy.replace_policies(policy.PRESETS[mode], c)
        with db.tx(c):
            db.set_setting("onboarded", True, c)
            audit.log(f"user:{uid}:{name}", "app.signup", "settings", None, {"org": org}, c)
        _send_token(c, c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone(), "verify")
    return done


# ------------------------------------------------------------ ledger lines
@app.get("/api/overview")
def get_overview(project: str = "all", ctx: Ctx = Depends(auth)):
    ov = ledger.overview(project)
    ov["jobs"] = jobs.summary()
    return fast_json(ov)


@app.get("/api/review/exceptions")
def list_exceptions(project: str = "all", ctx: Ctx = Depends(auth)):
    return {"exceptions": ledger.exceptions(project), "count": len(ledger.exceptions(project))}


@app.get("/api/entries")
def get_entries(project: str = "all", category: str | None = None, status: str | None = None, q: str | None = None,
                kind: str | None = None, date_from: str | None = None, date_to: str | None = None,
                verification: str | None = None, sort: str | None = None, include_deleted: bool = False,
                view: str | None = None, ctx: Ctx = Depends(auth)):
    rows = ledger.list_entries(project, category, status, q, kind, date_from, date_to, verification, include_deleted,
                               sort, limit=None)
    return fast_json(columns(rows) if view == "columns" else rows, {"X-Total-Count": str(len(rows))})


@app.get("/api/entries/{eid}")
def get_entry(eid: int, ctx: Ctx = Depends(auth)):
    return tagged(ledger.get_entry(eid))


async def _read_upload(f: UploadFile) -> bytes:
    data = await f.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise ledger.LedgerError(f"{f.filename}: files over 25 MB aren't accepted.")
    return data


@app.post("/api/uploads")
async def upload(request: Request, file: list[UploadFile] = File(...), display: UploadFile | None = File(None),
                 project_id: str | None = Form(None), category: str | None = Form(None),
                 source: str = Form("upload"), ctx: Ctx = Depends(auth)):
    blobs = [(f.filename or "upload", await _read_upload(f), f.content_type) for f in file]
    disp = await display.read() if display else None
    target = "auto" if project_id in (None, "", "auto") else (None if project_id == "inbox" else int(project_id))
    h = hashlib.sha256(json.dumps([[n, hashlib.sha256(d).hexdigest()] for n, d, _ in blobs] +
                                  [project_id, category, source]).encode()).hexdigest()

    def work():
        out = []
        expanded = []
        for name, data, ctype in blobs:
            if vault.sniff(data, name) == "application/zip":
                try:
                    expanded += [(n, d, None) for n, d in vault.unzip_safely(data)]
                except vault.RejectedFile as e:
                    out.append({"name": name, "error": str(e)})
            else:
                expanded.append((name, data, ctype))
        new_ids = []
        for name, data, ctype in expanded:
            try:
                res = ledger.ingest(data, name, ctx.actor, mime=ctype, project_id=target, category=category or None,
                                    source=source if source in ("upload", "phone") else "upload",
                                    user_id=ctx.user["id"], display=disp if len(expanded) == 1 else None)
                out.append({"name": name, **res})
                if not res.get("skipped"):
                    new_ids.append(res["entry_id"])
                    jobs.enqueue("pages", {"sha": res["sha"]}, lane="bulk", idempotency_key=f"pages:{res['sha']}")
                events.publish(db.current_org.get(), "upload", {"name": name, "entry_id": res.get("entry_id"),
                                                                "duplicate_of": res.get("duplicate_of")})
            except ledger.LedgerError as e:
                out.append({"name": name, "error": str(e)})
        if new_ids and ai.configured() and db.get_setting("ai_auto_read"):
            ai.queue_reads(new_ids, lane="fast" if len(new_ids) <= 10 else "bulk")
        return out

    return await run_in_threadpool(idempotent, request, h, work)   # parsing and filing stay off the event loop


@app.post("/api/uploads/preflight")
def upload_preflight(body: dict = Body(...), ctx: Ctx = Depends(auth)):
    return {"known": ledger.preflight(body.get("shas") or [])}


@app.post("/api/capture/check")
async def capture_check(file: UploadFile = File(...), ctx: Ctx = Depends(auth)):
    data = await _read_upload(file)
    return vault.quality(data)


@app.post("/api/uploads/presign")
def upload_presign(body: dict = Body(...), ctx: Ctx = Depends(auth)):
    """Hosted: browser uploads go straight to object storage (spec item 61); then /api/uploads/finalize."""
    st = storage.get()
    if not flags.on("direct_uploads"):
        return {"uploads": [], "direct": False}
    out = []
    for f in (body.get("files") or [])[:100]:
        sha = (f.get("sha256") or "").lower()
        if len(sha) != 64:
            raise ledger.LedgerError("Each file needs its SHA-256.")
        key = f"incoming/{db.current_org.get()}/{sha}"
        out.append({"sha256": sha, "key": key, "post": st.presign_put(key, f.get("type") or "application/octet-stream",
                                                                       MAX_UPLOAD_BYTES)})
    return {"uploads": out, "direct": st.kind == "s3"}


@app.post("/api/uploads/finalize")
def upload_finalize(request: Request, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    """Hosted: files the browser put in the bucket are checked (type, size, hash) and filed. Idempotent."""
    st = storage.get()
    items = (body.get("uploads") or [])[:100]
    h = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()

    def work():
        out = []
        for it in items:
            key = it.get("key") or ""
            if not key.startswith(f"incoming/{db.current_org.get()}/"):
                out.append({"name": it.get("name"), "error": "Unknown upload"})
                continue
            try:
                data = st.get(key)
            except Exception:
                out.append({"name": it.get("name"), "error": "Upload not found"})
                continue
            if hashlib.sha256(data).hexdigest() != (it.get("sha256") or "").lower():
                out.append({"name": it.get("name"), "error": "The uploaded bytes don't match their fingerprint"})
                continue
            try:
                pid = body.get("project_id")
                res = ledger.ingest(data, it.get("name") or "upload", ctx.actor, mime=it.get("type"),
                                    project_id="auto" if pid in (None, "", "auto") else pid, user_id=ctx.user["id"])
                out.append({"name": it.get("name"), **res})
            except ledger.LedgerError as e:
                out.append({"name": it.get("name"), "error": str(e)})
            finally:
                try:
                    st.delete(key)
                except Exception:
                    pass
        ids = [o["entry_id"] for o in out if o.get("entry_id") and not o.get("skipped")]
        if ids and ai.configured() and db.get_setting("ai_auto_read"):
            ai.queue_reads(ids)
        return out

    return idempotent(request, h, work)


@app.post("/api/entries")
def add_line(request: Request, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    h = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    return idempotent(request, h, lambda: ledger.add_line(body.get("kind"), body, ctx.actor, ctx.user["id"]))


@app.patch("/api/entries/{eid}")
def patch_entry(eid: int, request: Request, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    return tagged(ledger.update_entry(eid, body, ctx.actor, expect_version=if_match(request)))


@app.put("/api/entries/{eid}/allocations")
def put_allocations(eid: int, request: Request, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    return tagged(ledger.set_allocations(eid, body.get("allocations") or [], ctx.actor,
                                         expect_version=if_match(request)))


@app.post("/api/entries/{eid}/verify")
def verify_entry(eid: int, body: dict = Body(default={}), ctx: Ctx = Depends(auth)):
    return tagged(ledger.verify_entry(eid, ctx.user, ctx.actor, bool(body.get("verified", True))))


@app.delete("/api/entries/{eid}")
def del_entry(eid: int, ctx: Ctx = Depends(auth)):
    return ledger.delete_entry(eid, ctx.actor)


@app.post("/api/entries/{eid}/restore")
def restore_entry(eid: int, ctx: Ctx = Depends(auth)):
    return ledger.restore_entry(eid, ctx.actor)


@app.post("/api/entries/bulk")
def bulk(body: dict = Body(...), ctx: Ctx = Depends(auth)):
    ids = [int(i) for i in body.get("ids") or []][:1000]
    action, value = body.get("action"), body.get("value")
    done, errors = 0, []
    for eid in ids:
        try:
            if action == "move":
                ledger.update_entry(eid, {"project_id": value}, ctx.actor)
            elif action == "category":
                ledger.update_entry(eid, {"category_key": value}, ctx.actor)
            elif action in ("verify", "unverify"):
                ledger.verify_entry(eid, ctx.user, ctx.actor, action == "verify")
            elif action == "delete":
                ledger.delete_entry(eid, ctx.actor)
            elif action == "restore":
                ledger.restore_entry(eid, ctx.actor)
            elif action == "not_dup":
                ledger.update_entry(eid, {"not_dup": True}, ctx.actor)
            elif action == "read":
                ai.queue_reads([eid], lane="bulk" if len(ids) > 10 else "fast")
            else:
                raise ledger.LedgerError("Unknown action")
            done += 1
        except ledger.LedgerError as e:
            errors.append({"id": eid, "error": str(e)})
    return {"done": done, "errors": errors}


@app.post("/api/entries/{eid}/read")
def ai_read(eid: int, ctx: Ctx = Depends(auth)):
    if not ai.configured():
        raise ledger.LedgerError("Add a Gemini API key in Settings → AI first.")
    return {"queued": ai.queue_reads([eid])}


@app.get("/api/entries/{eid}/extraction")
def extraction(eid: int, ctx: Ctx = Depends(auth)):
    r = db.conn().execute("SELECT id, model, fields_json, latency_ms, tokens_in, tokens_out, created_at FROM extractions "
                          "WHERE entry_id=? ORDER BY id DESC LIMIT 1", (eid,)).fetchone()
    if not r:
        raise HTTPException(404, "Not read yet")
    r["fields"] = json.loads(r.pop("fields_json") or "{}")
    return r


@app.get("/api/entries/{eid}/history")
def entry_history(eid: int, ctx: Ctx = Depends(auth)):
    return audit.history("entry", eid)


@app.post("/api/entries/{eid}/redactions/suggest")
def suggest_redactions(eid: int, body: dict = Body(default={}), ctx: Ctx = Depends(auth)):
    return {"boxes": ai.redactions_for(eid, int(body.get("page") or 0))}


@app.get("/api/entries/{eid}/split")
def split_suggest(eid: int, ctx: Ctx = Depends(auth)):
    return splitter.suggest(eid)


@app.post("/api/entries/{eid}/split")
def split_do(eid: int, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    return splitter.split(eid, body.get("groups") or [], ctx.actor, ctx.user["id"])


@app.post("/api/duplicates/{flag_id}")
def duplicate_decision(flag_id: int, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    return ledger.resolve_duplicate(flag_id, body.get("decision"), ctx.user, ctx.actor)


# ------------------------------------------------------------ files & pages
@app.get("/api/files/{sha}")
def get_file(sha: str, ctx: Ctx = Depends(auth)):
    """Originals are downloads, never rendered by the browser: the viewer shows page images."""
    row = vault.file_row(sha)
    if not row:
        raise HTTPException(404, "No such file")
    mime = row["mime"] or "application/octet-stream"
    if mime in ("text/html", "message/rfc822") or mime.startswith("text/"):
        mime = "text/plain; charset=utf-8"
    return Response(vault.read(sha), media_type=mime, headers={
        "Cache-Control": "private, max-age=31536000, immutable",
        "Content-Disposition": f'attachment; filename="{_ascii(row["original_name"] or sha)}"',
        "Content-Security-Policy": "sandbox; default-src 'none'"})


@app.get("/api/files/{sha}/text")
def get_file_text(sha: str, ctx: Ctx = Depends(auth)):
    row = vault.file_row(sha)
    if not row:
        raise HTTPException(404, "No such file")
    return {"text": row["text"] or "", "mime": row["mime"]}


@app.get("/api/files/{sha}/thumb")
def get_thumb(sha: str, ctx: Ctx = Depends(auth)):
    if not vault.file_row(sha):   # thumbnails are stored by content hash: check the file is this organization's
        raise HTTPException(404, "No preview")
    data = vault.thumb(sha)
    if not data:
        raise HTTPException(404, "No preview")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=31536000"})


@app.get("/api/files/{sha}/pages")
def file_pages(sha: str, ctx: Ctx = Depends(auth)):
    return pages.describe(sha)


@app.get("/api/files/{sha}/pages/{n}")
def get_page(sha: str, n: int, dpi: int = 144, ctx: Ctx = Depends(auth)):
    data = pages.jpeg(sha, n, max(50, min(200, dpi)))
    if data is None:
        raise HTTPException(404, "No page")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=600"})


@app.post("/api/files/{sha}/pages/{n}/rotate")
def rotate_page(sha: str, n: int, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    deg = int(body.get("degrees") or 90)
    locked = db.conn().execute("SELECT 1 FROM entry_page_links l JOIN ledger_entries e ON e.id=l.entry_id JOIN projects p "
                               "ON p.id=e.project_id WHERE l.file_sha=? AND p.status IN ('ready_for_review',"
                               "'approved_locked','paid','archived') LIMIT 1", (sha,)).fetchone()
    if locked:
        raise ledger.Locked("That page belongs to a locked project.")
    r = pages.rotate(sha, n, deg)
    audit.log(ctx.actor, "page.rotate", "file", None, {"sha": sha, "page": n, "rotation": r})
    return {"rotation": r}


# ------------------------------------------------------------ search
@app.get("/api/search")
def search(q: str, project: str = "all", ctx: Ctx = Depends(auth)):
    return fast_json(ledger.list_entries(project=project, q=q, limit=100))


@app.get("/api/search/semantic")
def semantic(q: str, project: str = "all", ctx: Ctx = Depends(auth)):
    if not ai.configured():
        raise ledger.LedgerError("Meaning search needs a Gemini API key (Settings → AI).")
    return ai.semantic_search(q, 30, project)


# ------------------------------------------------------------ folders, settings, people
@app.get("/api/folders")
def get_folders(ctx: Ctx = Depends(auth)):
    return ledger.categories(include_archived=True)


@app.put("/api/folders")
def put_folders(body: list = Body(...), ctx: Ctx = Depends(owner_only)):
    return ledger.save_categories(body, ctx.actor)


SETTABLE = set(db.DEFAULTS) - {"onboarded", "demo_mode", "backup_last", "imap_last_sync"}


@app.get("/api/settings")
def get_settings(ctx: Ctx = Depends(auth)):
    s = db.all_settings()
    if HOSTED:   # the server's own folders are nobody's business, and these settings can't be changed there
        s["locked"] = sorted(db.HOSTED_LOCKED)
        s.update({k: db.get_setting(k) for k in db.HOSTED_LOCKED})
    else:
        s["paths"] = {"data": str(paths.root), "inbox": str(paths.inbox), "exports": str(paths.exports),
                      "backups": str(paths.backups), "python": sys.executable,
                      "launcher": str(Path(__file__).resolve().parents[1] / "rl.py")}
    s["inbound"] = _inbound_info()
    return s


def _inbound_info():
    c = db.conn()
    o = c.execute("SELECT inbound_token FROM organizations WHERE id=?", (db.current_org.get(),)).fetchone()
    return {"token": o and o["inbound_token"], "domain": os.environ.get("RL_INBOUND_DOMAIN", ""),
            "webhook": "/api/inbound/<token>"}


@app.patch("/api/settings")
def patch_settings(body: dict = Body(...), ctx: Ctx = Depends(owner_only)):
    c = db.conn()
    changed = []
    with db.tx(c):
        for k, v in body.items():
            if k not in SETTABLE:
                continue
            if k in db.SECRET_KEYS and isinstance(v, dict):
                continue
            if HOSTED and k in db.HOSTED_LOCKED:
                if v == db.get_setting(k, c):   # a settings page saving everything back unchanged is fine
                    continue
                raise HTTPException(403, "That setting can't be changed on the hosted service.")
            if k == "ai_prices":
                try:
                    v = body[k] = pricing.validate(v)
                except ValueError as e:
                    raise ledger.LedgerError(str(e)) from e
            if HOSTED and k == "imap_host" and v:
                try:
                    netguard.check(str(v), int(body.get("imap_port") or db.get_setting("imap_port", c) or 993))
                except netguard.Blocked as e:
                    raise ledger.LedgerError(str(e)) from e
            if k == "ai_control" and v not in ("off", "assist", "pilot"):
                raise ledger.LedgerError("AI control must be off, assist or pilot")
            if k == "ai_provider" and v not in ("gemini", "ember"):
                raise ledger.LedgerError("AI provider must be gemini or ember")
            if k == "mode" and v not in ("personal", "business"):
                raise ledger.LedgerError("Mode must be personal or business")
            if k == "team_visibility" and v not in ("own", "all"):
                raise ledger.LedgerError("team_visibility is own or all")
            if k == "theme" and v not in ("glass", "editorial"):
                raise ledger.LedgerError("Theme must be glass or editorial")
            if k == "watch_folders":
                v = [str(x).strip() for x in (v or []) if str(x).strip()]
            if k == "mileage_rates":
                v = [{"from": ledger.valid_date(x["from"]), "rate": str(x["rate"]), "note": x.get("note") or ""}
                     for x in v or [] if money.to_micros(x.get("rate")) is not None]
            if k == "rec_prefix":
                v = (v or "REC-")[:8]
            db.set_setting(k, v.strip() if isinstance(v, str) else v, c)
            changed.append(k)
        if changed:
            audit.log(ctx.actor, "settings.update", "settings", None,
                      {k: ("(secret)" if k in db.SECRET_KEYS else body[k]) for k in changed}, c)
    return get_settings(ctx)


@app.post("/api/settings/ai/test")
def test_ai(body: dict = Body(default={}), ctx: Ctx = Depends(owner_only)):
    return ai.check_key(body.get("key") or None)


@app.get("/api/usage")
def usage(days: int = 31, ctx: Ctx = Depends(auth)):
    from . import bench
    c = db.conn()
    spent = governor.total_spent(c)
    tripped, why = governor.tripped(c)
    return {**metering.summary(days), "latency": bench.live_latency(days),
            "spend": {"spent_micros": spent, "spent_usd": spent / 1_000_000,
                      "soft_micros": governor.SOFT_STOP_MICROS, "hard_micros": governor.HARD_STOP_MICROS,
                      "ceiling_micros": governor.CEILING_MICROS,
                      "soft_tripped": tripped, "soft_reason": why or None}}


@app.get("/api/spend")
def spend(ctx: Ctx = Depends(auth)):
    c = db.conn()
    spent = governor.total_spent(c)
    tripped, why = governor.tripped(c)
    ok, emb_reason = provider.embeddings_available(c)
    return {"provider": provider.name(c), "submission": provider.submission(),
            "spent_micros": spent, "spent_usd": spent / 1_000_000,
            "soft_micros": governor.SOFT_STOP_MICROS, "hard_micros": governor.HARD_STOP_MICROS,
            "ceiling_micros": governor.CEILING_MICROS, "soft_tripped": tripped, "reason": why or None,
            "embeddings_available": ok, "embeddings_reason": emb_reason if not ok else None,
            "rows": [dict(r) for r in governor.ledger_rows(c)]}


@app.get("/api/alerts/cost")
def cost_alert(ctx: Ctx = Depends(auth)):
    return metering.anomaly()


@app.get("/api/spend/trace")
def spend_trace(ctx: Ctx = Depends(auth)):
    """Download the prompt/token trace as JSON (item 4). Complete or refuse."""
    import json as _json
    c = db.conn()
    rows = governor.export_rows(c)
    out = []
    total = 0
    for r in rows:
        if r["status"] != "settled":
            continue
        total += int(r["cost_micros"] or 0)
        out.append({"ts": r["ts"], "call_id": r["call_id"], "model": r["model"], "kind": r["kind"],
                    "project_id": r["project_id"], "prompt": r["prompt"], "prompt_hash": r["prompt_hash"],
                    "prompt_tokens": r["prompt_tokens"], "cached_tokens": r["cached_tokens"],
                    "output_tokens": r["output_tokens"], "cost_micros": r["cost_micros"],
                    "rate_snapshot": r["rate_snapshot"], "running_total_micros": total})
    body = {"cap_usd": 10.0, "total_micros": total, "rows": out}
    return Response(_json.dumps(body, indent=1), media_type="application/json",
                    headers={"Content-Disposition": "attachment; filename=spend_trace.json"})


@app.get("/api/usage/corrections")
def usage_corrections(days: int = 90, ctx: Ctx = Depends(auth)):
    """Where people had to fix what the reader found (spec item 94): field, pattern, vendor and file type."""
    from . import bench
    rep = bench.corrections(days)
    rep["hard_examples"] = rep["hard_examples"][:10]
    return rep


@app.post("/api/settings/api-token")
def new_token(ctx: Ctx = Depends(owner_only)):
    t = db.new_api_token(ctx.user["id"])
    audit.log(ctx.actor, "settings.api_token", "settings", None, {"action": "created"})
    return {"token": t}


@app.delete("/api/settings/api-token")
def revoke_token(ctx: Ctx = Depends(owner_only)):
    db.revoke_api_tokens()
    audit.log(ctx.actor, "settings.api_token", "settings", None, {"action": "revoked"})
    return {"ok": True}


@app.post("/api/settings/logo")
async def set_logo(file: UploadFile = File(...), ctx: Ctx = Depends(owner_only)):
    """The header logo on packet PDFs (spec item 117). PNG or JPEG."""
    data = await _read_upload(file)

    def work():
        if vault.sniff(data, file.filename or "") not in ("image/png", "image/jpeg"):
            raise ledger.LedgerError("Use a PNG or JPEG image for the logo.")
        try:
            sha, _ = vault.store(data, file.filename or "logo.png", channel="upload", uploaded_by=ctx.user["id"])
        except vault.RejectedFile as e:
            raise ledger.LedgerError(str(e)) from e
        db.set_setting("packet_logo_sha", sha)
        audit.log(ctx.actor, "settings.logo", "settings", None, {"sha": sha})
        return {"sha": sha}
    return await run_in_threadpool(work)


@app.delete("/api/settings/logo")
def clear_logo(ctx: Ctx = Depends(owner_only)):
    db.set_setting("packet_logo_sha", None)
    audit.log(ctx.actor, "settings.logo", "settings", None, {"sha": None})
    return {"ok": True}


@app.get("/api/policies")
def get_policies(ctx: Ctx = Depends(auth)):
    return {"rules": policy.list_policies(), "kinds": policy.KINDS, "presets": policy.PRESETS}


@app.put("/api/policies")
def put_policies(body: list = Body(...), ctx: Ctx = Depends(owner_only)):
    rules = policy.replace_policies(body)
    audit.log(ctx.actor, "policies.save", "settings", None, {"rules": len(rules)})
    return rules


@app.get("/api/users")
def get_users(ctx: Ctx = Depends(auth)):
    return [db.public_user(u) for u in db.members()]


ROLES = ("owner", "admin", "submitter", "reviewer")


@app.post("/api/users")
def add_user(body: dict = Body(...), ctx: Ctx = Depends(owner_only)):
    name = (body.get("name") or "").strip()
    role = body.get("role") if body.get("role") in ROLES else "submitter"
    pin = str(body.get("pin") or "")
    if not name:
        raise ledger.LedgerError("Name is required")
    if pin and len(pin) < 4:
        raise ledger.LedgerError("PINs need at least 4 digits")
    if role == "owner" and ctx.user["role"] != "owner":
        raise HTTPException(403, "Only the owner can add owners")
    c = db.conn()
    with db.tx(c):
        uid = db.add_user(name, role, body.get("email"), pin or None,
                          None if HOSTED else (body.get("password") or None), c=c)
        audit.log(ctx.actor, "user.add", "user", uid, {"name": name, "role": role}, c)
    if HOSTED and body.get("email"):   # they choose their own password from the invitation link
        _send_token(c, c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone(), "invite")
    return get_users(ctx)


RANK = {"owner": 3, "admin": 2}


def _active_owners(c):
    return c.execute("SELECT COUNT(*) AS n FROM memberships WHERE org_id=? AND role='owner' AND active=1",
                     (db.current_org.get(),)).fetchone()["n"]


@app.patch("/api/users/{uid}")
def edit_user(uid: int, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    """Edit a person. Sign-in details (PIN, password, email) belong to their owner: you change your own after
    proving the current one, and you can reset someone else's only if you outrank them. Nobody but an owner
    touches an owner."""
    me = ctx.user
    self_edit = me["id"] == uid
    admin = me["role"] in ("owner", "admin")
    if not admin and not self_edit:
        raise HTTPException(403, "Only the owner can change other people")
    c = db.conn()
    target = db.member(uid, c)
    if not target:
        raise HTTPException(404, "No such person")
    mine, theirs = RANK.get(me["role"], 1), RANK.get(target["role"], 1)
    outranks = mine > theirs
    owner_on_owner = me["role"] == "owner" and target["role"] == "owner"
    creds = [k for k in ("pin", "password", "clear_pin", "email") if body.get(k) not in (None, "", False)]
    if creds and not self_edit and not outranks:
        raise HTTPException(403, "Only that person can change their own sign-in details.")
    if self_edit and creds:
        has = [x for x in (target["pin_hash"], target["password_hash"]) if x]
        cur = str(body.get("current") or "")
        if has and not any(db.check_secret(cur, h) for h in has):
            raise HTTPException(403, "Enter your current PIN or password to change sign-in details.")
    if not self_edit and not outranks and not owner_on_owner and any(k in body for k in ("name", "role", "active")):
        raise HTTPException(403, "You can't change someone with the same or a higher role.")
    u_sets, m_sets = {}, {}
    if "name" in body and (body["name"] or "").strip():
        u_sets["name"] = body["name"].strip()[:80]
    if "email" in body and (self_edit or outranks):
        u_sets["email"] = (body["email"] or "").strip().lower() or None
    if "role" in body and admin and body["role"] in ROLES:
        if self_edit and body["role"] != me["role"]:
            raise ledger.LedgerError("You can't change your own role.")
        if body["role"] == "owner" and me["role"] != "owner":
            raise HTTPException(403, "Only the owner can make owners")
        if owner_on_owner and body["role"] != "owner" and _active_owners(c) < 2:
            raise ledger.LedgerError("Keep at least one owner.")
        m_sets["role"] = body["role"]
    if "active" in body and admin and not self_edit:
        if owner_on_owner and not body["active"] and _active_owners(c) < 2:
            raise ledger.LedgerError("Keep at least one owner.")
        m_sets["active"] = int(bool(body["active"]))
        m_sets["deactivated_at"] = None if body["active"] else db.now()
    if body.get("pin"):
        if len(str(body["pin"])) < 4:
            raise ledger.LedgerError("PINs need at least 4 digits")
        u_sets["pin_hash"] = db.hash_secret(str(body["pin"]))
    if body.get("password"):
        if len(str(body["password"])) < 10:
            raise ledger.LedgerError("Passwords need at least 10 characters")
        u_sets["password_hash"] = db.hash_secret(str(body["password"]))
    if body.get("clear_pin") and db.get_setting("mode", c) == "personal":
        u_sets["pin_hash"] = None
    with db.tx(c):
        if u_sets:
            c.execute(f"UPDATE users SET {','.join(k + '=?' for k in u_sets)} WHERE id=?", [*u_sets.values(), uid])
        if m_sets:
            c.execute(f"UPDATE memberships SET {','.join(k + '=?' for k in m_sets)} WHERE user_id=? AND org_id=?",
                      [*m_sets.values(), uid, db.current_org.get()])
        if m_sets.get("active") == 0 or ({"pin_hash", "password_hash"} & set(u_sets) and not self_edit):
            c.execute("DELETE FROM sessions WHERE user_id=? AND org_id=?", (uid, db.current_org.get()))
        if u_sets or m_sets:
            audit.log(ctx.actor, "user.update", "user", uid,
                      {k: ("(changed)" if k.endswith("_hash") else v) for k, v in {**u_sets, **m_sets}.items()}, c)
    return get_users(ctx)


# ------------------------------------------------------------ exchange rates
@app.get("/api/fx")
def get_fx(currency: str, base: str | None = None, day: str | None = None, ctx: Ctx = Depends(auth)):
    got = fx.lookup(currency, base or ledger.home_currency(), day or db.today())
    return {"rate": money.micros_str(got["rate_micros"]) if got else None, **(got or {}), "coverage": fx.coverage()}


@app.post("/api/fx/refresh")
def fx_refresh(ctx: Ctx = Depends(owner_only)):
    return {"rates": fx.refresh(), "coverage": fx.coverage()}


@app.post("/api/fx/import")
async def fx_import(file: UploadFile = File(...), ctx: Ctx = Depends(owner_only)):
    data = await file.read(60 * 1024 * 1024)
    return await run_in_threadpool(lambda: {"rates": fx.import_ecb(data), "coverage": fx.coverage()})


@app.post("/api/fx/manual")
def fx_manual(body: dict = Body(...), ctx: Ctx = Depends(auth)):
    """A typed rate changes what every line in that currency on that day is worth, so in business mode only
    reviewers, admins and owners set one, and each is written to the audit log."""
    c = db.conn()
    if db.get_setting("mode", c) != "personal" and ctx.user["role"] not in ("reviewer", "admin", "owner"):
        raise HTTPException(403, "Only reviewers, admins and owners set exchange rates.")
    day = ledger.valid_date(body.get("day"))
    cur, base = (body.get("currency") or "").upper(), (body.get("base") or ledger.home_currency()).upper()
    micros = fx.set_manual(day, cur, base, body.get("rate"), c)
    audit.log(ctx.actor, "fx.manual", "fx_rate", None, {"day": day, "currency": cur, "base": base,
                                                       "rate_micros": micros}, c)
    return {"ok": True}


# ------------------------------------------------------------ system, audit, backups
@app.get("/api/system")
def system(ctx: Ctx = Depends(auth)):
    c = db.conn()
    vault_bytes = 0 if HOSTED else (sum(f.stat().st_size for f in paths.vault.rglob("*") if f.is_file())
                                    if paths.vault.exists() else 0)
    counts = {t: c.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"]
              for t in ("ledger_entries", "source_files", "projects", "audit_events", "statement_lines")}
    out = {"version": __version__, "dialect": db.dialect(), "schema": migrate.version(c), "hosted": HOSTED,
           "storage": storage.get().kind, "sandbox": sandbox.describe(), "scanner": bool(vault.scanner()),
           "counts": counts, "import": importers.status(), "jobs": jobs.summary(), "fx": fx.coverage(),
           "backup_last": db.get_setting("backup_last", c)}
    if not HOSTED:   # this computer's folders and sizes; on the hosted service they'd describe everyone's
        out.update({"paths": {"data": str(paths.root), "db": str(paths.db), "vault": str(paths.vault),
                              "exports": str(paths.exports), "inbox": str(paths.inbox), "backups": str(paths.backups)},
                    "db_bytes": paths.db.stat().st_size if paths.db.exists() else 0, "vault_bytes": vault_bytes,
                    "lan": lan_info()})
    return out


@app.post("/api/audit/verify")
def verify_audit(ctx: Ctx = Depends(auth)):
    return audit.verify()


@app.get("/api/audit/export")
def audit_export(ctx: Ctx = Depends(auth)):
    return Response(audit.export_csv(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=audit.csv"})


@app.get("/api/audit/{entity}/{eid}")
def audit_history(entity: str, eid: int, ctx: Ctx = Depends(auth)):
    return audit.history(entity, eid)


@app.get("/api/backups")
def backup_list(ctx: Ctx = Depends(owner_only)):
    return {"backups": backups.listing(), "last": db.get_setting("backup_last")}


@app.post("/api/backups")
def backup_now(body: dict = Body(default={}), ctx: Ctx = Depends(owner_only)):
    report = backups.restore_drill(full=bool(body.get("full")))
    audit.log(ctx.actor, "app.backup", "settings", None, {"ok": report["ok"], "full": bool(body.get("full"))})
    return report


@app.get("/api/backup")
def backup_download(full: bool = False, ctx: Ctx = Depends(owner_only)):
    p = backups.make_backup(full=full, tag="download")
    audit.log(ctx.actor, "app.backup", "settings", None, {"download": True, "full": full})
    return FileResponse(p, media_type="application/zip" if full else "application/vnd.sqlite3",
                        filename=p.name, background=BackgroundTask(lambda: p.unlink(missing_ok=True)))


@app.get("/api/retention")
def retention_plan(ctx: Ctx = Depends(owner_only)):
    p = retention.plan()
    return {"entries": len(p["entries"]), "files": len(p["files"]), "raw_extractions": p["raw_extractions"]}


@app.post("/api/retention/apply")
def retention_apply(ctx: Ctx = Depends(owner_only)):
    p = retention.apply(ctx.actor)
    return {"entries": len(p["entries"]), "files": len(p["files"]), "jobs_purged": p.get("jobs_purged", 0)}


@app.post("/api/reset")
def reset(body: dict = Body(...), ctx: Ctx = Depends(owner_only)):
    """Start over: the database is moved to backups/ and a fresh one created. Files stay in the vault."""
    if HOSTED:
        raise HTTPException(404, "Not available on the hosted service")
    if body.get("confirm") != "DELETE EVERYTHING":
        raise ledger.LedgerError("Type DELETE EVERYTHING to confirm.")
    keep = backups.make_backup(tag="before-reset")
    jobs.stop()
    c = db.conn()
    c.close()
    db._local.__dict__.clear()
    for p in (paths.db, Path(str(paths.db) + "-wal"), Path(str(paths.db) + "-shm")):
        p.unlink(missing_ok=True)
    db.configure()
    if os.environ.get("RL_NO_WORKERS") != "1":
        jobs.start()
    return {"ok": True, "backup": str(keep)}


def lan_info():
    on = bool(db.get_setting("lan_access"))
    https = bool(db.get_setting("lan_https"))
    scheme, port = ("https", PORT + 1) if https else ("http", PORT)
    urls = [f"{scheme}://{ip}:{port}" for ip in lan_ips()]
    try:
        h = socket.gethostname().split(".")[0]
        urls.append(f"{scheme}://{h}.local:{port}")
    except OSError:
        pass
    from . import tls
    return {"enabled": on, "urls": urls, "bound": os.environ.get("RL_BOUND_HOST", "127.0.0.1"), "https": https,
            "fingerprint": tls.fingerprint() if https else ""}


@app.get("/api/lan/qr.svg")
def qr(url: str, ctx: Ctx = Depends(auth)):
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), media_type="image/svg+xml")


@app.post("/api/sample/{action}")
def sample_data(action: str, ctx: Ctx = Depends(owner_only)):
    from . import sample
    if action == "load":
        return {"project_id": sample.load(ctx.actor)}
    if action == "clear":
        return sample.clear(ctx.actor)
    raise HTTPException(404, "Unknown action")


# ------------------------------------------------------------ jobs & live events
@app.get("/api/jobs")
def list_jobs(status: str | None = None, kind: str | None = None, ctx: Ctx = Depends(auth)):
    return {"jobs": jobs.list_jobs(status, kind), "summary": jobs.summary()}


@app.post("/api/jobs/{jid}/retry")
def retry_job(jid: int, ctx: Ctx = Depends(auth)):
    return {"ok": jobs.replay(jid)}


@app.post("/api/jobs/{jid}/cancel")
def cancel_job(jid: int, ctx: Ctx = Depends(auth)):
    return {"ok": jobs.cancel(jid)}


@app.post("/api/jobs/replay-dead")
def replay_dead(ctx: Ctx = Depends(owner_only)):
    return {"replayed": jobs.replay_dead()}


@app.post("/api/queue/{action}")
def queue_control(action: str, body: dict = Body(default={}), ctx: Ctx = Depends(owner_only)):
    lanes = [l for l in (body.get("lanes") or jobs.LANES) if l in jobs.LANES]
    if action == "pause":
        jobs.pause(lanes)
    elif action == "resume":
        jobs.resume(lanes)
    elif action == "drain":   # only this organization's jobs, never another customer's
        return {"ran": jobs.run_pending(lanes, org=db.current_org.get())}
    else:
        raise HTTPException(404, "Unknown action")
    audit.log(ctx.actor, f"queue.{action}", "settings", None, {"lanes": lanes})
    return jobs.summary()


@app.get("/api/events")
async def stream(request: Request, ctx: Ctx = Depends(auth)):
    org = db.current_org.get()
    try:
        last = int(request.headers.get("last-event-id") or request.query_params.get("since") or 0)
    except ValueError:
        last = 0
    q = events.subscribe(org, last)

    async def gen():
        try:
            yield "retry: 3000\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    seq, _org, kind, data = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"id: {seq}\nevent: {kind}\ndata: {json.dumps(data, default=str)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            events.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.get("/api/events/recent")
def recent_events(since: int = 0, ctx: Ctx = Depends(auth)):
    return events.recent(db.current_org.get(), since)


# ------------------------------------------------------------ projects
@app.get("/api/projects")
def list_projects(ctx: Ctx = Depends(auth)):
    return fast_json(projects.list_projects())


@app.post("/api/projects")
def new_project(request: Request, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    h = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    def work():
        p = projects.create_project(body.get("title"), ctx.actor, client_name=body.get("client_name"),
                                    purpose=body.get("purpose"), base_currency=body.get("base_currency"),
                                    submitter_id=ctx.user["id"], reviewer_id=body.get("reviewer_id"))
        if body.get("make_active", True):
            projects.set_active(p["id"])
        return p
    return idempotent(request, h, work)


@app.get("/api/projects/{pid}")
def get_project(pid: int, ctx: Ctx = Depends(auth)):
    return tagged(projects.get_project(pid))


@app.patch("/api/projects/{pid}")
def patch_project(pid: int, request: Request, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    if "submitter_id" in body and db.get_setting("mode") == "business" and \
            ctx.user["role"] not in ("reviewer", "admin", "owner"):
        raise HTTPException(403, "Only reviewers, admins and owners hand a project to someone else.")
    return tagged(projects.update_project(pid, body, ctx.actor, expect_version=if_match(request)))


@app.post("/api/projects/{pid}/active")
def set_active(pid: int, ctx: Ctx = Depends(auth)):
    projects.set_active(pid or None)
    return {"active_project_id": pid or None}


@app.post("/api/active-project")
def set_active_body(body: dict = Body(...), ctx: Ctx = Depends(auth)):
    pid = body.get("project_id")
    projects.set_active(int(pid) if pid else None)
    return {"active_project_id": pid or None}


@app.get("/api/projects/{pid}/readiness")
def readiness(pid: int, ctx: Ctx = Depends(auth)):
    return projects.readiness(pid)


@app.post("/api/projects/{pid}/submit")
def submit(pid: int, body: dict = Body(default={}), ctx: Ctx = Depends(auth)):
    return projects.submit_project(pid, ctx.user, ctx.actor, force=bool(body.get("force")))


@app.post("/api/projects/{pid}/decide")
def decide(pid: int, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    return projects.decide_project(pid, body.get("decision"), ctx.user, ctx.actor, body.get("note"))


@app.post("/api/projects/{pid}/reopen")
def reopen(pid: int, ctx: Ctx = Depends(auth)):
    return projects.reopen_project(pid, ctx.user, ctx.actor)


@app.post("/api/projects/{pid}/payouts")
def payout(pid: int, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    return projects.record_payout(pid, body.get("amount_cents") if isinstance(body.get("amount_cents"), int)
                                  else str(body.get("amount") or ""), ctx.actor, body.get("paid_on"),
                                  body.get("reference"), body.get("note"), user=ctx.user)


@app.post("/api/projects/{pid}/complete")
def complete(pid: int, ctx: Ctx = Depends(auth)):
    return projects.complete_payment(pid, ctx.actor, user=ctx.user)


@app.post("/api/projects/{pid}/archive")
def archive(pid: int, ctx: Ctx = Depends(auth)):
    return projects.archive_project(pid, ctx.actor)


@app.post("/api/projects/{pid}/unarchive")
def unarchive(pid: int, ctx: Ctx = Depends(auth)):
    return projects.unarchive_project(pid, ctx.actor)


@app.get("/api/projects/{pid}/versions/{version}")
def version_snapshot(pid: int, version: int, ctx: Ctx = Depends(auth)):
    return projects.version_snapshot(pid, version)


@app.get("/api/projects/{pid}/versions/{version}/proof")
def version_proof(pid: int, version: int, ctx: Ctx = Depends(auth)):
    return projects.signer_proof(pid, version)


@app.get("/api/projects/{pid}/diff/{version}")
def version_diff(pid: int, version: int, ctx: Ctx = Depends(auth)):
    return projects.version_diff(pid, version)


@app.post("/api/projects/{pid}/comments")
def comment(pid: int, body: dict = Body(...), ctx: Ctx = Depends(auth)):
    return projects.add_comment(pid, body.get("body"), ctx.user, ctx.actor, body.get("entry_id"))


@app.post("/api/comments/{comment_id}/resolve")
def resolve_comment(comment_id: int, ctx: Ctx = Depends(auth)):
    return projects.resolve_comment(comment_id, ctx.actor)


@app.get("/api/projects/{pid}/preview")
def packet_preview(pid: int, ctx: Ctx = Depends(auth)):
    """What the packet will contain, with each line's pages, for the preview and its index (spec item 37)."""
    p, lines, cats, v = packet.packet_data(pid)
    page = 1
    index = []
    for l in lines:
        n = len(l.get("pages") or []) or (1 if l.get("kind") == "missing" else 0)
        index.append({"id": l["id"], "rec": l.get("rec"), "vendor": l.get("vendor"), "txn_date": l.get("txn_date"),
                      "claim_cents": l["claim_cents"], "kind": l.get("kind"), "pages": l.get("pages") or [],
                      "packet_pages": n, "first_page": page + 1 if n else None})
        page += n
    return {"project": {k: p[k] for k in ("id", "title", "status", "status_label", "total_cents", "base_currency")},
            "version": v and v["version"], "seal": v["seal"] if v else (ledger.seal(lines) if lines else None),
            "lines": index, "voids": p["voids"], "packets": p["packets"]}


EXPORTS = {"pdf": ("application/pdf", "pdf"), "zip": ("application/zip", "zip"),
           "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx")}


@app.get("/api/projects/{pid}/export/{fmt}")
def export(pid: int, fmt: str, version: int | None = None, ctx: Ctx = Depends(auth)):
    p = projects.get_project(pid)
    v = {"version": version or (p["versions"][0]["version"] if p["locked"] and p["versions"] else None)}
    v = v if v["version"] else None
    if fmt == "pdf":
        data, seal, *_ = packet.build_pdf(pid, version)
        name, mime = packet.packet_filename(p, v, "pdf"), "application/pdf"
    elif fmt == "zip":
        path, seal, *_ = packet.build_zip(pid, version)
        audit.log(ctx.actor, "project.export", "project", pid, {"format": fmt, "seal": seal})
        return FileResponse(path, media_type="application/zip", filename=packet.packet_filename(p, v, "zip"),
                            background=BackgroundTask(lambda: os.path.exists(path) and os.remove(path)))
    elif fmt == "xlsx":
        data = packet.xlsx_bytes(pid, version=version)
        name, mime = packet.packet_filename(p, v, "xlsx").replace("_packet", "_ledger"), EXPORTS["xlsx"][0]
    elif fmt in ("quickbooks3", "quickbooks4", "xero", "generic"):
        data = packet.csv_rows(pid, fmt, version=version).encode("utf-8")
        name, mime = packet.packet_filename(p, v, "csv").replace("_packet", f"_{fmt}"), "text/csv"
    else:
        raise HTTPException(404, "Unknown format")
    audit.log(ctx.actor, "project.export", "project", pid, {"format": fmt, "file": name})
    return Response(data, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{_ascii(name)}"'})


@app.get("/api/projects/{pid}/packets")
def project_packets(pid: int, ctx: Ctx = Depends(auth)):
    return db.conn().execute("SELECT * FROM packets WHERE project_id=? ORDER BY id DESC", (pid,)).fetchall()


@app.post("/api/projects/{pid}/packets")
def queue_packet(pid: int, ctx: Ctx = Depends(auth)):
    p = projects.get_project(pid)
    if not p["versions"] or not p["locked"]:
        raise ledger.LedgerError("Packets are kept for submitted versions. Send the project for review first, or "
                                 "download a draft from Export.")
    v = p["versions"][0]["version"]
    jid = jobs.enqueue("packet", {"project_id": pid, "version": v}, project_id=pid, idempotency_key=f"packet:{pid}:{v}")
    return {"job_id": jid, "version": v}


@app.post("/api/packets/{packet_id}/link")
def packet_link(packet_id: int, body: dict = Body(default={}), ctx: Ctx = Depends(auth)):
    kind = body.get("kind") if body.get("kind") in ("pdf", "zip") else "pdf"
    packet.packet_file(packet_id, kind)  # 404 unless ready
    return {"url": f"/api/dl/{packet.download_token(packet_id, kind)}", "expires_in": packet.DL_SECONDS}


@app.get("/api/dl/{token}")
def download(token: str):
    org, pid, kind = packet.check_token(token)
    with db.use_org(org):
        data, name, mime = packet.packet_file(pid, kind)
        audit.log("download-link", "packet.download", "packet", pid, {"kind": kind})
    return Response(data, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{_ascii(name)}"',
                                                    "Cache-Control": "private, no-store"})


# ------------------------------------------------------------ reconcile & verify
@app.get("/api/reconcile")
def rec(ctx: Ctx = Depends(auth)):
    return reconcile.summary()


@app.post("/api/reconcile/import")
async def rec_import(file: UploadFile = File(...), ctx: Ctx = Depends(auth)):
    data = await _read_upload(file)
    return await run_in_threadpool(reconcile.import_statement, data, file.filename, ctx.actor)


@app.post("/api/reconcile/auto")
def rec_auto(ctx: Ctx = Depends(auth)):
    return reconcile.auto_match(ctx.actor)


@app.post("/api/reconcile/lines/{lid}/{action}")
def rec_line(lid: int, action: str, body: dict = Body(default={}), ctx: Ctx = Depends(auth)):
    if action == "match":
        return reconcile.match(lid, int(body.get("entry_id") or body.get("receipt_id")), ctx.actor)
    if action == "unmatch":
        return reconcile.unmatch(lid, ctx.actor)
    if action == "ignore":
        return reconcile.ignore(lid, ctx.actor)
    if action == "missing":
        pid = body.get("project_id", "auto")
        return reconcile.declare_missing(lid, ctx.actor, body.get("reason") or body.get("justification"),
                                         project_id=None if pid in ("", "inbox") else pid, user_id=ctx.user["id"])
    raise HTTPException(404, "Unknown action")


@app.get("/api/reconcile/lines/{lid}/candidates")
def rec_candidates(lid: int, ctx: Ctx = Depends(auth)):
    return {"candidates": reconcile.suggest_candidates(lid)}


@app.delete("/api/reconcile/statements/{sid}")
def rec_delete(sid: int, ctx: Ctx = Depends(auth)):
    return reconcile.delete_statement(sid, ctx.actor)


@app.post("/api/verify")
async def verify(file: UploadFile = File(...), ctx: Ctx = Depends(auth)):
    """Check a packet ZIP. The upload is already spooled to disk; it is read from there member by member in a
    worker thread, never whole into memory, and at most two checks run at once."""
    if not _VERIFY_SLOTS.acquire(blocking=False):
        raise HTTPException(429, "Another packet is being checked. Try again in a moment.", headers={"Retry-After": "5"})
    try:
        f = file.file
        f.seek(0, 2)
        if f.tell() > packet.VERIFY_MAX_ZIP:
            raise ledger.LedgerError(f"Packets over {packet.VERIFY_MAX_ZIP // 1024 // 1024} MB can't be checked here.")
        f.seek(0)
        return await run_in_threadpool(packet.verify_zip, f)
    finally:
        _VERIFY_SLOTS.release()


_VERIFY_SLOTS = threading.BoundedSemaphore(2)


# ------------------------------------------------------------ importing
@app.post("/api/import/run")
def import_run(ctx: Ctx = Depends(auth)):
    return importers.run_all(ctx.actor)


@app.post("/api/import/imap/test")
def imap_test(ctx: Ctx = Depends(owner_only)):
    return importers.imap_test()


@app.post("/api/import/imap/sync")
def imap_sync(body: dict = Body(default={}), ctx: Ctx = Depends(auth)):
    return importers.imap_sync(ctx.actor, body.get("days"))


@app.get("/api/import/status")
def import_status(ctx: Ctx = Depends(auth)):
    return importers.status()


@app.get("/api/inbound/secret")
def inbound_secret(ctx: Ctx = Depends(owner_only)):
    return {"secret": importers.inbound_secret(), **_inbound_info(),
            "projects": db.conn().execute("SELECT id, title, email_token, status FROM projects WHERE status IN "
                                          "('draft','returned') ORDER BY id DESC").fetchall()}


@app.post("/api/settings/inbound/rotate")
def inbound_rotate(body: dict = Body(default={}), ctx: Ctx = Depends(owner_only)):
    """New forwarding addresses (spec item 116): the organization's, one project's, or the signing secret. The old
    address stops working at once."""
    import secrets as _s
    c = db.conn()
    what = body.get("what") or ("project" if body.get("project_id") else "org")
    with db.tx(c):
        if what == "project":
            pid = int(body.get("project_id") or 0)
            projects._project(c, pid)
            c.execute("UPDATE projects SET email_token=?, updated_at=? WHERE id=?", (_s.token_hex(10), db.now(), pid))
        elif what == "secret":
            db.set_setting("inbound_secret", _s.token_hex(24), c)
        else:
            c.execute("UPDATE organizations SET inbound_token=? WHERE id=?", (_s.token_hex(12), db.current_org.get()))
        audit.log(ctx.actor, "inbound.rotate", "settings", None, {"what": what, "project_id": body.get("project_id")}, c)
    return {"secret": importers.inbound_secret(), **_inbound_info(),
            "projects": c.execute("SELECT id, title, email_token, status FROM projects WHERE status IN ('draft','returned') "
                                  "ORDER BY id DESC").fetchall()}


@app.post("/api/inbound/{token}")
async def inbound(token: str, request: Request):
    """Forwarded email from a mail provider (spec items 63, 84). Authenticated by the address token and an HMAC-SHA256
    signature (X-RL-Signature: sha256=<hex>) with the organization's inbound secret — over "<ts>.<body>" when
    X-RL-Timestamp is sent (required on the hosted service), else over the body."""
    body = await request.body()
    if len(body) > 40 * 1024 * 1024:
        raise HTTPException(413, "Too large")
    return await run_in_threadpool(_inbound, token, request, body)


def _inbound(token, request, body):
    route = importers.inbound_route(token)
    if not route:
        raise HTTPException(404, "Unknown address")
    org, pid = route
    with db.use_org(org):
        if not importers.check_signature(body, request.headers.get("x-rl-signature", ""), importers.inbound_secret(),
                                         timestamp=request.headers.get("x-rl-timestamp"),
                                         require_timestamp=True):   # a signature without a time could be replayed
            raise HTTPException(401, "Bad or expired signature")
        if not flags.on("inbound_email"):   # mail providers retry on 503: nothing is lost while it's off
            raise HTTPException(503, "Email import is paused; retry later", headers={"Retry-After": "600"})
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise HTTPException(400, "Send JSON") from exc
        return importers.handle_inbound(payload, pid)


# ------------------------------------------------------------ AI control
@app.get("/api/flags")
def get_flags(ctx: Ctx = Depends(auth)):
    return flags.listing()


@app.patch("/api/flags")
def patch_flags(body: dict = Body(...), ctx: Ctx = Depends(owner_only)):
    """The organization's own switches (spec item 100); null goes back to the default."""
    for name, v in body.items():
        try:
            flags.set_for_org(name, None if v is None else bool(v))
        except flags.FlagError as e:
            raise HTTPException(403 if name in flags.FLAGS else 400, str(e)) from e
    audit.log(ctx.actor, "flags.update", "settings", None, body)
    return flags.listing()


@app.get("/api/ai/status")
def ai_status(ctx: Ctx = Depends(auth)):
    c = db.conn()
    ok, reason = provider.embeddings_available(c)
    from . import paddle_fallback
    return {"configured": ai.configured(), "control": agent.mode(), "provider": provider.name(c),
            "submission": provider.submission(), "warning": provider.submission_config_warning(c) or None,
            "embeddings_available": ok, "embeddings_reason": reason if not ok else None,
            "offline_ocr": {"available": paddle_fallback.available(),
                            "enabled": bool(db.get_setting("ocr_offline_fallback", c)),
                            "allowed": provider.offline_fallback_allowed(c)},
            **ai.status()}


@app.post("/api/ai/attachments")
async def ai_attachment(file: UploadFile = File(...), ctx: Ctx = Depends(auth)):
    """Paperclip upload for AI pilot chat. Same whitelist/size as /api/uploads, stored under vault/ai_attachments."""
    if agent.mode() not in ("assist", "pilot"):
        raise HTTPException(403, "AI control is off. Turn it on in Settings → AI.")
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise ledger.LedgerError("Files over 25 MB aren't accepted.")
    from .config import ALLOWED_EXT as _AE
    name = file.filename or "upload"
    ext = Path(name).suffix.lower()
    allowed = set(_AE) | {".zip"}
    if ext not in allowed:
        raise ledger.LedgerError(f"{name}: type {ext or '(none)'} isn't accepted. Allowed: {', '.join(sorted(allowed))}.")
    if not data:
        raise ledger.LedgerError(f"{name}: file is empty.")
    att_id = uuid.uuid4().hex[:16]
    safe = name.replace("/", "_").replace("\\", "_")
    att_dir = paths.vault / "ai_attachments"
    att_dir.mkdir(parents=True, exist_ok=True)
    dest = att_dir / f"{att_id}__{safe}"
    dest.write_bytes(data)
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    import mimetypes
    mime = file.content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return {"id": att_id, "name": name, "mime": mime, "size": len(data), "ext": ext}

@app.get("/api/ai/attachments/{att_id}")
def ai_attachment_get(att_id: str, ctx: Ctx = Depends(auth)):
    import mimetypes
    if not att_id or "/" in att_id or ".." in att_id:
        raise HTTPException(404)
    att_dir = paths.vault / "ai_attachments"
    matches = list(att_dir.glob(f"{att_id}__*")) if att_dir.exists() else []
    if not matches:
        matches = list(att_dir.glob(f"{att_id}.*")) if att_dir.exists() else []
    if not matches:
        raise HTTPException(404, "Attachment not found")
    p = matches[0]
    return FileResponse(p, filename=p.name.split("__", 1)[-1] if "__" in p.name else p.name,
                        media_type=mimetypes.guess_type(p.name)[0] or "application/octet-stream")

@app.post("/api/ai/chat")
def ai_chat(body: dict = Body(...), ctx: Ctx = Depends(auth)):
    atts = body.get("attachments") or []
    if len(atts) > 5:
        raise ledger.LedgerError("Attach at most 5 files per message.")
    return agent.chat(body.get("message") or "", ctx.user, body.get("conversation_id"), attachments=atts, via=ctx.via or "ai")


@app.post("/api/ai/resolve")
def ai_resolve(body: dict = Body(...), ctx: Ctx = Depends(auth)):
    return agent.resolve(body.get("conversation_id"), bool(body.get("approve")), ctx.user)


@app.get("/api/ai/conversations")
def ai_conversations(ctx: Ctx = Depends(auth)):
    return agent.recent_conversations(ctx.user)


@app.get("/api/ai/conversations/{cid}")
def ai_conversation(cid: str, ctx: Ctx = Depends(auth)):
    return agent.conversation(cid, ctx.user)


# ------------------------------------------------------------ the app's own routes (deep links)
@app.get("/{path:path}", response_class=HTMLResponse)
def spa(path: str):
    if path.startswith(("api/", "assets/")):
        raise HTTPException(404)
    return HTMLResponse(_index_html(), headers={"Cache-Control": "no-store"})


def serve(host=None, port=None, open_browser=False):
    import uvicorn
    global PORT
    db.configure()
    PORT = int(port or PORT)
    host = host or ("0.0.0.0" if db.get_setting("lan_access") else "127.0.0.1")  # opt-in phone access  # nosec B104
    os.environ["RL_BOUND_HOST"] = host
    os.environ["RL_PORT"] = str(PORT)
    if open_browser:
        import webbrowser
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()
    print(f"Receipt Ledger {__version__} — http://127.0.0.1:{PORT}  (data: {paths.root})")
    if host == "0.0.0.0" and db.get_setting("lan_https") and not HOSTED:  # nosec B104
        from . import tls
        cert, key = tls.files(lan_ips())
        local = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
        # only reached with LAN access switched on
        wifi = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=PORT + 1,  # nosec B104
                                             log_level="warning", lifespan="off",
                                             ssl_certfile=str(cert), ssl_keyfile=str(key)))
        print(f"Phones on your Wi-Fi: https://<this Mac's address>:{PORT + 1}  (certificate {tls.fingerprint()[:23]}…)")

        async def both():
            await asyncio.gather(local.serve(), wifi.serve())
        asyncio.run(both())
        return
    uvicorn.run(app, host=host, port=PORT, log_level="warning", proxy_headers=HOSTED, forwarded_allow_ips="*" if HOSTED
                else None)
