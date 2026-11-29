"""Card and bank statement matching: every charge should have a receipt, every receipt a charge."""
import csv
from decimal import Decimal
import json
import io
import re
from datetime import date as Date, datetime

from . import audit, db, ledger, money, parsing, vault

DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%m-%d-%Y", "%d/%m/%Y", "%b %d, %Y", "%d %b %Y", "%Y/%m/%d",
                "%m.%d.%Y", "%d.%m.%Y")


def _date(s):
    s = (s or "").strip().split(" ")[0] if re.match(r"^\d", (s or "").strip()) else (s or "").strip()
    for f in DATE_FORMATS:
        try:
            return datetime.strptime(s, f).date().isoformat()  # noqa: DTZ007 - a calendar date, no time of day
        except ValueError:
            continue
    return parsing.find_date(s) or None


def _num(s):
    s = (s or "").strip()
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")") or s.startswith("-") or s.endswith("-")
    s = re.sub(r"[^\d.,]", "", s)
    if s.count(",") and s.count(".") == 0 and re.search(r",\d{2}$", s):
        s = s.replace(".", "").replace(",", ".")
    s = s.replace(",", "")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def _pick(headers, *names, avoid=()):
    low = [h.lower().strip() for h in headers]
    for n in names:
        for i, h in enumerate(low):
            if n in h and not any(a in h for a in avoid):
                return i
    return None


def parse_statement(text: str):
    """Read a bank/card CSV. Returns purchases as positive amounts plus what was detected."""
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(x.strip() for x in r)]
    if not rows:
        raise ledger.LedgerError("That CSV is empty.")
    hi = 0
    for i, r in enumerate(rows[:10]):
        if any(re.search(r"date", x, re.I) for x in r):
            hi = i
            break
    headers, body = rows[hi], rows[hi + 1:]
    di = _pick(headers, "transaction date", "trans date", "trans. date", "date", avoid=("post",))
    if di is None:
        di = _pick(headers, "date")
    de = _pick(headers, "description", "merchant", "payee", "name", "details", "memo", "narrative")
    ai = _pick(headers, "amount", "amt")
    debit = _pick(headers, "debit", "withdrawal", "spent", "charge")
    credit = _pick(headers, "credit", "deposit", "received", "payment")
    if di is None or (ai is None and debit is None):
        raise ledger.LedgerError("Couldn't find date and amount columns in that CSV.",
                                 detail={"headers": headers})
    raw = []
    for r in body:
        if len(r) <= max(i for i in (di, de, ai, debit, credit) if i is not None):
            continue
        d = _date(r[di])
        if not d:
            continue
        desc = r[de].strip() if de is not None else ""
        if ai is not None:
            v = _num(r[ai])
            if v is None:
                continue
            raw.append((d, desc, v))
        else:
            dv = _num(r[debit]) if debit is not None else None
            cv = _num(r[credit]) if credit is not None else None
            if dv:
                raw.append((d, desc, -abs(dv)))
            elif cv:
                raw.append((d, desc, abs(cv)))
    if not raw:
        raise ledger.LedgerError("No transactions found in that CSV.")
    if ai is not None:
        neg = sum(1 for x in raw if x[2] < 0)
        purchases_negative = neg >= len(raw) / 2
    else:
        purchases_negative = True
    lines = []
    for d, desc, v in raw:
        is_purchase = (v < 0) if purchases_negative else (v > 0)
        if is_purchase and abs(v) > 0:
            lines.append({"txn_date": d, "description": desc, "amount_cents": money.to_cents(f"{abs(v):.2f}")})
    return lines, {"headers": headers, "date": headers[di], "description": headers[de] if de is not None else None,
                   "amount": headers[ai] if ai is not None else None,
                   "purchases_negative": purchases_negative, "rows": len(raw), "purchases": len(lines)}


def import_statement(data: bytes, name: str, actor_name: str, c=None):
    c = c or db.conn()
    text = data.decode("utf-8-sig", "ignore")
    lines, info = parse_statement(text)
    sha, _ = vault.store(data, name or "statement.csv", "text/csv", c=c)
    with db.tx(c):
        sid = c.insert("statements", {"name": name, "file_sha": sha, "columns": json.dumps(info), "imported_at": db.now()})
        n = 0
        for l in lines:
            dupe = c.execute("SELECT 1 FROM statement_lines WHERE txn_date=? AND amount_cents=? AND description=?",
                             (l["txn_date"], l["amount_cents"], l["description"])).fetchone()
            if dupe:
                continue
            c.execute("INSERT INTO statement_lines(statement_id,txn_date,description,amount_cents) VALUES(?,?,?,?)",
                      (sid, l["txn_date"], l["description"], l["amount_cents"]))
            n += 1
        audit.log(actor_name, "statement.import", "statement", sid, {"name": name, "file": sha, "lines": n}, c)
    res = auto_match(actor_name, c=c)
    return {"statement_id": sid, "lines": n, "skipped_existing": len(lines) - n, "detected": info, **res}


