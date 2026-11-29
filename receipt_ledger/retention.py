"""Retention (spec item 85). Discarded receipts don't live forever: lines deleted longer ago than the setting
are removed with their original files — but never anything a submitted version, a packet or another line still
points at. Gemini's raw answers are trimmed after a while (the fields read from them stay), finished jobs and
expired sessions are cleared. Run `rl retention` to see what would go, `rl retention --apply` to do it."""
from datetime import datetime, timedelta, timezone

from . import audit, db, jobs, storage


def _cutoff(days):
    return (datetime.now(timezone.utc) - timedelta(days=int(days))).replace(microsecond=0).isoformat()


def plan(c=None) -> dict:
    c = c or db.conn()
    cut = _cutoff(db.get_setting("retention_deleted_days", c) or 90)
    gone = c.execute("SELECT e.id, e.file_sha, e.display_sha FROM ledger_entries e WHERE e.deleted_at IS NOT NULL AND "
                     "e.deleted_at<? AND NOT EXISTS (SELECT 1 FROM packet_entry_snapshots s WHERE s.entry_id=e.id) AND "
                     "(e.project_id IS NULL OR (SELECT status FROM projects p WHERE p.id=e.project_id) IN "
                     "('draft','returned'))", (cut,)).fetchall()
    ids = {g["id"] for g in gone}
    files = set()
    keep = {db.get_setting("packet_logo_sha", c)}
    for g in gone:
        for sha in (g["file_sha"], g["display_sha"]):
            if not sha or sha in keep:
                continue
            still = c.execute("SELECT 1 FROM ledger_entries WHERE (file_sha=? OR display_sha=?) AND id NOT IN "
                              f"{db.in_clause(len(ids))} LIMIT 1", (sha, sha, *ids)).fetchone()
            snap = c.execute("SELECT 1 FROM packet_entry_snapshots WHERE line_hash=? LIMIT 1", (sha,)).fetchone()
            if not still and not snap:
                files.add(sha)
    raw_cut = _cutoff(db.get_setting("retention_raw_days", c) or 365)
    raw = c.execute("SELECT count(*) AS n FROM extractions WHERE created_at<? AND raw_json<>'{}'", (raw_cut,)).fetchone()["n"]
    return {"entries": sorted(ids), "files": sorted(files), "raw_extractions": raw}


def apply(actor="retention", c=None) -> dict:
    c = c or db.conn()
    p = plan(c)
    st = storage.get()
    with db.tx(c):
        for eid in p["entries"]:
            c.execute("DELETE FROM duplicate_flags WHERE entry_id=? OR other_id=?", (eid, eid))
            c.execute("UPDATE statement_lines SET entry_id=NULL WHERE entry_id=?", (eid,))
            c.execute("UPDATE extractions SET entry_id=NULL WHERE entry_id=?", (eid,))
            c.execute("DELETE FROM ledger_entries WHERE id=?", (eid,))
            if not c.pg:
                c.execute("DELETE FROM entry_fts WHERE rowid=?", (eid,))
        keys = []
        for sha in p["files"]:
            r = c.execute("SELECT storage_key FROM source_files WHERE sha256=?", (sha,)).fetchone()
            if r:
                keys.append(r["storage_key"])
            c.execute("DELETE FROM document_pages WHERE file_sha=?", (sha,))
            c.execute("DELETE FROM source_files WHERE sha256=?", (sha,))
        c.execute("UPDATE extractions SET raw_json='{}' WHERE created_at<?",
                  (_cutoff(db.get_setting("retention_raw_days", c) or 365),))
        c.execute("DELETE FROM sessions WHERE expires_at<?", (db.now(),))
        c.execute("DELETE FROM idempotency_keys WHERE created_at<?", (_cutoff(2),))
        audit.log(actor, "retention.apply", "settings", None,
                  {"entries": len(p["entries"]), "files": len(p["files"]), "raw": p["raw_extractions"]}, c)
    for k in keys:
        try:
            st.delete(k)
        except Exception:
            pass
    p["jobs_purged"] = jobs.purge(int(db.get_setting("retention_jobs_days", c) or 30), c)
    return p


@jobs.register("retention", lane="bulk", max_attempts=2)
def _retention_job(job):
    return apply()
