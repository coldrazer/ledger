"""Several receipts in one PDF (spec items 4, 33, 74). Suggest where one receipt ends and the next begins, then
split the line into one line per receipt without uploading anything again: every new line points at its own
pages of the same stored file.

Suggestions come from the text of each page (a page with its own date and total starts a new receipt) or,
for scans without text, from Gemini when it's set up; failing both, one receipt per page."""
import json
import re

from . import audit, db, gemini, jobs, ledger, pages, parsing, vault

_TOTAL = re.compile(r"\b(total|amount\s+due|balance\s+due|grand\s+total)\b", re.I)


def _page_texts(c, sha):
    f = vault.file_row(sha, c)
    if not f or f["mime"] != "application/pdf":
        return None
    return vault.pdf_page_texts(f["text"] or "")


def heuristic(texts: list[str]) -> list[list[int]]:
    """Group pages: a page that has a date and a total of its own starts a new receipt; pages without either
    continue the one before."""
    groups: list[list[int]] = []
    for i, t in enumerate(texts):
        has_date = bool(parsing.find_date(t or ""))
        has_total = bool(_TOTAL.search(t or "")) and parsing.text_total(t or "") is not None
        starts = has_date and has_total
        if not groups or (starts and any(_complete(texts[j]) for j in groups[-1])):
            groups.append([i])
        else:
            groups[-1].append(i)
    return groups


def _complete(t):
    return bool(_TOTAL.search(t or "")) and parsing.text_total(t or "") is not None


def suggest(eid, c=None) -> dict:
    c = c or db.conn()
    ledger._entry(c, eid)       # it exists, and this person may see it
    links = c.execute("SELECT file_sha, page_no FROM entry_page_links WHERE entry_id=? ORDER BY ord", (eid,)).fetchall()
    if len(links) < 2:
        return {"entry_id": eid, "pages": len(links), "groups": [[l["page_no"] for l in links]], "source": "single"}
    sha = links[0]["file_sha"]
    nums = [l["page_no"] for l in links]
    texts = _page_texts(c, sha) or []
    if texts and sum(1 for n in nums if n < len(texts) and (texts[n] or "").strip()) >= len(nums) * 0.6:
        local = heuristic([texts[n] if n < len(texts) else "" for n in nums])
        return {"entry_id": eid, "pages": len(nums), "groups": [[nums[i] for i in g] for g in local], "source": "text"}
    if gemini.configured(c):
        imgs = [pages.jpeg(sha, n, 110, c) for n in nums]
        found = gemini.find_receipts([i for i in imgs if i], db.get_setting("ai_model_read", c))
        groups = []
        seen = set()
        for g in found:
            idx = [nums[i] for i in g.get("pages", []) if 0 <= i < len(nums) and nums[i] not in seen]
            seen |= set(idx)
            if idx:
                groups.append(sorted(idx))
        rest = [n for n in nums if n not in seen]
        if rest:
            groups.append(rest)
        if groups:
            return {"entry_id": eid, "pages": len(nums), "groups": groups, "source": "ai"}
    return {"entry_id": eid, "pages": len(nums), "groups": [[n] for n in nums], "source": "pages"}


@jobs.register("split_detect", lane="fast", max_attempts=2)
def _detect_job(job):
    c = db.conn()
    eid = job["payload"]["entry_id"]
    s = suggest(eid, c)
    if len(s["groups"]) > 1 and not ledger.project_locked(c, ledger._entry(c, eid)["project_id"]):
        e = ledger._entry(c, eid)
        meta = json.loads(e["ai_meta"] or "{}") or {}
        meta["split_suggestion"] = s["groups"]
        meta["split_source"] = s["source"]
        with db.tx(c):
            c.execute("UPDATE ledger_entries SET ai_meta=? WHERE id=?", (json.dumps(meta), eid))
    return s


def split(eid, groups, actor_name, user_id=None, c=None):
    """Keep the first group of pages on this line and make a new line for each other group."""
    c = c or db.conn()
    e = ledger._entry(c, eid)
    ledger.check_unlocked(c, e["project_id"])
    links = c.execute("SELECT file_sha, page_no FROM entry_page_links WHERE entry_id=? ORDER BY ord", (eid,)).fetchall()
    have = [l["page_no"] for l in links]
    flat = [p for g in groups for p in g]
    if not groups or len(groups) < 2:
        raise ledger.LedgerError("Choose at least two groups of pages.")
    if sorted(flat) != sorted(have) or len(set(flat)) != len(flat):
        raise ledger.LedgerError("Every page has to be in exactly one group.")
    sha = links[0]["file_sha"]
    created = []
    with db.tx(c):
        c.execute("DELETE FROM entry_page_links WHERE entry_id=?", (eid,))
        for i, p in enumerate(groups[0]):
            c.execute("INSERT INTO entry_page_links(entry_id,ord,file_sha,page_no) VALUES(?,?,?,?)", (eid, i, sha, p))
        meta = json.loads(e["ai_meta"] or "{}") or {}
        meta.pop("split_suggestion", None)
        meta["receipt_count"] = 1
        c.execute("UPDATE ledger_entries SET ai_meta=?, ai_state='none', row_version=row_version+1, updated_at=? "
                  "WHERE id=?", (json.dumps(meta), db.now(), eid))
        for g in groups[1:]:
            rec = ledger._next_rec(c, e["project_id"]) if e["project_id"] else None
            nid = c.insert("ledger_entries", {
                "project_id": e["project_id"], "rec_no": rec, "kind": "receipt", "file_sha": sha,
                "currency": e["currency"], "category_key": e["category_key"], "source": e["source"],
                "source_ref": f"split:{eid}", "created_by": user_id, "created_at": db.now(), "updated_at": db.now()})
            for i, p in enumerate(g):
                c.execute("INSERT INTO entry_page_links(entry_id,ord,file_sha,page_no) VALUES(?,?,?,?)", (nid, i, sha, p))
            created.append(nid)
        audit.log(actor_name, "entry.split", "entry", eid, {"groups": groups, "new_entries": created}, c)
        for x in [eid, *created]:
            ledger.after_change(c, x)
    from . import ai
    if ai.configured(c):
        ai.queue_reads([eid, *created], c=c)
    return {"entry_id": eid, "created": created}
