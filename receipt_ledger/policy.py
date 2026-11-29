"""Expense policy rules, in cents. A violation stays open until the line carries a written justification."""
from collections import defaultdict

from . import db

KINDS = {
    "cap_item": "Most per receipt in a folder",
    "cap_day": "Most per day in a folder",
    "cap_night": "Most per night (lodging)",
    "receipt_required_over": "Receipt required above",
    "tip_max_pct": "Largest tip, percent",
    "require_purpose": "Business purpose required",
    "require_attendees": "Attendees required",
    "banned_keyword": "Not reimbursable (keywords)",
}

PRESETS = {
    "personal": [],
    "business": [
        {"kind": "cap_day", "category_key": "meals", "amount_cents": 7500, "label": "Meals up to $75 a day"},
        {"kind": "cap_night", "category_key": "lodging", "amount_cents": 25000, "label": "Lodging up to $250 a night"},
        {"kind": "receipt_required_over", "amount_cents": 2500, "label": "Receipt required over $25"},
        {"kind": "tip_max_pct", "value": "20", "label": "Tips up to 20%"},
        {"kind": "require_purpose", "category_key": "client", "label": "Client entertainment needs a business purpose"},
        {"kind": "require_attendees", "category_key": "client", "label": "Client entertainment needs attendees"},
        {"kind": "banned_keyword", "value": "alcohol|liquor|wine shop|spirits", "label": "Alcohol isn't reimbursable"},
    ],
}


def list_policies(c=None, enabled_only=False):
    c = c or db.conn()
    q = "SELECT * FROM policies" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY id"
    return c.execute(q).fetchall()


def replace_policies(items, c=None):
    from .money import to_cents
    c = c or db.conn()
    with db.tx(c):
        c.execute("DELETE FROM policies")
        for p in items:
            if p.get("kind") not in KINDS:
                continue
            cents = p.get("amount_cents")
            if cents is None and p.get("amount") not in (None, ""):
                cents = to_cents(p["amount"])
            value = p.get("value")
            if p["kind"] == "tip_max_pct" and value in (None, "") and p.get("amount") not in (None, ""):
                value = str(p["amount"])
            c.execute("INSERT INTO policies(kind,category_key,amount_cents,value,label,enabled) VALUES(?,?,?,?,?,?)",
                      (p["kind"], p.get("category_key") or p.get("category") or None,
                       int(cents) if cents is not None else None, str(value) if value not in (None, "") else None,
                       p.get("label") or KINDS[p["kind"]], int(bool(p.get("enabled", 1)))))
    return list_policies(c)


def evaluate(entries, policies):
    """entries: shaped lines with allocations (category -> cents). Returns {entry_id: [violations]}."""
    out = defaultdict(list)
    if not policies:
        return out
    day_totals = defaultdict(int)
    for e in entries:
        for cat, amt in e["alloc"].items():
            day_totals[(e["txn_date"], cat)] += amt
    for p in policies:
        k, cat, amt = p["kind"], p.get("category_key"), p.get("amount_cents")
        label = p.get("label") or KINDS.get(k, k)
        for e in entries:
            alloc = e["alloc"]
            in_cat = (cat is None) or (cat in alloc)
            whole = e["reimbursable_cents"]
            v = None
            if k == "cap_item" and in_cat and amt is not None:
                spent = alloc.get(cat, whole) if cat else whole
                if spent > amt:
                    v = {"over_by_cents": spent - amt}
            elif k == "cap_night" and in_cat and amt is not None:
                nights = max(1, (e.get("days_milli") or 1000) // 1000)
                spent = alloc.get(cat, whole) if cat else whole
                if spent > amt * nights:
                    v = {"over_by_cents": spent - amt * nights}
            elif k == "cap_day" and amt is not None and e["txn_date"] and in_cat:
                tot = day_totals[(e["txn_date"], cat)] if cat else sum(
                    t for (d, _), t in day_totals.items() if d == e["txn_date"])
                if tot > amt:
                    v = {"over_by_cents": tot - amt, "day_total_cents": tot}
            elif k == "receipt_required_over" and amt is not None and e["kind"] == "missing" and whole > amt:
                v = {"over_by_cents": whole - amt}
            elif k == "tip_max_pct" and p.get("value") and e.get("tip_cents"):
                base = (e.get("total_cents") or 0) - e["tip_cents"]
                pct = e["tip_cents"] * 100 / base if base > 0 else 0
                if base > 0 and pct > float(p["value"]) + 0.05:
                    v = {"tip_pct": round(pct, 1)}
            elif k == "require_purpose" and in_cat and e["kind"] != "mileage" and not (e.get("purpose") or "").strip():
                v = {}
            elif k == "require_attendees" and in_cat and not (e.get("attendees") or "").strip():
                v = {}
            elif k == "banned_keyword" and p.get("value"):
                hay = " ".join(str(e.get(f) or "") for f in ("vendor", "note", "ai_items")).lower()
                hit = next((w.strip() for w in p["value"].split("|") if w.strip() and w.strip().lower() in hay), None)
                if hit:
                    v = {"keyword": hit}
            if v is not None:
                out[e["id"]].append({"policy_id": p["id"], "kind": k, "label": label, **v})
    return out
