"""Who can see which projects and lines.

In business mode with the `team_visibility` setting at "own" (the default), a submitter sees only the projects
they submit and the inbox lines they added. Reviewers, admins and owners see everything. Personal mode has one
person, so nothing is hidden.

The rule is applied where rows are loaded (ledger._entry, the _project loaders, the list functions), so every
endpoint and AI tool that goes through them gets it. A hidden row answers "not found", so ids can't be probed.
Background jobs run without a viewer and see everything.
"""
import contextvars

from . import db

viewer: contextvars.ContextVar[dict | None] = contextvars.ContextVar("rl_viewer", default=None)


def set_viewer(user, c=None):
    """Call once per request with the signed-in person."""
    viewer.set(user if user and scoped(user, c) else None)


def scoped(user, c=None) -> bool:
    if not user or user.get("role") != "submitter":
        return False
    c = c or db.conn()
    return db.get_setting("mode", c) == "business" and (db.get_setting("team_visibility", c) or "own") == "own"


def _uid():
    v = viewer.get()
    return v["id"] if v else None


def project_ok(p) -> bool:
    uid = _uid()
    return uid is None or (p is not None and p["submitter_id"] == uid)


def entry_ok(e, c=None) -> bool:
    uid = _uid()
    if uid is None:
        return True
    if e["project_id"] is None:
        return e["created_by"] == uid
    c = c or db.conn()
    p = c.execute("SELECT submitter_id FROM projects WHERE id=?", (e["project_id"],)).fetchone()
    return bool(p) and p["submitter_id"] == uid


def visible_project_ids(c):
    """None when nothing is hidden, else the set of project ids this viewer may see."""
    uid = _uid()
    if uid is None:
        return None
    return {r["id"] for r in c.execute("SELECT id FROM projects WHERE submitter_id=?", (uid,))}


def filter_entries(es, c):
    uid = _uid()
    if uid is None:
        return es
    mine = visible_project_ids(c)
    return [e for e in es if (e["project_id"] in mine) or (e["project_id"] is None and e["created_by"] == uid)]


def file_ok(sha, c) -> bool:
    if _uid() is None:
        return True
    rows = c.execute("SELECT DISTINCT e.* FROM ledger_entries e LEFT JOIN entry_page_links l ON l.entry_id=e.id "
                     "WHERE e.file_sha=? OR e.display_sha=? OR l.file_sha=?", (sha, sha, sha)).fetchall()
    return any(entry_ok(e, c) for e in rows)
