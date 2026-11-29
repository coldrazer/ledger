"""Ledger entries: receipts, mileage, per diem and declared-missing lines, each with a REC-### number in its
project. Money is integer cents. Duplicates are found when lines change and kept as flags a person resolves;
lines with problems form the exception queue; a person verifies each line before a project goes to review."""
import hashlib
import json
import re
from collections import defaultdict
from datetime import date as Date
from datetime import timedelta

from . import audit, db, money, parsing, policy, vault, visibility
from .config import MAX_UPLOAD_BYTES


class LedgerError(Exception):
    status = 400

    def __init__(self, message, detail=None):
        super().__init__(message)
        self.detail = detail


class NotFound(LedgerError):
    status = 404


class Locked(LedgerError):
    status = 409


class Forbidden(LedgerError):
    status = 403


class VersionConflict(LedgerError):
    """Someone changed the row since it was read (If-Match didn't match). detail = the row as it is now."""
    status = 412


LOCKED = {"ready_for_review", "approved_locked", "paid", "archived"}
KINDS = ("receipt", "mileage", "per_diem", "missing")
TEXT_FIELDS = {"vendor", "work_tag", "purpose", "attendees", "note", "card_last4", "invoice_no", "reference_code",
               "payment_method", "origin", "destination", "location", "justification", "missing_reason", "fx_source"}
CENT_FIELDS = {"subtotal_cents", "tax_cents", "tip_cents", "fee_cents", "total_cents"}
EDITABLE = TEXT_FIELDS | CENT_FIELDS | {"txn_date", "currency", "category_key", "project_id", "redactions", "not_dup",
                                        "reimbursable", "fx_rate_micros", "fx_date", "miles_milli", "rate_micros",
                                        "days_milli"}
ALIASES = {"date": "txn_date", "category": "category_key", "subtotal": "subtotal_cents", "tax": "tax_cents",
           "tip": "tip_cents", "fee": "fee_cents", "fees": "fee_cents", "total": "total_cents", "amount": "total_cents",
           "fx_rate": "fx_rate_micros", "miles": "miles_milli", "rate": "rate_micros", "days": "days_milli",
           "claim_id": "project_id"}
AI_FIELDS = ("vendor", "txn_date", "currency", "subtotal_cents", "tax_cents", "tip_cents", "fee_cents", "total_cents",
             "card_last4", "invoice_no", "payment_method", "category_key")
HARD_REASONS = ("No vendor", "No date", "No amount", "Needs an exchange rate", "Totals don't add up",
                "Split doesn't add up")


def actor(user=None, via=None):
    who = f"user:{user['id']}:{user['name']}" if user else "system"
    return f"{via}|{who}" if via else who


def is_ai_actor(name) -> bool:
    return str(name).startswith("ai:") or "|ai:" in str(name)


# ---------------------------------------------------------------- folders
def categories(c=None, include_archived=False):
    c = c or db.conn()
    q = "SELECT * FROM categories" + ("" if include_archived else " WHERE archived_at IS NULL") + " ORDER BY sort, name"
    return c.execute(q).fetchall()


def category_keys(c=None):
    return {x["key"] for x in categories(c, include_archived=True)}


def slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s[:32] or "folder"


def save_categories(items, actor_name, c=None):
    """Upsert the folder list in the given order (drag-to-reorder saves here). Missing folders are archived,
    never deleted, so old lines keep their folder."""
    c = c or db.conn()
    seen = []
    with db.tx(c):
        for i, it in enumerate(items):
            key = it.get("key") or slug(it.get("name"))
            base, n = key, 2
            while key in seen:
                key, n = f"{base}-{n}", n + 1
            seen.append(key)
            c.execute("INSERT INTO categories(key,name,color,sort,gl_code,keywords,default_reimbursable,archived_at) "
                      "VALUES(?,?,?,?,?,?,?,NULL) ON CONFLICT(org_id, key) DO UPDATE SET name=excluded.name,"
                      "color=excluded.color,sort=excluded.sort,gl_code=excluded.gl_code,keywords=excluded.keywords,"
                      "default_reimbursable=excluded.default_reimbursable,archived_at=NULL",
                      (key, (it.get("name") or key).strip()[:60], it.get("color") or "#e6f5c8", i,
                       it.get("gl_code") or None, it.get("keywords") or None,
                       int(bool(it.get("default_reimbursable", True)))))
        for r in c.execute("SELECT key FROM categories WHERE archived_at IS NULL").fetchall():
            if r["key"] not in seen:
                c.execute("UPDATE categories SET archived_at=? WHERE key=?", (db.now(), r["key"]))
        if "unsorted" not in seen:
            c.execute("INSERT INTO categories(key,name,color,sort) VALUES('unsorted','Unsorted','#e6f5c8',999) "
                      "ON CONFLICT(org_id, key) DO UPDATE SET archived_at=NULL")
        audit.log(actor_name, "folders.save", "settings", None, {"folders": seen}, c)
    return categories(c)


def seed_categories(mode, c=None):
    c = c or db.conn()
    items = [{"key": k, "name": n, "color": col, "keywords": parsing.DEFAULT_KEYWORDS.get(k) or None}
             for k, n, col in parsing.CATEGORY_PRESETS.get(mode, parsing.CATEGORY_PRESETS["personal"])]
    return save_categories(items, "system", c)


# ---------------------------------------------------------------- helpers
def _entry(c, eid):
    r = c.execute("SELECT * FROM ledger_entries WHERE id=?", (eid,)).fetchone()
    if not r or not visibility.entry_ok(r, c):
        raise NotFound(f"Line {eid} not found")
    return r


def _project(c, pid):
    r = c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not r or not visibility.project_ok(r):
        raise NotFound(f"Project {pid} not found")
    return r


def project_locked(c, pid) -> bool:
    if not pid:
        return False
    r = c.execute("SELECT status FROM projects WHERE id=?", (pid,)).fetchone()
    return bool(r and r["status"] in LOCKED)


def check_unlocked(c, pid):
    if project_locked(c, pid):
        raise Locked("That project is in review or locked. Return or reopen it before changing its lines.")


def valid_date(s):
    s = (s or "").strip() if isinstance(s, str) else s
    if not s:
        return None
    try:
        Date.fromisoformat(str(s))
        return str(s)
    except ValueError as exc:
        raise LedgerError(f"Dates use YYYY-MM-DD; got '{s}'") from exc


def home_currency(c=None) -> str:
    return db.get_setting("home_currency", c) or "USD"


def base_currency(c, pid) -> str:
    if pid:
        r = c.execute("SELECT base_currency FROM projects WHERE id=?", (pid,)).fetchone()
        if r and r["base_currency"]:
            return r["base_currency"]
    return home_currency(c)


def default_project(c):
    pid = db.get_setting("active_project_id", c)
    if pid and not project_locked(c, pid) and c.execute("SELECT 1 FROM projects WHERE id=? AND status<>'archived'",
                                                         (pid,)).fetchone():
        return int(pid)
    return None


def rate_for(day, c=None) -> int:
    """Mileage rate in micros per mile for a date, from the rate table in Settings."""
    rates = sorted(db.get_setting("mileage_rates", c) or [], key=lambda x: x["from"])
    rate = None
    for r in rates:
        if not day or r["from"] <= day:
            rate = r["rate"]
    if rate is None and rates:
        rate = rates[-1]["rate"]
    return money.to_micros(rate) or 0


def rec_code(rec_no, c=None, prefix=None) -> str | None:
    if not rec_no:
        return None
    return f"{prefix or db.get_setting('rec_prefix', c) or 'REC-'}{int(rec_no):03d}"


def line_hash(e) -> str:
    """What a packet line is fingerprinted by: the original file, or the line's own facts if it has no file."""
    if e.get("kind") == "receipt" and e.get("file_sha"):
        return e["file_sha"]
    keys = ("kind", "txn_date", "vendor", "amount_cents", "miles_milli", "rate_micros", "origin", "destination",
            "days_milli", "location", "missing_reason")
    return hashlib.sha256(json.dumps({k: e.get(k) for k in keys}, sort_keys=True, default=str).encode()).hexdigest()


