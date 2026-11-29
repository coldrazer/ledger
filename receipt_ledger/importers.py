"""Hands-off capture: watched folders (your Receipts inbox, a Google Drive for desktop folder,
anything) and email over IMAP. Every import is deduplicated by fingerprint and message id."""
import email
import email.policy
import email.utils
import imaplib
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import flags, netguard, ai, audit, db, ledger, vault
from .config import ALLOWED_EXT, MAX_UPLOAD_BYTES

SKIP_SUFFIX = (".crdownload", ".part", ".download", ".tmp")
_lock = threading.Lock()
_last = {"watch": None, "imap": None, "watch_result": None, "imap_result": None}


def notify(message):
    if not db.get_setting("notify") or sys.platform != "darwin":
        return
    msg = message.replace('"', "'")
    try:
        subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "Receipt Ledger"'],
                       timeout=5, check=False, capture_output=True)
    except Exception:
        pass


def watch_folders():
    folders = db.get_setting("watch_folders") or []
    return [Path(f).expanduser() for f in folders if f]


def _after_ai(eid):
    """Imported receipts are read in the bulk lane, so they never hold up a receipt someone just dropped in."""
    if ai.configured() and db.get_setting("ai_auto_read"):
        ai.queue_reads([eid], lane="bulk")


def scan_folders(actor="watch"):
    """Import new files from every watched folder. Returns counts."""
    if db.hosted():   # never on the hosted service: the only folders there are the server's own
        return {"new": 0, "skipped": 0, "errors": []}
    with _lock:
        new, skipped, errors = 0, 0, []
        for folder in watch_folders():
            if not folder.exists():
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    errors.append(f"{folder}: {e}")
                continue
            for p in sorted(folder.iterdir()):
                if not p.is_file() or p.name.startswith((".", "~$")) or p.suffix.lower() in SKIP_SUFFIX:
                    continue
                if p.suffix.lower() not in ALLOWED_EXT:
                    continue
                try:
                    st = p.stat()
                    if time.time() - st.st_mtime < 3 or st.st_size == 0 or st.st_size > MAX_UPLOAD_BYTES:
                        continue  # still being written, empty or too big
                    data = p.read_bytes()
                    res = ledger.ingest(data, p.name, actor, source="folder", source_ref=str(p), skip_if_known=True)
                    if res["skipped"]:
                        skipped += 1
                    else:
                        new += 1
                        _after_ai(res["entry_id"])
                    if db.get_setting("watch_after") == "move":
                        _file_away(p, folder)
                except Exception as e:
                    errors.append(f"{p.name}: {e}")
        if new:
            rv = ledger.overview()["review"]
            notify(f"{new} new receipt{'s' if new != 1 else ''} filed" + (f", {rv} need a look" if rv else ""))
        _last["watch"] = db.now()
        _last["watch_result"] = {"new": new, "skipped": skipped, "errors": errors[:20]}
        return _last["watch_result"]


def _file_away(p: Path, folder: Path):
    dest_dir = folder / "Filed" / db.local_now().strftime("%Y-%m")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / p.name
    n = 2
    while dest.exists():
        dest = dest_dir / f"{p.stem} ({n}){p.suffix}"
        n += 1
    shutil.move(str(p), str(dest))


