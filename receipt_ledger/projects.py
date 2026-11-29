"""Projects: the container a packet is made from (spec items 2, 15, 36, 38, 43, 57, 58).

Draft -> Ready for Review -> Approved & Locked, with Returned and Paid as extra states. Submitting runs the
readiness gate, freezes every line into a numbered version (one snapshot row per line) and seals it; from
then on the database refuses edits until a reviewer returns it or the owner reopens it."""
import json
import secrets
from collections import defaultdict

from . import audit, db, ledger, money, visibility
from .ledger import Forbidden, LedgerError, Locked, NotFound, VersionConflict

EDITABLE = ("draft", "returned")
LABELS = {"draft": "Draft", "ready_for_review": "Ready for Review", "approved_locked": "Approved & Locked",
          "returned": "Returned", "paid": "Paid", "archived": "Archived"}
SNAP_FIELDS = ("id", "rec_no", "kind", "txn_date", "vendor", "currency", "total_cents", "amount_cents", "claim_cents",
               "fx_rate_micros", "fx_date", "fx_source", "subtotal_cents", "tax_cents", "tip_cents", "fee_cents",
               "category_key", "work_tag", "purpose", "attendees", "justification", "missing_reason", "miles_milli",
               "rate_micros", "days_milli", "location", "origin", "destination", "file_sha", "payment_method",
               "card_last4", "invoice_no", "line_hash")


def _project(c, pid):
    r = c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not r or not visibility.project_ok(r):
        raise NotFound(f"Project {pid} not found")
    return r


def _mode(c):
    return db.get_setting("mode", c)


def create_project(title, actor_name, client_name=None, purpose=None, base_currency=None, submitter_id=None,
                   reviewer_id=None, c=None):
    c = c or db.conn()
    title = (title or "").strip()
    if not title:
        raise LedgerError("Give the project a name.")
    cur = (base_currency or ledger.home_currency(c)).upper()[:3]
    with db.tx(c):
        pid = c.insert("projects", {"title": title[:120], "client_name": (client_name or "").strip()[:120] or None,
                                    "purpose": purpose, "base_currency": cur, "status": "draft",
                                    "submitter_id": submitter_id, "reviewer_id": reviewer_id,
                                    "email_token": secrets.token_hex(10), "created_at": db.now(), "updated_at": db.now()})
        audit.log(actor_name, "project.create", "project", pid, {"title": title, "client_name": client_name,
                                                                 "purpose": purpose, "base_currency": cur}, c)
    return get_project(pid, c)


def update_project(pid, fields, actor_name, expect_version=None, c=None):
    c = c or db.conn()
    p = _project(c, pid)
    if expect_version is not None and int(expect_version) != int(p["row_version"]):
        raise VersionConflict("This project changed since you opened it.", detail=get_project(pid, c))
    allowed = {"title", "purpose", "client_name", "reviewer_id", "submitter_id", "base_currency"}
    upd = {k: v for k, v in fields.items() if k in allowed}
    if "base_currency" in upd:
        upd["base_currency"] = (upd["base_currency"] or "").upper()[:3] or p["base_currency"]
    if "title" in upd and not (upd["title"] or "").strip():
        raise LedgerError("Give the project a name.")
    if not upd:
        return get_project(pid, c)
    if p["status"] in ledger.LOCKED and set(upd) - {"reviewer_id"}:
        raise Locked("A project in review or locked can't be changed. Return it first.")
    if "base_currency" in upd and upd["base_currency"] != p["base_currency"] and \
            c.execute("SELECT 1 FROM ledger_entries WHERE project_id=? AND deleted_at IS NULL", (pid,)).fetchone():
        raise LedgerError("Change the currency before adding lines; existing lines were converted to the old one.")
    changes = {k: [p.get(k), v] for k, v in upd.items() if p.get(k) != v}
    if not changes:
        return get_project(pid, c)
    with db.tx(c):
        c.execute(f"UPDATE projects SET {','.join(k + '=?' for k in upd)}, updated_at=?, row_version=row_version+1 "
                  f"WHERE id=?", [*upd.values(), db.now(), pid])
        audit.log(actor_name, "project.update", "project", pid, changes, c)
    return get_project(pid, c)


def set_active(pid, c=None):
    c = c or db.conn()
    if pid:
        _project(c, pid)
    with db.tx(c):
        db.set_setting("active_project_id", int(pid) if pid else None, c)


