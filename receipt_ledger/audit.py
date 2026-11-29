"""Append-only, hash-chained history (spec item 56). Each event's hash covers the previous hash, so editing or
deleting past history breaks the chain from that point; on top of that the database refuses UPDATE and
DELETE on the table. Each organization has its own chain."""
import hashlib
import json

from . import db

GENESIS = "0" * 64
ALIASES = {"entry": ("entry", "receipt"), "project": ("project", "claim")}  # names used before v2


def _digest(prev, ts, actor, action, entity, entity_id, data_json):
    payload = json.dumps([ts, actor, action, entity, entity_id, data_json], separators=(",", ":"))
    return hashlib.sha256((prev + payload).encode()).hexdigest()


def log(actor, action, entity=None, entity_id=None, data=None, c=None):
    c = c or db.conn()
    with db.tx(c):
        if c.pg:  # one writer per organization's chain at a time
            c.execute("SELECT id FROM organizations WHERE id=? FOR UPDATE", (db.current_org.get(),))
        r = c.execute("SELECT hash FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
        prev = r["hash"] if r else GENESIS
        ts = db.now()
        data_json = json.dumps(data or {}, sort_keys=True, default=str, separators=(",", ":"))
        h = _digest(prev, ts, actor, action, entity, entity_id, data_json)
        c.execute("INSERT INTO audit_events(ts,actor,action,entity,entity_id,data,prev_hash,hash,correlation_id) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", (ts, actor, action, entity, entity_id, data_json, prev, h,
                                                db.correlation.get()))
    return h


def export_csv(limit=5000, c=None) -> str:
    """Audit export (#8): actor, action, entity, hash chain heads as CSV."""
    import csv
    import io
    c = c or db.conn()
    body = io.StringIO()
    w = csv.writer(body)
    w.writerow(["id", "ts", "actor", "action", "entity", "entity_id", "data", "hash", "correlation_id"])
    for r in c.execute("SELECT id,ts,actor,action,entity,entity_id,data,hash,correlation_id FROM audit_events "
                       "ORDER BY id DESC LIMIT ?", (int(limit),)):
        w.writerow([r["id"], r["ts"], r["actor"], r["action"], r["entity"], r["entity_id"],
                    r["data"], r["hash"][:16], r["correlation_id"]])
    return body.getvalue()


def head(c=None):
    r = (c or db.conn()).execute("SELECT hash FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
    return r["hash"] if r else GENESIS


def verify(c=None):
    """Recompute the whole chain. Returns ok, number of entries and the first broken entry id."""
    c = c or db.conn()
    prev, n = GENESIS, 0
    for r in c.execute("SELECT * FROM audit_events ORDER BY id"):
        n += 1
        if r["prev_hash"] != prev or _digest(prev, r["ts"], r["actor"], r["action"], r["entity"],
                                             r["entity_id"], r["data"]) != r["hash"]:
            return {"ok": False, "entries": n, "broken_at": r["id"]}
        prev = r["hash"]
    return {"ok": True, "entries": n, "head": prev, "broken_at": None}


def history(entity, entity_id, limit=200, c=None):
    c = c or db.conn()
    names = ALIASES.get(entity, (entity,))
    out = []
    for r in c.execute(f"SELECT id,ts,actor,action,data,hash,correlation_id FROM audit_events WHERE entity IN "
                       f"{db.in_clause(len(names))} AND entity_id=? ORDER BY id DESC LIMIT ?",
                       (*names, entity_id, limit)):
        r["data"] = json.loads(r["data"] or "{}")
        out.append(r)
    return out


def changes_for_entries(ids, c=None):
    """Field changes for a set of lines, oldest first (the packet's change history page)."""
    ids = list(ids)
    if not ids:
        return []
    c = c or db.conn()
    out = []
    for r in c.execute(f"SELECT id,ts,actor,action,entity_id,data FROM audit_events WHERE entity IN ('entry','receipt') "
                       f"AND entity_id IN {db.in_clause(len(ids))} AND action IN ('entry.update','entry.delete',"
                       f"'entry.restore','entry.allocations','receipt.update','receipt.delete','receipt.restore',"
                       f"'receipt.splits') ORDER BY id", ids):
        r["data"] = json.loads(r["data"] or "{}")
        out.append(r)
    return out