def seal(lines) -> str:
    """The ledger seal printed on a packet: one hash over every line's fingerprint, date, vendor and amount."""
    body = "\n".join(f"{l['line_hash']}|{l.get('txn_date') or l.get('date') or ''}|{l.get('vendor') or ''}|"
                     f"{money.from_cents(l['claim_cents']) if 'claim_cents' in l else money.from_cents(l['amount_cents'])}"
                     for l in lines)
    return hashlib.sha256(body.encode()).hexdigest()


# ---------------------------------------------------------------- REC numbers (spec items 11, 55)
def _next_rec(c, pid) -> int:
    """Bump the project's counter inside the caller's transaction, so a rolled-back insert never burns a
    number: the sequence has no gaps."""
    return c.execute("UPDATE projects SET rec_seq = rec_seq + 1 WHERE id=? RETURNING rec_seq", (pid,)).fetchone()["rec_seq"]


def _release_rec(c, pid):
    """A line left a project. If the project has never been submitted nobody has seen its numbers yet, so the
    rest close up (REC-001..N stays gap-free). After a submission numbers are frozen: a deleted line keeps its
    number and the packet lists a moved-out number as void."""
    if not pid:
        return
    p = c.execute("SELECT submitted_once FROM projects WHERE id=?", (pid,)).fetchone()
    if not p or p["submitted_once"]:
        return
    live = c.execute("SELECT id FROM ledger_entries WHERE project_id=? AND deleted_at IS NULL "
                     "ORDER BY coalesce(rec_no, 1000000000), id", (pid,)).fetchall()
    c.execute("UPDATE ledger_entries SET rec_no=NULL WHERE project_id=?", (pid,))
    for n, r in enumerate(live, 1):
        c.execute("UPDATE ledger_entries SET rec_no=? WHERE id=?", (n, r["id"]))
    c.execute("UPDATE projects SET rec_seq=? WHERE id=?", (len(live), pid))
    for r in live:  # REC codes are searchable, so the index follows the new numbers
        index_entry(c, r["id"])


# ---------------------------------------------------------------- create
def _channel(source):
    return {"upload": "upload", "phone": "phone", "folder": "folder", "watch": "folder", "email": "email", "imap": "email",
            "webhook": "webhook", "api": "api", "sample": "sample", "mcp": "api"}.get(source, "upload")