# ---------------------------------------------------------------- lines of a project
def lines_for(pid, c=None):
    """(lines that count, every line). Lines confirmed or detected as duplicates don't count."""
    items = ledger.list_entries(project=pid, sort="rec", c=c)
    return [i for i in items if i["status"] != "dup"], items


def voids(c, p, items) -> list[dict]:
    """REC numbers handed out in this project that no counting line holds (deleted or moved out)."""
    held = {i["rec_no"] for i in items}
    out = []
    deleted = {r["rec_no"]: r for r in c.execute("SELECT id, rec_no, vendor FROM ledger_entries WHERE project_id=? "
                                                 "AND deleted_at IS NOT NULL AND rec_no IS NOT NULL", (p["id"],))}
    for n in range(1, int(p["rec_seq"] or 0) + 1):
        if n in held:
            continue
        d = deleted.get(n)
        out.append({"rec_no": n, "rec": ledger.rec_code(n, c), "reason": "deleted" if d else "moved to another project",
                    "entry_id": d["id"] if d else None, "vendor": d["vendor"] if d else None})
    return out


def readiness(pid, c=None, lines=None, items=None):
    """The pre-export gate (spec item 36): what stops this project going to review, and what's merely worth a look."""
    c = c or db.conn()
    if lines is None:
        lines, items = lines_for(pid, c)
    business = _mode(c) == "business"
    blockers, warnings = [], []
    if not lines:
        blockers.append({"code": "empty", "hard": True, "message": "The project has no lines yet."})
    for i in items:
        name = f"{i['rec'] or ''} {i['vendor'] or 'Line'}".strip()
        if i["status"] == "review":
            hard = any(r.startswith(ledger.HARD_REASONS) for r in i["reasons"])
            blockers.append({"code": "review", "hard": hard, "entry_id": i["id"], "rec": i["rec"],
                             "message": f"{name}: {', '.join(i['reasons'])}"})
        elif i["status"] == "policy":
            blockers.append({"code": "policy", "hard": business, "entry_id": i["id"], "rec": i["rec"],
                             "message": f"{name}: {'; '.join(p['label'] for p in i['policy'])} — add a justification"})
        if i["status"] != "dup" and i["verification_status"] != "verified":
            blockers.append({"code": "unverified", "hard": business, "entry_id": i["id"], "rec": i["rec"],
                             "message": f"{name}: not verified yet"})
        if i["status"] == "dup":
            warnings.append({"code": "duplicate", "entry_id": i["id"], "rec": i["rec"],
                             "message": f"{name} is a duplicate and is left out of the total"})
        elif i["category_key"] == "unsorted" and not i["allocations"]:
            warnings.append({"code": "unsorted", "entry_id": i["id"], "rec": i["rec"],
                             "message": f"{name} is still in Unsorted"})
    unverified = sum(1 for b in blockers if b["code"] == "unverified")
    return {"ready": not blockers, "can_force": bool(blockers) and not any(b["hard"] for b in blockers),
            "blockers": blockers, "warnings": warnings, "unverified": unverified,
            "lines": len(lines), "total_cents": sum(l["claim_cents"] for l in lines)}


def snapshot(lines):
    snap = []
    for l in lines:
        s = {k: l.get(k) for k in SNAP_FIELDS}
        s["rec"] = l.get("rec")
        s["allocations"] = [{k: a[k] for k in ("allocation_type", "category_key", "work_tag", "amount_cents")}
                            for a in l.get("allocations", [])]
        snap.append(s)
    snap.sort(key=lambda s: (s["rec_no"] or 10 ** 9, s["id"]))
    return snap


def diff(prev, cur):
    a = {x["id"]: x for x in prev or []}
    b = {x["id"]: x for x in cur or []}
    added = [b[i] for i in b if i not in a]
    removed = [a[i] for i in a if i not in b]
    changed = []
    for i in a.keys() & b.keys():
        ch = {k: [a[i].get(k), b[i].get(k)] for k in set(a[i]) | set(b[i]) if a[i].get(k) != b[i].get(k)}
        if ch:
            changed.append({"id": i, "rec": b[i].get("rec"), "vendor": b[i].get("vendor"), "changes": ch})
    return {"added": added, "removed": removed, "changed": changed}


def _users(c):
    return {u["id"]: u["name"] for u in c.execute("SELECT id, name FROM users")}