def _days_apart(a, b):
    try:
        return abs((Date.fromisoformat(a) - Date.fromisoformat(b)).days)
    except (TypeError, ValueError):
        return 99


def score(line, e, base, window):
    """0..1 match score between a card charge and a ledger line (v2: 1% tolerance)."""
    dd = _days_apart(line["txn_date"], e["txn_date"])
    if dd > window:
        return 0.0
    total = int(e["total_cents"] or 0)
    charge = int(line["amount_cents"] or 0)
    if (e["currency"] or base) == base:
        tolerance = max(1, round(charge * 0.01))
        if abs(total - charge) > tolerance:
            return 0.0
        amt = 1.0
    else:
        if not total:
            return 0.0
        amt = 0.6
    vs = parsing.vendor_similarity(line["description"], e["vendor"])
    s = 0.5 * amt + 0.3 * (1 - dd / (window + 1)) + 0.2 * vs
    if (e["currency"] or base) != base and vs < 0.6:
        return 0.0
    return round(s, 3)


def suggest_candidates(line_id, c=None):
    """Ranked candidates for one unmatched charge (v2 manual confirm)."""
    c = c or db.conn()
    line = c.execute("SELECT * FROM statement_lines WHERE id=?", (line_id,)).fetchone()
    if not line:
        raise ledger.NotFound("Charge not found")
    base = ledger.home_currency(c)
    window = int(db.get_setting("match_days", c) or 3)
    taken = {r["entry_id"] for r in c.execute("SELECT entry_id FROM statement_lines WHERE entry_id IS NOT NULL")}
    entries, state = ledger.evaluate(c)
    out = []
    for eid, e in entries.items():
        if eid in taken or state[eid]["dup_of"] or e["kind"] not in ("receipt", "missing"):
            continue
        s = score(line, e, base, window)
        if s > 0:
            out.append({"score": s, "entry_id": eid, "rec": ledger.rec_code(e["rec_no"], c),
                        "vendor": e["vendor"], "txn_date": e["txn_date"], "total_cents": e["total_cents"],
                        "currency": e["currency"]})
    out.sort(key=lambda x: -x["score"])
    return out[:5]


def auto_match(actor_name, c=None):
    """Link charges to lines when one candidate is clearly best; ambiguous ones are left for a person."""
    c = c or db.conn()
    base = ledger.home_currency(c)
    window = int(db.get_setting("match_days", c) or 3)
    open_lines = c.execute("SELECT * FROM statement_lines WHERE status='unmatched' ORDER BY txn_date").fetchall()
    taken = {r["entry_id"] for r in c.execute("SELECT entry_id FROM statement_lines WHERE entry_id IS NOT NULL")}
    entries, state = ledger.evaluate(c)
    cands = [e for eid, e in entries.items() if e["kind"] in ("receipt", "missing") and eid not in taken
             and not state[eid]["dup_of"]]
    matched = 0
    for l in open_lines:
        scored = sorted(((score(l, e, base, window), e) for e in cands if e["id"] not in taken), key=lambda x: -x[0])
        if not scored or scored[0][0] < 0.6:
            continue
        if len(scored) > 1 and scored[1][0] >= scored[0][0] - 0.05 and scored[1][0] >= 0.6:
            continue
        s, e = scored[0]
        _link(c, l, e, s, actor_name, base)
        taken.add(e["id"])
        matched += 1
    return {"matched": matched}


def _link(c, line, e, s, actor_name, base):
    with db.tx(c):
        c.execute("UPDATE statement_lines SET entry_id=?, match_score=?, status='matched' WHERE id=?",
                  (e["id"], s, line["id"]))
        audit.log(actor_name, "statement.match", "statement_line", line["id"],
                  {"entry_id": e["id"], "score": s, "amount_cents": line["amount_cents"]}, c)
    if (e["currency"] or base) != base and e.get("total_cents") and not ledger.project_locked(c, e["project_id"]):
        # The card charge is what was really paid in the home currency: use its implied rate.
        rate = money.to_micros(str((Decimal(line["amount_cents"]) / Decimal(e["total_cents"])).quantize(Decimal("0.000001"))))
        ledger.update_entry(e["id"], {"fx_rate_micros": rate, "fx_source": "card statement", "fx_date": line["txn_date"]},
                            actor_name, c=c)