def ingest(data: bytes, name: str, actor_name: str, *, mime=None, project_id="auto", category=None,
           source="upload", source_ref=None, user_id=None, display: bytes | None = None, hints: dict | None = None,
           skip_if_known=False, c=None):
    c = c or db.conn()
    if not data:
        raise LedgerError("That file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise LedgerError("Files over 25 MB aren't accepted.")
    from . import telemetry
    try:
        sha, created = vault.store(data, name, mime, channel=_channel(source), uploaded_by=user_id, c=c)
    except vault.RejectedFile as e:
        telemetry.UPLOADS.labels(_channel(source), "rejected").inc()
        raise LedgerError(str(e)) from e
    telemetry.UPLOADS.labels(_channel(source), "new" if created else "known").inc()
    if skip_if_known and not created:
        ex = c.execute("SELECT id FROM ledger_entries WHERE file_sha=? AND deleted_at IS NULL", (sha,)).fetchone()
        if ex:
            return {"entry_id": ex["id"], "sha": sha, "skipped": True, "new_file": False}
    display_sha = None
    if display:
        try:
            display_sha = vault.store(display, (name or "photo") + ".cleaned.jpg", "image/jpeg", channel="derived",
                                      uploaded_by=user_id, c=c)[0]
        except vault.RejectedFile:
            display_sha = None
    f = vault.file_row(sha, c)
    text = f.get("text") or ""
    from .config import MAX_INPUT_CHARS
    truncated_chars = len(text) if len(text) > MAX_INPUT_CHARS else 0
    d, amount, vendor = parsing.parse_name(name or "")
    if text:
        amount = amount or parsing.text_total(text)
        d = d or parsing.find_date(text)
        vendor = vendor or parsing.text_vendor(text)
    hints = hints or {}
    vendor = (hints.get("vendor") or vendor or None)
    d = hints.get("date") or d
    cents = hints.get("total_cents")
    if cents is None:
        raw = hints.get("amount") or amount
        cents = money.to_cents(str(raw)) if raw not in (None, "", 0, 0.0) else None
    pid = default_project(c) if project_id == "auto" else (int(project_id) if project_id else None)
    if pid and project_locked(c, pid):
        pid = None
    base = base_currency(c, pid)
    cur = parsing.text_currency(text) if text else None
    foreign = bool(cur and cur != base)
    cats = categories(c)
    keys = {x["key"] for x in cats}
    cat = category if category in keys else parsing.guess_category(f"{vendor or ''} {name} {text[:800]}", cats)
    reimb = next((x["default_reimbursable"] for x in cats if x["key"] == cat), 1)
    from . import provider
    ai_on = bool(provider.configured(c)) and db.get_setting("ai_auto_read", c) and \
        (f["mime"] or "").startswith(("image/", "application/pdf"))
    try:
        d = valid_date(d)
    except LedgerError:
        d = None
    ts = db.now()
    with db.tx(c):
        rec_no = _next_rec(c, pid) if pid else None
        eid = c.insert("ledger_entries", {
            "project_id": pid, "rec_no": rec_no, "kind": "receipt", "file_sha": sha, "display_sha": display_sha,
            "vendor": vendor, "vendor_norm": parsing.normalize_vendor(vendor), "txn_date": d,
            "currency": cur if foreign else base, "total_cents": cents or 0,
            "amount_cents": 0 if foreign else (cents or 0), "category_key": cat, "reimbursable": int(reimb),
            "source": source, "source_ref": source_ref, "ai_state": "queued" if ai_on else "none",
            "created_by": user_id, "created_at": ts, "updated_at": ts})
        for i in range(max(1, min(50, int(f.get("pages") or 1)))):
            c.execute("INSERT INTO entry_page_links(entry_id,ord,file_sha,page_no) VALUES(?,?,?,?)", (eid, i, sha, i))
        audit.log(actor_name, "entry.create", "entry", eid,
                  {"file": sha, "name": name, "source": source, "vendor": vendor, "txn_date": d, "total_cents": cents,
                   "category_key": cat, "project_id": pid, "rec_no": rec_no,
                   "input_truncated": truncated_chars or None, "input_cap": MAX_INPUT_CHARS if truncated_chars else None}, c)
        if truncated_chars:
            c.execute("UPDATE ledger_entries SET note=coalesce(note,'') || ? WHERE id=?",
                      (f"[text truncated to {MAX_INPUT_CHARS} chars for AI; original {truncated_chars} chars]", eid))
        if foreign:
            _auto_fx(c, eid)
        after_change(c, eid)
    dup = c.execute("SELECT other_id FROM duplicate_flags WHERE entry_id=? AND match_type IN ('same_file',"
                    "'same_details') AND status<>'dismissed'", (eid,)).fetchone()
    return {"entry_id": eid, "sha": sha, "skipped": False, "new_file": created, "rec": rec_code(rec_no, c),
            "duplicate_of": dup["other_id"] if dup else None}


def add_line(kind, fields, actor_name, user_id=None, c=None):
    """Lines without a receipt file: mileage, per diem, or a declared missing receipt (spec items 13, 35)."""
    c = c or db.conn()
    kind = "per_diem" if kind == "perdiem" else kind
    if kind not in ("mileage", "per_diem", "missing"):
        raise LedgerError("Unknown line type")
    f = {ALIASES.get(k, k): v for k, v in dict(fields).items()}
    d = valid_date(f.get("txn_date")) or db.today()
    pid = f.get("project_id") if "project_id" in f else default_project(c)
    pid = int(pid) if pid not in (None, "", "inbox", 0) else None
    if pid:
        _project(c, pid)
    check_unlocked(c, pid)
    keys = category_keys(c)
    base = base_currency(c, pid)
    row = {"kind": kind, "txn_date": d, "project_id": pid, "purpose": f.get("purpose"), "note": f.get("note"),
           "work_tag": f.get("work_tag"), "justification": f.get("justification"), "currency": base}
    try:
        if kind == "mileage":
            miles = money.to_milli(f.get("miles_milli") if isinstance(f.get("miles_milli"), str) else
                                   (money.milli_str(f["miles_milli"]) if isinstance(f.get("miles_milli"), int) else None))
            if not miles:
                raise LedgerError("Enter the miles driven.")
            rate = f.get("rate_micros")
            rate = money.to_micros(rate) if isinstance(rate, str) and rate else (int(rate) if isinstance(rate, int)
                                                                                    else rate_for(d, c))
            amt = money.qty_times_rate(miles, rate)
            row.update(miles_milli=miles, rate_micros=rate, origin=f.get("origin"), destination=f.get("destination"),
                       total_cents=amt, amount_cents=amt, vendor=f.get("vendor") or "Mileage",
                       category_key=f.get("category_key") if f.get("category_key") in keys else
                       ("travel" if "travel" in keys else "unsorted"))
        elif kind == "per_diem":
            days = f.get("days_milli")
            days = money.to_milli(days) if isinstance(days, str) else (int(days) if isinstance(days, int) else None)
            rate = f.get("rate_micros")
            rate = money.to_micros(rate) if isinstance(rate, str) else (int(rate) if isinstance(rate, int) else None)
            if not days or not rate:
                raise LedgerError("Per diem needs days and a daily rate.")
            amt = money.qty_times_rate(days, rate)
            row.update(days_milli=days, rate_micros=rate, location=f.get("location"), total_cents=amt, amount_cents=amt,
                       vendor=f.get("vendor") or f"Per diem · {f.get('location') or 'travel'}",
                       category_key=f.get("category_key") if f.get("category_key") in keys else
                       ("meals" if "meals" in keys else "unsorted"))
        else:
            amt = f.get("total_cents")
            amt = money.to_cents(amt) if isinstance(amt, str) else (int(amt) if isinstance(amt, int) else None)
            if not amt or amt <= 0:
                raise LedgerError("A missing-receipt line needs the amount that was charged.")
            reason = (f.get("missing_reason") or f.get("justification") or "").strip()
            if not reason:
                raise LedgerError("Say why there's no receipt (lost, never issued, …). It's printed in the packet.")
            row.update(total_cents=amt, amount_cents=amt, vendor=f.get("vendor") or "Unknown merchant",
                       missing_reason=reason[:1000], category_key=f.get("category_key") if f.get("category_key") in keys
                       else "unsorted", source=f.get("source") or "declared", source_ref=f.get("source_ref"))
    except money.MoneyError as e:
        raise LedgerError(str(e)) from e
    row["vendor_norm"] = parsing.normalize_vendor(row.get("vendor"))
    row.update(created_by=user_id, created_at=db.now(), updated_at=db.now())
    with db.tx(c):
        row["rec_no"] = _next_rec(c, pid) if pid else None
        eid = c.insert("ledger_entries", row)
        audit.log(actor_name, "entry.create", "entry", eid,
                  {k: v for k, v in row.items() if k not in ("created_at", "updated_at", "vendor_norm")}, c)
        after_change(c, eid)
    return get_entry(eid, c)


# ---------------------------------------------------------------- update
def _norm_fields(fields: dict) -> dict:
    out = {}
    for k, v in fields.items():
        k2 = ALIASES.get(k, k)
        if k in ("subtotal", "tax", "tip", "fee", "fees", "total", "amount") and not isinstance(v, int):
            v = money.to_cents(v) if v not in (None, "") else None
        elif k == "fx_rate":
            v = money.to_micros(v) if v not in (None, "") else None
        elif k in ("miles", "days"):
            v = money.to_milli(v) if v not in (None, "") else None
        elif k == "rate":
            v = money.to_micros(v) if v not in (None, "") else None
        out[k2] = v
    return out


def update_entry(eid, fields, actor_name, expect_version=None, c=None):
    c = c or db.conn()
    e = _entry(c, eid)
    if expect_version is not None and int(expect_version) != int(e["row_version"]):
        raise VersionConflict("This line changed since you opened it. Your view has been refreshed.",
                              detail=get_entry(eid, c))
    if e["deleted_at"]:
        raise LedgerError("That line was deleted. Restore it first.")
    check_unlocked(c, e["project_id"])
    try:
        fields = _norm_fields(fields)
    except money.MoneyError as ex:
        raise LedgerError(str(ex)) from ex
    new = {}
    for k, v in fields.items():
        if k not in EDITABLE:
            continue
        if k in CENT_FIELDS:
            if v is not None:
                v = int(v)
                if v < 0:
                    raise LedgerError("Amounts can't be negative")
            if k == "total_cents" and v is None:
                v = 0
        elif k in ("fx_rate_micros", "rate_micros", "miles_milli", "days_milli"):
            v = None if v in (None, "") else int(v)
            if v is not None and v < 0:
                raise LedgerError("Can't be negative")
        elif k in ("txn_date", "fx_date"):
            v = valid_date(v)
        elif k == "currency":
            v = (v or base_currency(c, e["project_id"])).upper()[:3]
            if not re.fullmatch(r"[A-Z]{3}", v):
                raise LedgerError("Currency must be a 3-letter code like EUR")
        elif k == "category_key":
            if v not in category_keys(c):
                raise LedgerError(f"No category called '{v}'")
        elif k == "project_id":
            v = int(v) if v not in (None, "", "inbox", 0) else None
            if v:
                _project(c, v)
                check_unlocked(c, v)
        elif k == "redactions":
            boxes = []
            for b in v or []:
                b = list(b)
                x, y, w, h = (min(1.0, max(0.0, float(t))) for t in b[:4])
                page = int(b[4]) if len(b) > 4 else 0
                if w > 0 and h > 0:
                    boxes.append([round(x, 4), round(y, 4), round(w, 4), round(h, 4), page])
            v = json.dumps(boxes)
        elif k in ("not_dup", "reimbursable"):
            v = int(bool(v))
        elif k in TEXT_FIELDS:
            v = (str(v).strip() if v is not None else None) or None
            if k == "card_last4" and v:
                v = re.sub(r"\D", "", v)[-4:] or None
            if v and len(v) > 2000:
                v = v[:2000]
        new[k] = v
    if e["kind"] == "missing" and "missing_reason" in new and not new["missing_reason"]:
        raise LedgerError("A missing-receipt line has to say why there's no receipt.")
    merged = {**e, **new}
    base = base_currency(c, merged["project_id"])
    if merged["kind"] == "mileage" and ({"miles_milli", "rate_micros"} & new.keys()):
        new["total_cents"] = money.qty_times_rate(merged["miles_milli"] or 0, merged["rate_micros"] or 0)
    if merged["kind"] == "per_diem" and ({"days_milli", "rate_micros"} & new.keys()):
        new["total_cents"] = money.qty_times_rate(merged["days_milli"] or 0, merged["rate_micros"] or 0)
    merged.update(new)
    if (merged["currency"] or base) == base:
        amount = merged["total_cents"] or 0
        if merged.get("fx_rate_micros") and "currency" in new:
            new.update(fx_rate_micros=None, fx_date=None, fx_source=None)
    else:
        amount = money.mul_rate(merged["total_cents"] or 0, merged["fx_rate_micros"]) if merged.get("fx_rate_micros") else 0
        if "fx_rate_micros" in new and new["fx_rate_micros"] and "fx_source" not in new:
            new["fx_source"] = "manual"
    if amount != e["amount_cents"]:
        new["amount_cents"] = amount
    if "vendor" in new:
        new["vendor_norm"] = parsing.normalize_vendor(new["vendor"])
    changes = {k: [e.get(k), v] for k, v in new.items() if e.get(k) != v}
    if not changes:
        return get_entry(eid, c)
    edited = set(json.loads(e["user_edited"] or "[]"))
    edited |= {k for k in changes if k not in ("not_dup", "redactions", "vendor_norm", "amount_cents", "project_id",
                                               "fx_source")}
    sets = {k: v for k, v in new.items() if k in changes}
    sets["user_edited"] = json.dumps(sorted(edited))
    sets["updated_at"] = db.now()
    move = "project_id" in changes
    with db.tx(c):
        if move:
            sets["rec_no"] = _next_rec(c, sets["project_id"]) if sets["project_id"] else None
        c.execute(f"UPDATE ledger_entries SET {','.join(k + '=?' for k in sets)}, row_version=row_version+1 WHERE id=?",
                  [*sets.values(), eid])
        if move:
            _release_rec(c, e["project_id"])
        if "not_dup" in changes and sets.get("not_dup"):
            c.execute("UPDATE duplicate_flags SET status='dismissed', resolved_at=? WHERE (entry_id=? OR other_id=?) "
                      "AND status='open'", (db.now(), eid, eid))
        user_fields = {k for k in changes if k in AI_FIELDS}
        if user_fields:
            for k in user_fields:
                c.execute("INSERT INTO entry_fields(entry_id,field,value,source,updated_at) VALUES(?,?,?,'user',?) "
                          "ON CONFLICT(entry_id, field) DO UPDATE SET value=excluded.value, source='user', "
                          "confidence=NULL, updated_at=excluded.updated_at",
                          (eid, k, None if sets[k] is None else str(sets[k]), db.now()))
        audit.log(actor_name, "entry.update", "entry", eid,
                  {k: v for k, v in changes.items() if k not in ("vendor_norm",)}, c)
        if (merged["currency"] or base) != base and "currency" in changes and not merged.get("fx_rate_micros"):
            _auto_fx(c, eid)
        after_change(c, eid)
    return get_entry(eid, c)


def _auto_fx(c, eid):
    """Fill the exchange rate for a foreign-currency line from the daily rate table (spec items 14, 75)."""
    if not db.get_setting("fx_auto", c):
        return
    e = _entry(c, eid)
    base = base_currency(c, e["project_id"])
    if not e["txn_date"] or e["currency"] == base or e["fx_rate_micros"]:
        return
    from . import fx
    got = fx.lookup(e["currency"], base, e["txn_date"], c)
    if not got:
        return
    amount = money.mul_rate(e["total_cents"] or 0, got["rate_micros"])
    c.execute("UPDATE ledger_entries SET fx_rate_micros=?, fx_date=?, fx_source=?, amount_cents=?, "
              "row_version=row_version+1 WHERE id=?", (got["rate_micros"], got["day"], got["source"], amount, eid))


def apply_ai(eid, data, model, extraction_id=None, c=None):
    """Write fields the reader found, never overwriting anything a person edited or verified. Each field keeps
    its confidence and its box on the page (spec items 49, 71, 72)."""
    c = c or db.conn()
    e = _entry(c, eid)
    if project_locked(c, e["project_id"]) or e["deleted_at"]:
        return None
    edited = set(json.loads(e["user_edited"] or "[]"))
    verified = e["verification_status"] == "verified"
    base = base_currency(c, e["project_id"])
    keys = category_keys(c)
    upd = {}

    def put(k, v):
        if k not in edited and not verified and v not in (None, "") and e.get(k) != v:
            upd[k] = v

    def cents(x):
        try:
            return money.to_cents(str(x)) if x not in (None, "") else None
        except money.MoneyError:
            return None

    put("vendor", (data.get("vendor") or "").strip()[:80] or None)
    try:
        put("txn_date", valid_date(data.get("date")))
    except LedgerError:
        pass
    cur = (data.get("currency") or base or "USD").upper()[:3]
    total = cents(data.get("total"))
    if total is not None:
        put("currency", cur)
        put("total_cents", total)
    for src, dst in (("subtotal", "subtotal_cents"), ("tax", "tax_cents"), ("tip", "tip_cents"), ("fees", "fee_cents")):
        put(dst, cents(data.get(src)))
    put("card_last4", re.sub(r"\D", "", str(data.get("card_last4") or ""))[-4:] or None)
    put("invoice_no", data.get("invoice_number") or None)
    put("payment_method", (data.get("payment_method") or None))
    if data.get("category") in keys and "category_key" not in edited and e.get("category_key") in ("unsorted", None):
        put("category_key", data["category"])
    if "vendor" in upd:
        upd["vendor_norm"] = parsing.normalize_vendor(upd["vendor"])
    merged = {**e, **upd}
    if (merged["currency"] or base) == base:
        amount = merged["total_cents"] or 0
    else:
        amount = money.mul_rate(merged["total_cents"] or 0, merged["fx_rate_micros"]) if merged.get("fx_rate_micros") else 0
    if amount != e["amount_cents"]:
        upd["amount_cents"] = amount
    conf = data.get("confidence") or {}
    items = [i.get("description", "") for i in (data.get("line_items") or []) if isinstance(i, dict)]
    meta = {"model": model, "confidence": conf, "items": items[:40], "notes": data.get("notes"),
            "is_receipt": data.get("is_receipt", True), "receipt_count": data.get("receipt_count")}
    upd.update(ai_meta=json.dumps(meta), ai_state="done", ai_error=None, ai_model=model, updated_at=db.now())
    boxes = data.get("boxes") or {}
    with db.tx(c):
        c.execute(f"UPDATE ledger_entries SET {','.join(k + '=?' for k in upd)}, row_version=row_version+1 WHERE id=?",
                  [*upd.values(), eid])
        field_map = {"vendor": "vendor", "date": "txn_date", "total": "total_cents", "subtotal": "subtotal_cents",
                     "tax": "tax_cents", "tip": "tip_cents", "fees": "fee_cents", "currency": "currency",
                     "card_last4": "card_last4", "invoice_number": "invoice_no", "payment_method": "payment_method",
                     "category": "category_key"}
        for src, field in field_map.items():
            if field in edited:
                continue
            val = data.get(src)
            if val in (None, ""):
                continue
            if field.endswith("_cents"):
                val = cents(val)
            b = boxes.get(src) or {}
            box = b.get("box") or [None] * 4
            c.execute("INSERT INTO entry_fields(entry_id,field,value,confidence,page_no,x,y,w,h,source,extraction_id,"
                      "updated_at) VALUES(?,?,?,?,?,?,?,?,?,'ai',?,?) ON CONFLICT(entry_id, field) DO UPDATE SET "
                      "value=excluded.value, confidence=excluded.confidence, page_no=excluded.page_no, x=excluded.x, "
                      "y=excluded.y, w=excluded.w, h=excluded.h, source='ai', extraction_id=excluded.extraction_id, "
                      "updated_at=excluded.updated_at",
                      (eid, field, None if val is None else str(val),
                       float(conf[src]) if isinstance(conf.get(src), (int, float)) else None,
                       b.get("page"), *box, extraction_id, db.now()))
        audit.log(f"ai:{model}", "entry.ai_read", "entry", eid,
                  {k: v for k, v in upd.items() if k not in ("ai_meta", "updated_at", "vendor_norm")}, c)
        if (merged["currency"] or base) != base and not merged.get("fx_rate_micros"):
            _auto_fx(c, eid)
        after_change(c, eid)
    return get_entry(eid, c)


def set_ai_state(eid, state, error=None, c=None):
    c = c or db.conn()
    with db.tx(c):
        c.execute("UPDATE ledger_entries SET ai_state=?, ai_error=? WHERE id=?", (state, error, eid))


def delete_entry(eid, actor_name, c=None):
    c = c or db.conn()
    e = _entry(c, eid)
    check_unlocked(c, e["project_id"])
    if e["deleted_at"]:
        return {"ok": True}
    with db.tx(c):
        c.execute("UPDATE ledger_entries SET deleted_at=?, updated_at=?, row_version=row_version+1 WHERE id=?",
                  (db.now(), db.now(), eid))
        c.execute("UPDATE statement_lines SET entry_id=NULL, status='unmatched', match_score=NULL WHERE entry_id=?",
                  (eid,))
        _release_rec(c, e["project_id"])
        index_entry(c, eid)
        audit.log(actor_name, "entry.delete", "entry", eid, {"vendor": e["vendor"], "total_cents": e["total_cents"],
                                                             "rec_no": e["rec_no"]}, c)
        refresh_neighbours(c, e)
    return {"ok": True}


def restore_entry(eid, actor_name, c=None):
    c = c or db.conn()
    e = _entry(c, eid)
    check_unlocked(c, e["project_id"])
    with db.tx(c):
        rec = e["rec_no"]
        if e["project_id"] and rec is None:
            rec = _next_rec(c, e["project_id"])
        c.execute("UPDATE ledger_entries SET deleted_at=NULL, rec_no=?, updated_at=?, row_version=row_version+1 "
                  "WHERE id=?", (rec, db.now(), eid))
        audit.log(actor_name, "entry.restore", "entry", eid, {"rec_no": rec}, c)
        after_change(c, eid)
    return get_entry(eid, c)


def move_entries(ids, project_id, actor_name, c=None):
    c = c or db.conn()
    out = []
    for eid in ids:
        out.append(update_entry(int(eid), {"project_id": project_id}, actor_name, c=c))
    return out


# ---------------------------------------------------------------- allocations (spec items 10, 53)
def set_allocations(eid, items, actor_name, expect_version=None, c=None):
    """Split a line across folders, or mark parts personal or excluded. Every cent must be assigned: the parts
    have to add up to the line's amount exactly. An empty list removes the split."""
    c = c or db.conn()
    e = _entry(c, eid)
    if expect_version is not None and int(expect_version) != int(e["row_version"]):
        raise VersionConflict("This line changed since you opened it.", detail=get_entry(eid, c))
    check_unlocked(c, e["project_id"])
    keys = category_keys(c)
    clean = []
    for i, s in enumerate(items or []):
        try:
            amt = s.get("amount_cents")
            amt = int(amt) if isinstance(amt, int) else money.to_cents(s.get("amount_cents") or s.get("amount"))
        except money.MoneyError as ex:
            raise LedgerError(str(ex)) from ex
        if not amt or amt <= 0:
            continue
        typ = s.get("allocation_type") or "business"
        if typ not in ("business", "personal", "excluded"):
            raise LedgerError("Each part is business, personal or excluded.")
        cat = s.get("category_key") or s.get("category") or e["category_key"]
        if cat not in keys:
            raise LedgerError(f"No category called '{cat}'")
        clean.append({"allocation_type": typ, "category_key": cat, "amount_cents": amt, "ord": i,
                      "work_tag": (s.get("work_tag") or "").strip() or None, "note": (s.get("note") or "").strip() or None})
    total = sum(s["amount_cents"] for s in clean)
    if clean and total != e["amount_cents"]:
        diff = e["amount_cents"] - total
        raise LedgerError(f"The parts add up to {money.fmt(total)}, but the line is {money.fmt(e['amount_cents'])}. "
                          f"{'Assign' if diff > 0 else 'Remove'} {money.fmt(abs(diff))} more.",
                          detail={"difference_cents": diff})
    with db.tx(c):
        c.execute("DELETE FROM ledger_allocations WHERE entry_id=?", (eid,))
        for s in clean:
            c.execute("INSERT INTO ledger_allocations(entry_id,allocation_type,category_key,work_tag,amount_cents,note,"
                      "ord,created_at) VALUES(?,?,?,?,?,?,?,?)",
                      (eid, s["allocation_type"], s["category_key"], s["work_tag"], s["amount_cents"], s["note"],
                       s["ord"], db.now()))
        c.execute("UPDATE ledger_entries SET row_version=row_version+1, updated_at=? WHERE id=?", (db.now(), eid))
        audit.log(actor_name, "entry.allocations", "entry", eid, {"allocations": clean}, c)
    return get_entry(eid, c)


def split_evenly(eid, category_keys_list, actor_name, c=None):
    """Convenience: split a line evenly across folders, every cent assigned (largest remainder)."""
    c = c or db.conn()
    e = _entry(c, eid)
    parts = money.split_evenly(e["amount_cents"], len(category_keys_list))
    return set_allocations(eid, [{"category_key": k, "amount_cents": a} for k, a in zip(category_keys_list, parts)],
                           actor_name, c=c)


# ---------------------------------------------------------------- verification (spec items 28, 29)
def verify_entry(eid, user, actor_name, verified=True, c=None):
    c = c or db.conn()
    e = _entry(c, eid)
    check_unlocked(c, e["project_id"])
    st = "verified" if verified else "unverified"
    if e["verification_status"] == st:
        return get_entry(eid, c)
    with db.tx(c):
        c.execute("UPDATE ledger_entries SET verification_status=?, verified_by=?, verified_at=?, "
                  "row_version=row_version+1, updated_at=? WHERE id=?",
                  (st, user["id"] if (user and verified) else None, db.now() if verified else None, db.now(), eid))
        audit.log(actor_name, "entry.verify" if verified else "entry.unverify", "entry", eid, {}, c)
    return get_entry(eid, c)


# ---------------------------------------------------------------- duplicates (spec items 3, 24, 50, 70)
def _window(day):
    try:
        d0 = Date.fromisoformat(day)
    except (TypeError, ValueError):
        return None
    return (d0 - timedelta(days=1)).isoformat(), (d0 + timedelta(days=1)).isoformat()


def refresh_duplicates(c, eid):
    """Find lines this one may duplicate (only earlier lines, so the later copy is the one flagged) and store
    the flags. Flags a person dismissed or confirmed keep their decision."""
    e = c.execute("SELECT e.*, f.dhash FROM ledger_entries e LEFT JOIN source_files f ON f.sha256=e.file_sha "
                  "WHERE e.id=?", (eid,)).fetchone()
    if not e:
        return
    found = {}
    if not e["deleted_at"] and e["kind"] in ("receipt", "missing") and not e["not_dup"]:
        if e["file_sha"]:
            mine = {r["page_no"] for r in c.execute("SELECT page_no FROM entry_page_links WHERE entry_id=?", (eid,))}
            for o in c.execute("SELECT id FROM ledger_entries WHERE file_sha=? AND id<? AND deleted_at IS NULL "
                               "AND kind='receipt'", (e["file_sha"], eid)).fetchall():
                theirs = {r["page_no"] for r in c.execute("SELECT page_no FROM entry_page_links WHERE entry_id=?",
                                                          (o["id"],))}
                if not mine or not theirs or mine & theirs:  # split parts of one PDF aren't duplicates
                    found[(o["id"], "same_file")] = 1.0
        if e["vendor_norm"] and e["txn_date"] and e["total_cents"] > 0:
            for o in c.execute("SELECT id FROM ledger_entries WHERE vendor_norm=? AND txn_date=? AND total_cents=? "
                               "AND currency=? AND id<? AND deleted_at IS NULL AND kind IN ('receipt','missing')",
                               (e["vendor_norm"], e["txn_date"], e["total_cents"], e["currency"], eid)):
                found.setdefault((o["id"], "same_details"), 1.0)
        win = _window(e["txn_date"])
        if win and e["kind"] == "receipt":
            thr = int(db.get_setting("dup_dhash_threshold", c) or 8)
            for o in c.execute("SELECT x.id, x.vendor, x.total_cents, x.file_sha, f.dhash FROM ledger_entries x "
                               "LEFT JOIN source_files f ON f.sha256=x.file_sha WHERE x.txn_date BETWEEN ? AND ? "
                               "AND x.id<? AND x.deleted_at IS NULL AND x.kind='receipt'", (*win, eid)):
                if o["file_sha"] == e["file_sha"] or any(k[0] == o["id"] for k in found):
                    continue
                same_amt = e["total_cents"] > 0 and o["total_cents"] == e["total_cents"]
                unknown = not e["total_cents"] or not o["total_cents"]
                dist = vault.hamming(o["dhash"], e["dhash"])
                if dist <= thr and (same_amt or unknown):
                    found[(o["id"], "look_alike")] = round(1 - dist / 64, 3)
                elif same_amt and parsing.vendor_similarity(o["vendor"], e["vendor"]) >= 0.6:
                    found[(o["id"], "similar")] = round(parsing.vendor_similarity(o["vendor"], e["vendor"]), 3)
    existing = {(r["other_id"], r["match_type"]): r for r in
                c.execute("SELECT * FROM duplicate_flags WHERE entry_id=?", (eid,))}
    for (oid, mt), score in found.items():
        if (oid, mt) not in existing:
            c.execute("INSERT INTO duplicate_flags(entry_id,other_id,match_type,score,status,created_at) "
                      "VALUES(?,?,?,?,'open',?) ON CONFLICT DO NOTHING", (eid, oid, mt, score, db.now()))
    for key, r in existing.items():
        if key not in found and r["status"] == "open":
            c.execute("DELETE FROM duplicate_flags WHERE id=?", (r["id"],))


def refresh_neighbours(c, e):
    """After a line changes, lines that may now (or no longer) duplicate it are rechecked too."""
    ids = set()
    if e.get("file_sha"):
        ids |= {r["id"] for r in c.execute("SELECT id FROM ledger_entries WHERE file_sha=? AND id>?",
                                           (e["file_sha"], e["id"]))}
    win = _window(e.get("txn_date"))
    if win:
        ids |= {r["id"] for r in c.execute("SELECT id FROM ledger_entries WHERE txn_date BETWEEN ? AND ? AND id>?",
                                           (*win, e["id"]))}
    ids |= {r["entry_id"] for r in c.execute("SELECT entry_id FROM duplicate_flags WHERE other_id=?", (e["id"],))}
    for i in sorted(ids):
        refresh_duplicates(c, i)


def resolve_duplicate(flag_id, decision, user, actor_name, c=None):
    """decision: 'dismissed' (not a duplicate, both count) or 'confirmed' (a duplicate, the later line is left out)."""
    c = c or db.conn()
    if decision not in ("dismissed", "confirmed"):
        raise LedgerError("Choose 'not a duplicate' or 'duplicate'.")
    f = c.execute("SELECT * FROM duplicate_flags WHERE id=?", (flag_id,)).fetchone()
    if not f:
        raise NotFound("No such duplicate flag")
    check_unlocked(c, _entry(c, f["entry_id"])["project_id"])
    with db.tx(c):
        c.execute("UPDATE duplicate_flags SET status=?, resolved_by=?, resolved_at=? WHERE id=?",
                  (decision, user and user["id"], db.now(), flag_id))
        audit.log(actor_name, "entry.duplicate_" + decision, "entry", f["entry_id"],
                  {"other": f["other_id"], "match": f["match_type"]}, c)
    return get_entry(f["entry_id"], c)


def preflight(shas: list[str], c=None) -> dict:
    """Before uploading, the browser sends the SHA-256 of each file; known files are reported so the person can
    skip them (spec item 24)."""
    c = c or db.conn()
    shas = [s for s in shas if re.fullmatch(r"[0-9a-f]{64}", s or "")][:500]
    if not shas:
        return {}
    out = {}
    for r in c.execute(f"SELECT e.id, e.file_sha, e.rec_no, e.vendor, e.txn_date, e.total_cents, e.project_id, "
                       f"p.title FROM ledger_entries e LEFT JOIN projects p ON p.id=e.project_id WHERE e.file_sha IN "
                       f"{db.in_clause(len(shas))} AND e.deleted_at IS NULL ORDER BY e.id", shas):
        out.setdefault(r["file_sha"], {"entry_id": r["id"], "rec": rec_code(r["rec_no"], c), "vendor": r["vendor"],
                                       "txn_date": r["txn_date"], "total_cents": r["total_cents"],
                                       "project": r["title"]})
    return out


# ---------------------------------------------------------------- derived state
def recompute_math(c, eid):
    e = c.execute("SELECT subtotal_cents, tax_cents, tip_cents, fee_cents, total_cents, kind FROM ledger_entries "
                  "WHERE id=?", (eid,)).fetchone()
    if not e:
        return
    st = "ok" if e["kind"] in ("mileage", "per_diem") else \
        money.check_math(e["subtotal_cents"], e["tax_cents"], e["tip_cents"], e["fee_cents"], e["total_cents"])[0]
    c.execute("UPDATE ledger_entries SET math_status=? WHERE id=? AND math_status<>?", (st, eid, st))


def index_entry(c, eid):
    """Search text for a line: its own fields, its REC code and the receipt's text (spec item 59)."""
    e = c.execute("SELECT e.*, f.text AS file_text, f.original_name FROM ledger_entries e LEFT JOIN source_files f "
                  "ON f.sha256=e.file_sha WHERE e.id=?", (eid,)).fetchone()
    if not e:
        return
    body = " ".join(str(x) for x in (
        e["vendor"], e["note"], e["purpose"], e["attendees"], e["work_tag"], e["invoice_no"], e["reference_code"],
        e["category_key"], e["location"], e["origin"], e["destination"], e["missing_reason"], e["original_name"],
        money.from_cents(e["total_cents"]), rec_code(e["rec_no"], c), (e["file_text"] or "")[:4000]) if x)
    c.execute("INSERT INTO entry_search(entry_id, body) VALUES(?,?) ON CONFLICT(entry_id) DO UPDATE SET body=excluded.body",
              (eid, body))
    if not c.pg:
        c.execute("DELETE FROM entry_fts WHERE rowid=?", (eid,))
        if not e["deleted_at"]:
            c.execute("INSERT INTO entry_fts(rowid, body) VALUES(?,?)", (eid, body))


def after_change(c, eid):
    recompute_math(c, eid)
    index_entry(c, eid)
    refresh_duplicates(c, eid)
    e = c.execute("SELECT id, file_sha, txn_date FROM ledger_entries WHERE id=?", (eid,)).fetchone()
    if e:
        refresh_neighbours(c, e)


def rebuild_derived(c=None):
    """Recompute math status, search text and duplicate flags for every line (after a migration or restore)."""
    c = c or db.conn()
    ids = [r["id"] for r in c.execute("SELECT id FROM ledger_entries ORDER BY id")]
    with db.tx(c):
        for eid in ids:
            recompute_math(c, eid)
            index_entry(c, eid)
            refresh_duplicates(c, eid)
    return len(ids)


def search_ids(q: str, limit=500, c=None) -> list[int]:
    c = c or db.conn()
    q = (q or "").strip()
    if not q:
        return []
    if c.pg:
        return [r["entry_id"] for r in c.execute(
            "SELECT entry_id FROM entry_search WHERE body ILIKE ? ORDER BY similarity(body, ?) DESC LIMIT ?",
            (f"%{q}%", q, limit))]
    terms = [t for t in re.findall(r"[\w.$€£-]+", q.lower()) if t]
    if not terms:
        return []
    match = " ".join('"' + t.replace('"', "") + '"*' for t in terms)
    try:
        return [r["rowid"] for r in c.execute("SELECT rowid FROM entry_fts WHERE entry_fts MATCH ? ORDER BY rank LIMIT ?",
                                              (match, limit))]
    except Exception:
        return [r["entry_id"] for r in c.execute("SELECT entry_id FROM entry_search WHERE lower(body) LIKE ? LIMIT ?",
                                                 (f"%{q.lower()}%", limit))]


# ---------------------------------------------------------------- reading lines with their state
def _alloc_map(e, allocs):
    """Category -> claimable cents for a line (business parts only)."""
    out = defaultdict(int)
    parts = allocs.get(e["id"])
    if parts:
        for a in parts:
            if a["allocation_type"] == "business":
                out[a["category_key"] or e["category_key"]] += a["amount_cents"]
    elif e["reimbursable"]:
        out[e["category_key"]] += e["amount_cents"]
    return dict(out)


def evaluate(c, project_ids=None, entry_ids=None):
    """State for live lines: status (dup/review/policy/ok), reasons (the exception queue), policy violations,
    duplicates, claimable cents. Scope = the given projects (None in the set = the inbox) or everything."""
    where, args = ["e.deleted_at IS NULL"], []
    if project_ids is not None:
        ids = [p for p in project_ids if p]
        parts = []
        if ids:
            parts.append(f"e.project_id IN {db.in_clause(len(ids))}")
            args += ids
        if None in project_ids:
            parts.append("e.project_id IS NULL")
        where.append("(" + (" OR ".join(parts) or "1=0") + ")")
    es = c.execute("SELECT e.* FROM ledger_entries e WHERE " + " AND ".join(where) + " ORDER BY e.id", args).fetchall()
    ids = [e["id"] for e in es]
    if entry_ids:
        extra = [i for i in entry_ids if i not in set(ids)]
        if extra:
            es += c.execute(f"SELECT * FROM ledger_entries WHERE id IN {db.in_clause(len(extra))}", extra).fetchall()
            ids += extra
    allocs, fields, flags = defaultdict(list), defaultdict(dict), defaultdict(list)
    if ids:
        for chunk in _chunks(ids):
            q = db.in_clause(len(chunk))
            for a in c.execute(f"SELECT * FROM ledger_allocations WHERE entry_id IN {q} ORDER BY ord, id", chunk):
                allocs[a["entry_id"]].append(a)
            for f in c.execute(f"SELECT * FROM entry_fields WHERE entry_id IN {q}", chunk):
                fields[f["entry_id"]][f["field"]] = f
            for d in c.execute(f"SELECT d.*, o.rec_no AS other_rec, o.vendor AS other_vendor, o.project_id AS "
                               f"other_project, o.deleted_at AS other_deleted FROM duplicate_flags d JOIN ledger_entries"
                               f" o ON o.id=d.other_id WHERE d.entry_id IN {q} ORDER BY d.id", chunk):
                if not d["other_deleted"]:
                    flags[d["entry_id"]].append(d)
    conf_min = float(db.get_setting("ai_confidence", c) or 0.9)
    require_memo = bool(db.get_setting("require_memo", c))
    bases = {}
    state = {}
    for e in es:
        pid = e["project_id"]
        if pid not in bases:
            bases[pid] = base_currency(c, pid)
        s = {"status": "ok", "reasons": [], "policy": [], "dup_of": None, "duplicates": [], "unallocated_cents": 0,
             "low_confidence": []}
        state[e["id"]] = s
        for d in flags[e["id"]]:
            s["duplicates"].append({"flag_id": d["id"], "other_id": d["other_id"], "match_type": d["match_type"],
                                    "score": d["score"], "status": d["status"], "other_rec": rec_code(d["other_rec"], c),
                                    "other_vendor": d["other_vendor"]})
            if e["not_dup"] or d["status"] == "dismissed":
                continue
            if d["status"] == "confirmed" or d["match_type"] in ("same_file", "same_details"):
                s["dup_of"] = s["dup_of"] or d["other_id"]
        if e["kind"] in ("receipt", "missing"):
            if not (e["vendor"] or "").strip():
                s["reasons"].append("No vendor")
            if not e["txn_date"]:
                s["reasons"].append("No date")
            if not e["total_cents"]:
                s["reasons"].append("No amount")
        if (e["currency"] or bases[pid]) != bases[pid] and not e["fx_rate_micros"]:
            s["reasons"].append("Needs an exchange rate")
        if (e["currency"] or bases[pid]) != bases[pid] and e["fx_rate_micros"] and e["fx_date"] and e["txn_date"]:
            try:
                gap = abs((Date.fromisoformat(e["txn_date"]) - Date.fromisoformat(e["fx_date"])).days)
                if gap > 7:
                    s["reasons"].append(f"Exchange rate is stale (from {e['fx_date']}); refresh it")
            except (TypeError, ValueError):
                pass
        if e["math_status"] == "mismatch":
            diff = (e["total_cents"] or 0) - sum(e[k] or 0 for k in ("subtotal_cents", "tax_cents", "tip_cents",
                                                                      "fee_cents"))
            s["reasons"].append(f"Totals don't add up (off by {money.fmt(abs(diff), e['currency'])})")
        parts = allocs.get(e["id"]) or []
        if parts:
            gap = e["amount_cents"] - sum(a["amount_cents"] for a in parts)
            if gap:
                s["unallocated_cents"] = gap
                s["reasons"].append(f"Split doesn't add up ({money.fmt(abs(gap))} {'unassigned' if gap > 0 else 'over'})")
        if require_memo and e["kind"] != "mileage" and not (e["purpose"] or "").strip():
            s["reasons"].append("Needs a business purpose")
        meta = json.loads(e["ai_meta"] or "null") or {}
        if e["verification_status"] != "verified":
            edited = set(json.loads(e["user_edited"] or "[]"))
            low = sorted(k for k, f in fields[e["id"]].items() if f["source"] == "ai" and f["confidence"] is not None
                         and f["confidence"] < conf_min and k not in edited)
            if low:
                s["low_confidence"] = low
                s["reasons"].append("Check " + ", ".join(_label(k) for k in low))
            if meta.get("is_receipt") is False:
                s["reasons"].append("May not be a receipt")
            if (meta.get("receipt_count") or 1) > 1:
                s["reasons"].append(f"Looks like {meta['receipt_count']} receipts in one file")
            if any(d["status"] == "open" and d["match_type"] in ("look_alike", "similar") for d in flags[e["id"]]) \
                    and not e["not_dup"] and not s["dup_of"]:
                s["reasons"].append("Possible duplicate")
    live = []
    for e in es:
        if state[e["id"]]["dup_of"]:
            continue
        meta = json.loads(e["ai_meta"] or "null") or {}
        alloc = _alloc_map(e, allocs)
        live.append({**e, "alloc": alloc, "reimbursable_cents": sum(alloc.values()),
                     "ai_items": " ".join(meta.get("items") or [])})
    pols = policy.list_policies(c, enabled_only=True)
    by_project = defaultdict(list)
    for e in live:
        by_project[e["project_id"]].append(e)
    for group in by_project.values():
        for eid, viol in policy.evaluate(group, pols).items():
            state[eid]["policy"] = viol
    for e in es:
        s = state[e["id"]]
        open_policy = s["policy"] and not (e["justification"] or "").strip()
        s["status"] = "dup" if s["dup_of"] else "review" if s["reasons"] else "policy" if open_policy else "ok"
        s["claim_cents"] = 0 if s["dup_of"] else sum(_alloc_map(e, allocs).values())
        s["allocations"] = allocs.get(e["id"], [])
        s["fields"] = fields.get(e["id"], {})
    return {e["id"]: e for e in es}, state


def _label(field):
    return {"txn_date": "date", "total_cents": "total", "subtotal_cents": "subtotal", "tax_cents": "tax",
            "tip_cents": "tip", "fee_cents": "fees", "category_key": "category", "invoice_no": "invoice number",
            "card_last4": "card"}.get(field, field.replace("_", " "))


def _chunks(ids, n=400):
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def shape(e, s, files=None, pages=None, matches=None, c=None, prefix=None):
    """One line as the API returns it. Money is cents; rates and quantities are also given as plain strings."""
    f = (files or {}).get(e["file_sha"]) if e.get("file_sha") else None
    meta = json.loads(e.get("ai_meta") or "null")
    s = s or {}
    fields = {}
    for k, fr in (s.get("fields") or {}).items():
        box = [fr["x"], fr["y"], fr["w"], fr["h"]] if fr["x"] is not None else None
        fields[k] = {"value": fr["value"], "confidence": fr["confidence"], "page": fr["page_no"], "box": box,
                     "source": fr["source"]}
    out = {k: e.get(k) for k in (
        "id", "project_id", "rec_no", "kind", "file_sha", "display_sha", "vendor", "txn_date", "currency",
        "subtotal_cents", "tax_cents", "tip_cents", "fee_cents", "total_cents", "fx_rate_micros", "fx_date", "fx_source",
        "amount_cents", "payment_method", "card_last4", "invoice_no", "reference_code", "category_key", "work_tag",
        "purpose", "attendees", "note", "justification", "missing_reason", "reimbursable", "miles_milli",
        "rate_micros", "origin", "destination", "days_milli", "location", "source", "ai_state", "ai_error", "ai_model",
        "verification_status", "verified_at", "math_status", "not_dup", "deleted_at", "row_version", "created_at",
        "updated_at")}
    out.update({
        "rec": rec_code(e.get("rec_no"), c, prefix),
        "fx_rate": money.micros_str(e.get("fx_rate_micros")) or None,
        "miles": money.milli_str(e.get("miles_milli")) or None,
        "rate": money.micros_str(e.get("rate_micros")) or None,
        "days": money.milli_str(e.get("days_milli")) or None,
        "math_diff_cents": ((e.get("total_cents") or 0) - sum(e.get(k) or 0 for k in (
            "subtotal_cents", "tax_cents", "tip_cents", "fee_cents"))) if e.get("subtotal_cents") is not None else None,
        "redactions": json.loads(e.get("redactions") or "[]"),
        "user_edited": json.loads(e.get("user_edited") or "[]"),
        "ai": meta,
        "file": {"mime": f["mime"], "name": f["original_name"], "size": f["size"], "pages": f["pages"],
                 "thumb": bool(f["has_thumb"]), "channel": f["ingest_channel"], "scan": f["scan_status"]} if f else None,
        "pages": (pages or {}).get(e["id"], []),
        "fields": fields,
        "allocations": [{k: a[k] for k in ("id", "allocation_type", "category_key", "work_tag", "amount_cents", "note")}
                        for a in s.get("allocations", [])],
        "claim_cents": s.get("claim_cents", 0),
        "line_hash": line_hash(e),
        "status": ("deleted" if e.get("deleted_at") else s.get("status", "ok")),
        "dup_of": s.get("dup_of"),
        "duplicates": s.get("duplicates", []),
        "reasons": s.get("reasons", []),
        "policy": s.get("policy", []),
        "low_confidence": s.get("low_confidence", []),
        "unallocated_cents": s.get("unallocated_cents", 0),
        "statement_match": (matches or {}).get(e["id"]),
    })
    return out


def _related(c, es):
    shas = sorted({e["file_sha"] for e in es if e.get("file_sha")})
    files, pages, matches = {}, defaultdict(list), {}
    for chunk in _chunks(shas):
        for f in c.execute(f"SELECT sha256, mime, original_name, size, pages, has_thumb, ingest_channel, scan_status "
                           f"FROM source_files WHERE sha256 IN {db.in_clause(len(chunk))}", chunk):
            files[f["sha256"]] = f
    ids = [e["id"] for e in es]
    for chunk in _chunks(ids):
        q = db.in_clause(len(chunk))
        for p in c.execute(f"SELECT entry_id, file_sha, page_no FROM entry_page_links WHERE entry_id IN {q} ORDER BY "
                           f"entry_id, ord", chunk):
            pages[p["entry_id"]].append({"file_sha": p["file_sha"], "page": p["page_no"]})
        for m in c.execute(f"SELECT id, entry_id, txn_date, description, amount_cents FROM statement_lines WHERE "
                           f"entry_id IN {q}", chunk):
            matches[m["entry_id"]] = m
    return files, pages, matches


def get_entry(eid, c=None):
    c = c or db.conn()
    e = _entry(c, eid)
    entries, state = evaluate(c, {e["project_id"]}, entry_ids=[eid])
    files, pages, matches = _related(c, [e])
    return shape(entries.get(eid, e), state.get(eid), files, pages, matches, c)


def list_entries(project="all", category=None, status=None, q=None, kind=None, date_from=None, date_to=None,
                 verification=None, include_deleted=False, sort=None, limit=5000, c=None):
    c = c or db.conn()
    scope = None
    if project == "inbox":
        scope = {None}
    elif project not in (None, "all", ""):
        scope = {int(project)}
    entries, state = evaluate(c, scope)
    es = list(entries.values())
    if include_deleted:
        where, args = ["deleted_at IS NOT NULL"], []
        if scope == {None}:
            where.append("project_id IS NULL")
        elif scope:
            where.append("project_id=?")
            args.append(next(iter(scope)))
        es += c.execute("SELECT * FROM ledger_entries WHERE " + " AND ".join(where), args).fetchall()
    es = visibility.filter_entries(es, c)
    if category:
        es = [e for e in es if e["category_key"] == category or
              any(a["category_key"] == category for a in state.get(e["id"], {}).get("allocations", []))]
    if kind:
        es = [e for e in es if e["kind"] == kind]
    if date_from:
        es = [e for e in es if (e["txn_date"] or "") >= date_from]
    if date_to:
        es = [e for e in es if e["txn_date"] and e["txn_date"] <= date_to]
    if verification:
        es = [e for e in es if e["verification_status"] == verification]
    if q:
        hits = search_ids(q, c=c)
        rank = {i: n for n, i in enumerate(hits)}
        es = [e for e in es if e["id"] in rank]
    files, pages, matches = _related(c, es)
    prefix = db.get_setting("rec_prefix", c) or "REC-"     # once, not once per line
    out = [shape(e, state.get(e["id"]), files, pages, matches, c, prefix) for e in es]
    if status:
        want = set(status.split(","))
        out = [x for x in out if x["status"] in want]
    key = {"date": lambda x: (x["txn_date"] or "9999", x["id"]), "amount": lambda x: (-(x["total_cents"] or 0), x["id"]),
           "vendor": lambda x: ((x["vendor"] or "~").lower(), x["id"]), "rec": lambda x: (x["rec_no"] or 10 ** 9, x["id"]),
           "status": lambda x: (["review", "policy", "dup", "ok", "deleted"].index(x["status"]), x["id"])}
    if q and not sort:
        out.sort(key=lambda x: rank.get(x["id"], 0))
    else:
        s = (sort or "date").lstrip("-")
        out.sort(key=key.get(s, key["date"]), reverse=(sort or "").startswith("-"))
    return out[:limit] if limit else out


def exceptions(project="all", c=None):
    """Reviewer exception queue (#2): unverified lines with reasons, biggest dollars first."""
    c = c or db.conn()
    scope = {None} if project == "inbox" else None if project in (None, "all", "") else {int(project)}
    entries, state = evaluate(c, scope)
    out = []
    for e in visibility.filter_entries(list(entries.values()), c):
        s = state.get(e["id"]) or {}
        if e["verification_status"] == "verified":
            continue
        reasons = list(s.get("reasons") or [])
        if s.get("status") == "policy" and not reasons:
            reasons = ["Policy violation: add a justification"]
        if not reasons and s.get("status") in ("dup", "review"):
            reasons = ["Needs review"]
        if not reasons:
            continue
        out.append({"id": e["id"], "rec": rec_code(e["rec_no"], c), "project_id": e["project_id"],
                    "vendor": e["vendor"], "txn_date": e["txn_date"], "total_cents": e["total_cents"] or 0,
                    "currency": e["currency"], "category_key": e["category_key"],
                    "status": s.get("status", "review"), "reasons": reasons,
                    "low_confidence": s.get("low_confidence") or [],
                    "dollars_at_risk_cents": abs(int(e["total_cents"] or 0))})
    out.sort(key=lambda x: (-x["dollars_at_risk_cents"], x["id"]))
    return out


def overview(project="all", c=None):
    """Totals for the dashboard: per folder, what's claimable, and how many lines need attention."""
    c = c or db.conn()
    # straight from the evaluated state: the dashboard needs no per-line shaping (that was most of its time)
    scope = {None} if project == "inbox" else None if project in (None, "all", "") else {int(project)}
    entries, state = evaluate(c, scope)
    items = []
    for e in visibility.filter_entries(list(entries.values()), c):
        st = state.get(e["id"]) or {}
        items.append({"category_key": e["category_key"], "reimbursable": e["reimbursable"],
                      "amount_cents": e["amount_cents"], "verification_status": e["verification_status"],
                      "ai_state": e["ai_state"], "txn_date": e["txn_date"], "status": st.get("status", "ok"),
                      "claim_cents": st.get("claim_cents", 0), "allocations": st.get("allocations", [])})
    # archived categories are included while lines still use them, so the folders always add up to the total
    cats = categories(c, include_archived=True)
    by_cat = {x["key"]: {"key": x["key"], "name": x["name"], "color": x["color"], "count": 0, "total_cents": 0,
                         "archived": bool(x["archived_at"])} for x in cats}
    for i in items:
        touched = {i["category_key"]} | {a["category_key"] for a in i["allocations"]}
        for k in touched:
            if k in by_cat:
                by_cat[k]["count"] += 1
        if i["status"] == "dup":
            continue
        if i["allocations"]:
            for a in i["allocations"]:
                if a["allocation_type"] == "business" and a["category_key"] in by_cat:
                    by_cat[a["category_key"]]["total_cents"] += a["amount_cents"]
        elif i["reimbursable"] and i["category_key"] in by_cat:
            by_cat[i["category_key"]]["total_cents"] += i["amount_cents"]
    live = [i for i in items if i["status"] != "dup"]
    dates = sorted(i["txn_date"] for i in live if i["txn_date"])
    inbox = len(visibility.filter_entries(c.execute(
        "SELECT id, project_id, created_by FROM ledger_entries WHERE deleted_at IS NULL AND project_id IS NULL"
    ).fetchall(), c))
    return {
        "total_cents": sum(i["claim_cents"] for i in live),
        "count": len(items),
        "claimable": len(live),
        "review": sum(i["status"] == "review" for i in items),
        "policy": sum(i["status"] == "policy" for i in items),
        "dups": sum(i["status"] == "dup" for i in items),
        "unverified": sum(i["verification_status"] != "verified" for i in live),
        "ai_pending": sum(i["ai_state"] in ("queued", "running") for i in items),
        "period": [dates[0], dates[-1]] if dates else None,
        "folders": [f for f in by_cat.values() if not f["archived"] or f["count"]],
        "inbox": inbox,
        "currency": home_currency(c),
    }