def list_projects(c=None, include_archived=True):
    c = c or db.conn()
    out = []
    entries, state = ledger.evaluate(c)
    per = defaultdict(list)
    for eid, e in entries.items():
        per[e["project_id"]].append((e, state[eid]))
    users = _users(c)
    for p in c.execute("SELECT * FROM projects ORDER BY CASE status WHEN 'archived' THEN 1 ELSE 0 END, id DESC"):
        if (p["status"] == "archived" and not include_archived) or not visibility.project_ok(p):
            continue
        rows = per.get(p["id"], [])
        live = [(e, s) for e, s in rows if s["status"] != "dup"]
        v = c.execute("SELECT version, seal, total_cents, decision FROM project_versions WHERE project_id=? "
                      "ORDER BY version DESC LIMIT 1", (p["id"],)).fetchone()
        paid = c.execute("SELECT coalesce(sum(amount_cents),0) AS s FROM payouts WHERE project_id=?",
                         (p["id"],)).fetchone()["s"]
        dates = sorted(e["txn_date"] for e, _ in live if e["txn_date"])
        out.append({**p, "status_label": LABELS[p["status"]], "total_cents": sum(s["claim_cents"] for _, s in live),
                    "count": len(live), "paid_cents": paid, "approved_total_cents": v["total_cents"] if v and
                    v["decision"] == "approved" else None,
                    "review": sum(s["status"] in ("review", "policy") for _, s in rows),
                    "unverified": sum(e["verification_status"] != "verified" for e, _ in live),
                    "period": [dates[0], dates[-1]] if dates else None, "version": v["version"] if v else 0,
                    "seal": v["seal"] if v else None, "submitter": users.get(p["submitter_id"]),
                    "reviewer": users.get(p["reviewer_id"])})
    return out


def get_project(pid, c=None):
    c = c or db.conn()
    p = _project(c, pid)
    lines, items = lines_for(pid, c)
    versions = c.execute("SELECT id,version,seal,audit_head,total_cents,entry_count,submitted_by,submitted_at,decision,"
                         "decided_by,decided_at,decision_note FROM project_versions WHERE project_id=? ORDER BY "
                         "version DESC", (pid,)).fetchall()
    payouts = c.execute("SELECT * FROM payouts WHERE project_id=? ORDER BY paid_on, id", (pid,)).fetchall()
    packets = c.execute("SELECT id, version, status, pdf_sha, zip_sha, pdf_pages, entry_count, total_cents, seal, error, "
                        "created_at, finished_at FROM packets WHERE project_id=? ORDER BY id DESC", (pid,)).fetchall()
    approved = next((v["total_cents"] for v in versions if v["decision"] == "approved"), None)
    paid = sum(x["amount_cents"] for x in payouts)
    total = sum(l["claim_cents"] for l in lines)
    dates = sorted(l["txn_date"] for l in lines if l["txn_date"])
    by_cat = defaultdict(int)
    for l in lines:
        if l["allocations"]:
            for a in l["allocations"]:
                if a["allocation_type"] == "business":
                    by_cat[a["category_key"]] += a["amount_cents"]
        elif l["reimbursable"]:
            by_cat[l["category_key"]] += l["amount_cents"]
    users = _users(c)
    for v in versions:
        v["submitted_by_name"] = users.get(v["submitted_by"])
        v["decided_by_name"] = users.get(v["decided_by"])
    return {
        **p, "status_label": LABELS[p["status"]], "locked": p["status"] in ledger.LOCKED,
        "submitter": users.get(p["submitter_id"]), "reviewer": users.get(p["reviewer_id"]),
        "total_cents": total, "paid_cents": paid, "approved_total_cents": approved,
        "balance_cents": (approved if approved is not None else total) - paid,
        "short_paid": bool(p["payment_complete"] and approved is not None and paid < approved),
        "lines": lines, "items": items, "versions": versions, "payouts": payouts, "packets": packets,
        "voids": voids(c, p, items), "period": [dates[0], dates[-1]] if dates else None,
        "by_category": {k: v for k, v in by_cat.items() if v},
        "seal": ledger.seal(snapshot(lines)) if lines else None,
        "readiness": readiness(pid, c, lines, items) if p["status"] in EDITABLE else None,
        "comments": c.execute("SELECT cm.*, u.name AS author FROM comments cm LEFT JOIN users u ON u.id=cm.user_id "
                              "WHERE cm.project_id=? ORDER BY cm.id", (pid,)).fetchall(),
    }