def match(line_id, entry_id, actor_name, c=None):
    c = c or db.conn()
    l = c.execute("SELECT * FROM statement_lines WHERE id=?", (line_id,)).fetchone()
    e = c.execute("SELECT * FROM ledger_entries WHERE id=? AND deleted_at IS NULL", (entry_id,)).fetchone()
    if not l or not e:
        raise ledger.NotFound("Charge or line not found")
    if c.execute("SELECT 1 FROM statement_lines WHERE entry_id=? AND id<>?", (entry_id, line_id)).fetchone():
        raise ledger.LedgerError("That line is already matched to another charge.")
    _link(c, l, e, 1.0, actor_name, ledger.home_currency(c))
    return {"ok": True}


def unmatch(line_id, actor_name, c=None):
    c = c or db.conn()
    with db.tx(c):
        c.execute("UPDATE statement_lines SET entry_id=NULL, match_score=NULL, status='unmatched' WHERE id=?", (line_id,))
        audit.log(actor_name, "statement.unmatch", "statement_line", line_id, {}, c)
    return {"ok": True}


def ignore(line_id, actor_name, c=None):
    c = c or db.conn()
    with db.tx(c):
        c.execute("UPDATE statement_lines SET status='ignored', entry_id=NULL WHERE id=?", (line_id,))
        audit.log(actor_name, "statement.ignore", "statement_line", line_id, {}, c)
    return {"ok": True}


def declare_missing(line_id, actor_name, reason=None, project_id="auto", user_id=None, c=None):
    """A charge with no receipt becomes a missing-proof line with the reason printed in the packet."""
    c = c or db.conn()
    l = c.execute("SELECT * FROM statement_lines WHERE id=?", (line_id,)).fetchone()
    if not l:
        raise ledger.NotFound("Charge not found")
    fields = {"date": l["txn_date"], "total_cents": l["amount_cents"], "vendor": (l["description"] or "")[:80] or
              "Card charge", "missing_reason": reason or "No receipt; card charge on the statement",
              "source": "statement", "source_ref": str(line_id)}
    if project_id != "auto":
        fields["project_id"] = project_id
    e = ledger.add_line("missing", fields, actor_name, user_id, c)
    with db.tx(c):
        c.execute("UPDATE statement_lines SET entry_id=?, status='missing', match_score=1 WHERE id=?", (e["id"], line_id))
    return e


def summary(c=None):
    c = c or db.conn()
    lines = c.execute("SELECT sl.*, s.name AS statement FROM statement_lines sl JOIN statements s ON "
                      "s.id=sl.statement_id ORDER BY sl.txn_date, sl.id").fetchall()
    matched_ids = {l["entry_id"] for l in lines if l["entry_id"]}
    dates = sorted(l["txn_date"] for l in lines if l["txn_date"])
    no_charge = []
    if dates:
        rs = ledger.list_entries(c=c, date_from=dates[0], date_to=dates[-1])
        no_charge = [r for r in rs if r["kind"] == "receipt" and r["id"] not in matched_ids and r["status"] != "dup"]
    by_id = {}
    if matched_ids:
        ids = list(matched_ids)
        by_id = {r["id"]: r for r in c.execute(
            f"SELECT id, rec_no, vendor, txn_date, total_cents, amount_cents, currency, kind FROM ledger_entries "
            f"WHERE id IN {db.in_clause(len(ids))}", ids)}
    for l in lines:
        l["entry"] = by_id.get(l["entry_id"])
    unmatched = [l for l in lines if l["status"] == "unmatched"]
    return {
        "statements": c.execute("SELECT id, name, imported_at, columns FROM statements ORDER BY id DESC").fetchall(),
        "unmatched": unmatched,
        "matched": [l for l in lines if l["status"] in ("matched", "missing")],
        "ignored": [l for l in lines if l["status"] == "ignored"],
        "no_charge": no_charge,
        "totals": {"unmatched_cents": sum(l["amount_cents"] for l in unmatched), "lines": len(lines),
                   "matched": sum(l["status"] in ("matched", "missing") for l in lines)},
        "period": [dates[0], dates[-1]] if dates else None,
    }


def delete_statement(sid, actor_name, c=None):
    c = c or db.conn()
    with db.tx(c):
        c.execute("DELETE FROM statements WHERE id=?", (sid,))
        audit.log(actor_name, "statement.delete", "statement", sid, {}, c)
    return {"ok": True}