# ------------------------------------------------------------ email
def _quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def message_parts(raw: bytes):
    """Split an email into (attachments, meta). Attachments are (filename, bytes, mime)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = email.utils.parseaddr(msg.get("From", ""))
    vendor = (name or addr.split("@")[-1].split(".")[0]).strip().strip('"')
    try:
        d = email.utils.parsedate_to_datetime(msg.get("Date")).date().isoformat()
    except Exception:
        d = None
    atts = []
    for part in msg.iter_attachments():
        fn = part.get_filename() or ""
        ext = Path(fn).suffix.lower()
        ctype = part.get_content_type()
        if ext in ALLOWED_EXT - {".eml", ".txt", ".csv", ".html", ".htm"} or ctype in (
                "application/pdf", "image/jpeg", "image/png", "image/heic"):
            data = part.get_payload(decode=True) or b""
            if 0 < len(data) <= MAX_UPLOAD_BYTES:
                atts.append((fn or f"attachment{vault.EXT_BY_MIME.get(ctype, '.bin')}", data, ctype))
    refs = [msg.get("In-Reply-To", "")] + (msg.get("References", "") or "").split()
    thread = [r.strip() for r in refs if r and r.strip() != (msg.get("Message-ID") or "").strip()]
    return atts, {"vendor": vendor[:60] or None, "date": d, "subject": msg.get("Subject", ""),
                  "message_id": (msg.get("Message-ID") or "").strip(), "thread": thread}


def imap_sync(actor="imap", days=None):
    c = db.conn()
    if not flags.on("inbound_email", c):
        raise ledger.LedgerError("Email import is paused right now; it will pick up where it left off.")
    host, user = db.get_setting("imap_host", c), db.get_setting("imap_user", c)
    pw = db.secret("imap_password", c)
    if not (host and user and pw):
        raise ledger.LedgerError("Set up email import in Settings → Capture first.")
    days = int(days or db.get_setting("imap_days", c) or 30)
    terms = db.get_setting("imap_terms", c) or "receipt OR invoice"
    folder = db.get_setting("imap_folder", c) or "INBOX"
    new, seen, errors = 0, 0, []
    try:
        M = netguard.imap(host, int(db.get_setting("imap_port", c) or 993), 60, db.hosted())
    except Exception as e:
        raise ledger.LedgerError(f"Couldn't connect to {host}: {e}") from e
    try:
        try:
            M.login(user, pw)
        except imaplib.IMAP4.error as e:
            raise ledger.LedgerError(f"Email sign-in failed: {e}. Gmail needs an app password (Google Workspace "
                                     "accounts can't use app passwords).") from e
        typ, _ = M.select(_quote(folder), readonly=True)
        if typ != "OK":
            M.select("INBOX", readonly=True)
        if "gmail" in host:
            typ, data = M.uid("SEARCH", None, "X-GM-RAW", _quote(f"({terms}) newer_than:{days}d"))
        else:
            since = db.days_ago(days).strftime("%d-%b-%Y")
            typ, data = M.uid("SEARCH", None, "SINCE", since, "OR", "SUBJECT", "receipt", "SUBJECT", "invoice")
        uids = (data[0] or b"").split()[-300:] if typ == "OK" else []
        for uid in uids:
            typ, msgdata = M.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ != "OK" or not msgdata or not isinstance(msgdata[0], tuple):
                continue
            raw = msgdata[0][1]
            atts, meta = message_parts(raw)
            ref = meta["message_id"] or f"{host}:{folder}:{uid.decode()}"
            if c.execute("SELECT 1 FROM imports WHERE source='imap' AND ref=?", (ref,)).fetchone():
                seen += 1
                continue
            try:
                hints = {"vendor": meta["vendor"], "date": meta["date"]}
                rids = []
                if atts:
                    for fn, data, ctype in atts:
                        res = ledger.ingest(data, fn, actor, mime=ctype, source="email", source_ref=ref,
                                            hints={k: v for k, v in hints.items() if v}, skip_if_known=True)
                        if not res["skipped"]:
                            rids.append(res["entry_id"])
                else:
                    fn = (meta["subject"] or "email")[:60] + ".eml"
                    res = ledger.ingest(raw, fn, actor, mime="message/rfc822", source="email", source_ref=ref,
                                        hints={k: v for k, v in hints.items() if v}, skip_if_known=True)
                    if not res["skipped"]:
                        rids.append(res["entry_id"])
                with db.tx(c):
                    c.execute("INSERT INTO imports(source,ref,entry_id,created_at) VALUES('imap',?,?,?) "
                              "ON CONFLICT DO NOTHING", (ref, rids[0] if rids else None, db.now()))
                for rid in rids:
                    _after_ai(rid)
                new += len(rids)
            except Exception as e:
                errors.append(f"{meta['subject'][:40]}: {e}")
    finally:
        try:
            M.logout()
        except Exception:
            pass
    db.set_setting("imap_last_sync", db.now(), c)
    if new:
        notify(f"{new} receipt{'s' if new != 1 else ''} imported from email")
    _last["imap"] = db.now()
    _last["imap_result"] = {"new": new, "already_imported": seen, "errors": errors[:20]}
    return _last["imap_result"]


def run_all(actor="import"):
    out = {"folders": scan_folders(actor)}
    if db.get_setting("imap_enabled") and db.secret("imap_password") and flags.on("inbound_email"):
        try:
            out["email"] = imap_sync(actor)
        except ledger.LedgerError as e:
            out["email"] = {"error": str(e)}
    return out


def status():
    return dict(_last) | {"folders": [str(p) for p in watch_folders()]}


class Watcher(threading.Thread):
    """Background loop: folders every N seconds, email every 15 minutes."""

    def __init__(self):
        super().__init__(name="rl-watch", daemon=True)
        self.stop = threading.Event()
        self._imap_at = 0.0

    def run(self):
        while not self.stop.is_set():
            try:
                if db.get_setting("onboarded") and db.get_setting("watch_enabled"):
                    scan_folders("watch")
                if db.get_setting("onboarded") and db.get_setting("imap_enabled") and time.time() - self._imap_at > 900:
                    self._imap_at = time.time()
                    try:
                        imap_sync("imap")
                    except Exception as e:
                        _last["imap_result"] = {"error": str(e)}
            except Exception as e:  # keep the loop alive
                _last["watch_result"] = {"error": str(e)}
            self.stop.wait(max(5, int(db.get_setting("watch_interval") or 30)))


def imap_test():
    c = db.conn()
    host, user, pw = db.get_setting("imap_host", c), db.get_setting("imap_user", c), db.secret("imap_password", c)
    if not (host and user and pw):
        raise ledger.LedgerError("Fill in the server, email address and app password first.")
    try:
        M = netguard.imap(host, int(db.get_setting("imap_port", c) or 993), 30, db.hosted())
        M.login(user, pw)
        typ, _ = M.select(_quote(db.get_setting("imap_folder", c) or "INBOX"), readonly=True)
        folders = []
        typ2, data = M.list()
        if typ2 == "OK":
            for line in data[:60]:
                s = line.decode(errors="ignore")
                folders.append(s.rsplit(' "/" ', 1)[-1].strip('"') if ' "/" ' in s else s)
        M.logout()
        return {"ok": True, "folder_ok": typ == "OK", "folders": folders}
    except imaplib.IMAP4.error as e:
        raise ledger.LedgerError(f"Sign-in failed: {e}. Gmail needs an app password; Google Workspace accounts "
                                 "can't use one.") from e
    except (OSError, netguard.Blocked) as e:
        raise ledger.LedgerError(f"Couldn't connect to {host}: {e}") from e


# ---------------------------------------------------------------- inbound email webhook (hosted, spec item 63)
def inbound_route(token: str, c=None):
    """A forwarding address token -> (org_id, project_id or None). Project tokens file into that project; the
    organization's token files into the inbox."""
    c = c or db.conn()
    if not token or len(token) < 12:
        return None
    o = c.execute("SELECT id FROM organizations WHERE inbound_token=?", (token,)).fetchone()
    if o:
        return o["id"], None
    if c.pg:  # projects are tenant rows; look the token up as each organization
        for org in c.execute("SELECT id FROM organizations").fetchall():
            with db.use_org(org["id"]):
                p = c.execute("SELECT id FROM projects WHERE email_token=? AND status IN ('draft','returned')",
                              (token,)).fetchone()
            if p:
                return org["id"], p["id"]
        return None
    p = c.execute("SELECT id, org_id FROM projects WHERE email_token=? AND status IN ('draft','returned')",
                  (token,)).fetchone()
    return (p["org_id"], p["id"]) if p else None