# ---------------------------------------------------------------- workflow
def submit_project(pid, user, actor_name, force=False, c=None):
    """Draft/Returned -> Ready for Review. Freezes a numbered, sealed version and queues the packet build."""
    c = c or db.conn()
    p = _project(c, pid)
    if p["status"] not in EDITABLE:
        raise LedgerError(f"Only draft or returned projects can be submitted (this one is {LABELS[p['status']]}).")
    if _mode(c) == "business" and user and user.get("role") == "reviewer" and p["submitter_id"] not in (None, user["id"]):
        raise Forbidden("Reviewers can't submit someone else's project.")
    lines, items = lines_for(pid, c)
    gate = readiness(pid, c, lines, items)
    if gate["blockers"] and not (force and gate["can_force"]):
        raise LedgerError("Fix these before sending for review.", detail=gate)
    snap = snapshot(lines)
    s = ledger.seal(snap)
    total = sum(x["claim_cents"] for x in snap)
    with db.tx(c):
        v = (c.execute("SELECT max(version) AS m FROM project_versions WHERE project_id=?", (pid,)).fetchone()["m"] or 0) + 1
        head = audit.log(actor_name, "project.submit", "project", pid,
                         {"version": v, "seal": s, "total_cents": total, "lines": len(snap), "forced": bool(gate["blockers"])}, c)
        c.insert("project_versions", {"project_id": pid, "version": v, "seal": s, "audit_head": head,
                                      "total_cents": total, "entry_count": len(snap), "snapshot": json.dumps(snap),
                                      "submitted_by": user and user["id"], "submitted_at": db.now()})
        for line in snap:
            c.execute("INSERT INTO packet_entry_snapshots(project_id,version,entry_id,rec_no,line_hash,snapshot) "
                      "VALUES(?,?,?,?,?,?)", (pid, v, line["id"], line["rec_no"], line["line_hash"], json.dumps(line)))
        c.execute("UPDATE projects SET status='ready_for_review', submitted_once=1, locked_at=?, locked_by=?, "
                  "submitter_id=coalesce(submitter_id,?), updated_at=?, row_version=row_version+1 WHERE id=?",
                  (db.now(), user and user["id"], user and user["id"], db.now(), pid))
    try:
        from . import jobs
        jobs.enqueue("packet", {"project_id": pid, "version": v}, project_id=pid, lane="fast",
                     idempotency_key=f"packet:{pid}:{v}")
    except Exception:
        pass  # the packet can also be built on demand
    return get_project(pid, c)


def _can_decide(c, p, user):
    if not user:
        raise Forbidden("Sign in to approve projects.")
    if _mode(c) == "personal":
        return
    if user.get("role") not in ("reviewer", "admin", "owner"):
        raise Forbidden("Only reviewers can approve or return projects.")
    if p["submitter_id"] == user["id"] and not (user.get("role") == "owner" and db.get_setting("allow_self_approval", c)):
        raise Forbidden("You can't approve your own project.")


def decide_project(pid, decision, user, actor_name, note=None, c=None):
    c = c or db.conn()
    if ledger.is_ai_actor(actor_name):
        raise Forbidden("AI can't approve or return projects.")
    p = _project(c, pid)
    if p["status"] != "ready_for_review":
        raise LedgerError("Only projects that are Ready for Review can be approved or returned.")
    _can_decide(c, p, user)
    if decision not in ("approved", "returned"):
        raise LedgerError("Decision must be approved or returned")
    if decision == "returned" and not (note or "").strip():
        raise LedgerError("Say why the project is being returned.")
    status = "approved_locked" if decision == "approved" else "returned"
    with db.tx(c):
        v = c.execute("SELECT id, version, total_cents FROM project_versions WHERE project_id=? ORDER BY version DESC "
                      "LIMIT 1", (pid,)).fetchone()
        c.execute("UPDATE project_versions SET decision=?, decided_by=?, decided_at=?, decision_note=? WHERE id=?",
                  (decision, user["id"], db.now(), note, v["id"]))
        c.execute("UPDATE projects SET status=?, reviewer_id=coalesce(reviewer_id,?), locked_at=CASE WHEN ?='returned' "
                  "THEN NULL ELSE locked_at END, updated_at=?, row_version=row_version+1 WHERE id=?",
                  (status, user["id"], decision, db.now(), pid))
        if decision == "approved":
            c.execute("UPDATE packets SET approved_by=? WHERE project_id=? AND version=?", (user["id"], pid, v["version"]))
        audit.log(actor_name, f"project.{decision}", "project", pid,
                  {"version": v["version"], "note": note, "total_cents": v["total_cents"]}, c)
    return get_project(pid, c)