def inbound_secret(c=None) -> str:
    """Per-organization secret the mail provider signs each webhook call with (HMAC-SHA256 of the raw body)."""
    import secrets as _s
    c = c or db.conn()
    v = db.get_setting("inbound_secret", c)
    if not v:
        v = _s.token_hex(24)
        with db.tx(c):
            db.set_setting("inbound_secret", v, c)
    return v


REPLAY_WINDOW = 300  # seconds a signed webhook stays valid (spec item 84)


def check_signature(body: bytes, header: str, secret: str, timestamp: str | None = None,
                    require_timestamp: bool = False, now: float | None = None) -> bool:
    """HMAC-SHA256 of the raw body with the inbound secret. With X-RL-Timestamp the signature covers
    "<timestamp>.<body>" and the timestamp must be within five minutes, so a captured request can't be replayed later
    (replays of the same message are also refused by its Message-ID)."""
    import hashlib
    import hmac
    import time
    got = (header or "").split("=", 1)[-1].strip()
    if not got:
        return False
    if timestamp:
        try:
            ts = int(timestamp)
        except ValueError:
            return False
        if abs((now or time.time()) - ts) > REPLAY_WINDOW:
            return False
        signed = f"{ts}.".encode() + body
    elif require_timestamp:
        return False
    else:
        signed = body
    want = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(got, want)