def reopen_project(pid, user, actor_name, c=None):
    """Pull a project back out of review (personal mode, or the owner): it becomes Returned and editable; the
    next submission makes a new version, and the old one stays on record."""
    c = c or db.conn()
    p = _project(c, pid)
    if p["status"] not in ("ready_for_review", "approved_locked"):
        raise LedgerError("Only projects in review or approved can be reopened.")
    if _mode(c) == "business" and (not user or user.get("role") not in ("owner", "admin")):
        raise Forbidden("Only the owner can reopen a project. Ask the reviewer to return it instead.")
    if p["status"] == "approved_locked" and c.execute("SELECT 1 FROM payouts WHERE project_id=?", (pid,)).fetchone():
        raise LedgerError("Payments are recorded against this approval, so it can't be reopened.")
    with db.tx(c):
        c.execute("UPDATE projects SET status='returned', locked_at=NULL, updated_at=?, row_version=row_version+1 "
                  "WHERE id=?", (db.now(), pid))
        audit.log(actor_name, "project.reopen", "project", pid, {"from": p["status"]}, c)
    return get_project(pid, c)


def _can_pay(c, p, user):
    """Money in and out is a reviewer's job in business mode, and never on your own project."""
    if _mode(c) == "personal":
        return
    if not user:
        raise Forbidden("Sign in to record payments.")
    if user.get("role") not in ("reviewer", "admin", "owner"):
        raise Forbidden("Only reviewers, admins and owners record payments.")
    if p["submitter_id"] == user["id"] and not (user.get("role") == "owner" and db.get_setting("allow_self_approval", c)):
        raise Forbidden("Someone else records payments on your own project.")


def record_payout(pid, amount, actor_name, paid_on=None, reference=None, note=None, c=None, user=None):
    c = c or db.conn()
    p = _project(c, pid)
    _can_pay(c, p, user)
    if p["status"] not in ("approved_locked", "paid"):
        raise LedgerError("Record payments once the project is approved.")
    try:
        cents = amount if isinstance(amount, int) else money.to_cents(amount)
    except money.MoneyError as e:
        raise LedgerError(str(e)) from e
    if not cents or cents <= 0:
        raise LedgerError("Enter the amount you were paid.")
    paid_on = ledger.valid_date(paid_on) or db.today()
    with db.tx(c):
        c.insert("payouts", {"project_id": pid, "amount_cents": cents, "paid_on": paid_on, "reference": reference,
                             "note": note, "created_at": db.now()})
        audit.log(actor_name, "project.payout", "project", pid,
                  {"amount_cents": cents, "paid_on": paid_on, "reference": reference}, c)
    got = get_project(pid, c)
    if got["approved_total_cents"] is not None and got["paid_cents"] >= got["approved_total_cents"]:
        with db.tx(c):
            c.execute("UPDATE projects SET status='paid', payment_complete=1, updated_at=?, row_version=row_version+1 "
                      "WHERE id=?", (db.now(), pid))
        got = get_project(pid, c)
    return got


def complete_payment(pid, actor_name, c=None, user=None):
    """Close the project as paid even if less arrived than approved; the shortfall stays flagged."""
    c = c or db.conn()
    p = _project(c, pid)
    _can_pay(c, p, user)
    if p["status"] not in ("approved_locked", "paid"):
        raise LedgerError("Only approved projects can be marked paid.")
    with db.tx(c):
        c.execute("UPDATE projects SET status='paid', payment_complete=1, updated_at=?, row_version=row_version+1 "
                  "WHERE id=?", (db.now(), pid))
        audit.log(actor_name, "project.paid", "project", pid, {}, c)
    return get_project(pid, c)


def archive_project(pid, actor_name, c=None):
    c = c or db.conn()
    p = _project(c, pid)
    if p["status"] == "ready_for_review":
        raise LedgerError("A project in review can't be archived. Approve or return it first.")
    with db.tx(c):
        c.execute("UPDATE projects SET status='archived', updated_at=?, row_version=row_version+1 WHERE id=?",
                  (db.now(), pid))
        audit.log(actor_name, "project.archive", "project", pid, {"from": p["status"]}, c)
        if db.get_setting("active_project_id", c) == pid:
            db.set_setting("active_project_id", None, c)
    return get_project(pid, c)


def unarchive_project(pid, actor_name, c=None):
    c = c or db.conn()
    p = _project(c, pid)
    if p["status"] != "archived":
        return get_project(pid, c)
    paid = c.execute("SELECT 1 FROM payouts WHERE project_id=?", (pid,)).fetchone()
    approved = c.execute("SELECT 1 FROM project_versions WHERE project_id=? AND decision='approved'", (pid,)).fetchone()
    status = "paid" if paid else "approved_locked" if approved else "returned" if p["submitted_once"] else "draft"
    with db.tx(c):
        c.execute("UPDATE projects SET status=?, updated_at=?, row_version=row_version+1 WHERE id=?",
                  (status, db.now(), pid))
        audit.log(actor_name, "project.unarchive", "project", pid, {"to": status}, c)
    return get_project(pid, c)


def signer_proof(pid, version, c=None):
    """Retention proof for one sealed version (#4): signer, seal, line hashes, originals."""
    c = c or db.conn()
    v = version_snapshot(pid, version, c=c)
    snap = v["snapshot"] if isinstance(v["snapshot"], list) else json.loads(v["snapshot"])
    orig = {r["entry_id"]: r["file_sha"] for r in c.execute(
        "SELECT s.entry_id AS entry_id, e.file_sha AS file_sha FROM packet_entry_snapshots s "
        "LEFT JOIN ledger_entries e ON e.id=s.entry_id WHERE s.project_id=? AND s.version=?", (pid, version))}
    by_id = {r["id"]: r for r in c.execute("SELECT id, name FROM users WHERE id IN (?, ?)",
                                            (v["submitted_by"], v["decided_by"])) if r["id"] is not None}
    return {"project_id": pid, "version": version, "seal": v["seal"], "audit_head": v["audit_head"],
            "total_cents": v["total_cents"], "entry_count": v["entry_count"],
            "submitted_by": v["submitted_by"], "submitted_by_name": (by_id.get(v["submitted_by"]) or {}).get("name"),
            "submitted_at": v["submitted_at"], "decided_by": v["decided_by"],
            "decided_by_name": (by_id.get(v["decided_by"]) or {}).get("name"),
            "decided_at": v["decided_at"], "decision": v.get("decision"),
            "lines": [{"entry_id": x.get("entry_id"), "rec_no": x.get("rec_no"),
                       "line_hash": x.get("line_hash"), "file_sha": orig.get(x.get("entry_id"))} for x in snap]}


def version_snapshot(pid, version, c=None):
    c = c or db.conn()
    r = c.execute("SELECT * FROM project_versions WHERE project_id=? AND version=?", (pid, version)).fetchone()
    if not r:
        raise NotFound("No such version")
    return r | {"snapshot": json.loads(r["snapshot"])}


def version_diff(pid, version, c=None):
    c = c or db.conn()
    vs = {v["version"]: json.loads(v["snapshot"]) for v in
          c.execute("SELECT version, snapshot FROM project_versions WHERE project_id=?", (pid,))}
    if version not in vs:
        raise NotFound("No such version")
    return diff(vs.get(version - 1, []), vs[version])


def add_comment(pid, body, user, actor_name, entry_id=None, c=None):
    c = c or db.conn()
    body = (body or "").strip()
    if not body:
        raise LedgerError("Write something first.")
    _project(c, pid)
    with db.tx(c):
        cid = c.insert("comments", {"project_id": pid, "entry_id": entry_id, "user_id": user and user["id"],
                                    "body": body[:4000], "created_at": db.now()})
        audit.log(actor_name, "comment.add", "project", pid, {"entry_id": entry_id, "body": body[:200]}, c)
    return {"id": cid}


def resolve_comment(comment_id, actor_name, c=None):
    c = c or db.conn()
    with db.tx(c):
        c.execute("UPDATE comments SET resolved=1 WHERE id=?", (comment_id,))
        audit.log(actor_name, "comment.resolve", "comment", comment_id, {}, c)
    return {"ok": True}