def handle_inbound(payload: dict, project_id=None, actor="webhook"):
    """One forwarded email. payload: {"raw": base64 MIME} or {"message_id", "subject", "from", "date",
    "attachments": [{"filename", "content_type", "content_base64"}]}. Returns the new line ids."""
    import base64
    c = db.conn()
    if payload.get("raw"):
        raw = base64.b64decode(payload["raw"])
        atts, meta = message_parts(raw)
    else:
        raw = None
        atts = [(a.get("filename") or "attachment", base64.b64decode(a.get("content_base64") or ""),
                 a.get("content_type") or "application/octet-stream") for a in payload.get("attachments") or []]
        meta = {"message_id": payload.get("message_id"), "subject": payload.get("subject") or "",
                "vendor": (payload.get("from") or "").split("<")[0].strip().strip('"') or None,
                "date": ledger.valid_date((payload.get("date") or "")[:10]) if payload.get("date") else None}
    ref = meta.get("message_id") or __import__("hashlib").sha256(raw or repr(payload).encode()).hexdigest()
    if c.execute("SELECT 1 FROM imports WHERE source='webhook' AND ref=?", (ref,)).fetchone():
        return {"duplicate": True, "entries": []}
    hints = {k: v for k, v in {"vendor": meta.get("vendor"), "date": meta.get("date")}.items() if v}
    ids = []
    target = project_id if project_id else None
    if not target and meta.get("thread"):
        # #9 reply-to-thread filing: a reply lands in the parent's project.
        for tid in meta["thread"]:
            parent = c.execute("SELECT entry_id FROM imports WHERE source='webhook' AND ref=?", (tid,)).fetchone()
            if parent and parent["entry_id"]:
                e = c.execute("SELECT project_id FROM ledger_entries WHERE id=?", (parent["entry_id"],)).fetchone()
                if e:
                    target = e["project_id"]
                    break
    for fn, data, ctype in atts:
        if not data:
            continue
        res = ledger.ingest(data, fn, actor, mime=ctype, source="webhook", source_ref=ref, hints=hints,
                            project_id=target, skip_if_known=True)
        if not res["skipped"]:
            ids.append(res["entry_id"])
    if not atts and raw:
        res = ledger.ingest(raw, (meta.get("subject") or "email")[:60] + ".eml", actor, mime="message/rfc822",
                            source="webhook", source_ref=ref, hints=hints, project_id=target, skip_if_known=True)
        if not res["skipped"]:
            ids.append(res["entry_id"])
    with db.tx(c):
        c.execute("INSERT INTO imports(source,ref,entry_id,created_at) VALUES('webhook',?,?,?) ON CONFLICT DO NOTHING",
                  (ref, ids[0] if ids else None, db.now()))
        audit.log(actor, "email.inbound", "settings", None, {"message_id": ref, "entries": ids,
                                                             "project_id": project_id}, c)
    for eid in ids:
        _after_ai(eid)
    return {"duplicate": False, "entries": ids}
