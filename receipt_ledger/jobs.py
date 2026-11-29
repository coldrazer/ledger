"""Background jobs (spec items 66, 67, 100). Work that can be slow or fail — reading a receipt with Gemini,
rendering pages, building a packet, backups — goes into the jobs table and is done by worker threads in two
lanes: `fast` for things a person is waiting on, `bulk` for batches and housekeeping, so a 300-file import
never holds up the receipt someone just dropped in.

A failed job is retried with exponential backoff and jitter; after its last attempt it is `dead` and waits in
the dead-letter list until someone replays it. Workers can be paused, resumed and drained. A job left
`running` by a crash is picked up again on the next start."""
import json
import os
import random
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db, events, telemetry

HANDLERS: dict = {}
LANES = ("fast", "bulk")
STALE_AFTER = timedelta(minutes=10)
_wake = {lane: threading.Event() for lane in LANES}
_workers: list = []
_stop = threading.Event()


class Defer(Exception):
    """Put the job back without counting an attempt (a daily cap, a missing prerequisite)."""

    def __init__(self, reason, seconds=3600):
        super().__init__(reason)
        self.seconds = seconds


class Permanent(Exception):
    """Fail now; retrying can't help (bad input, missing file)."""


def register(kind, lane="fast", max_attempts=5):
    def deco(fn):
        HANDLERS[kind] = {"fn": fn, "lane": lane, "max_attempts": max_attempts}
        return fn
    return deco


def _ts(dt=None):
    return (dt or datetime.now(timezone.utc)).replace(microsecond=0).isoformat()


def enqueue(kind, payload=None, *, entry_id=None, project_id=None, lane=None, priority=5, idempotency_key=None,
            max_attempts=None, delay=0, c=None) -> int:
    """Queue a job for the current organization. With an idempotency key, asking twice queues it once."""
    c = c or db.conn()
    h = HANDLERS.get(kind, {})
    org = db.current_org.get()
    if idempotency_key:
        ex = c.execute("SELECT id, status FROM jobs WHERE org_id=? AND idempotency_key=?", (org, idempotency_key)).fetchone()
        if ex:
            return ex["id"]
    lane = lane or h.get("lane") or "fast"
    with db.tx(c):
        jid = c.insert("jobs", {"org_id": org, "kind": kind, "lane": lane, "status": "queued", "priority": priority,
                                "payload": json.dumps(payload or {}), "entry_id": entry_id, "project_id": project_id,
                                "max_attempts": max_attempts or h.get("max_attempts") or 5,
                                "run_after": _ts(datetime.now(timezone.utc) + timedelta(seconds=delay)),
                                "correlation_id": db.correlation.get(), "idempotency_key": idempotency_key,
                                "created_at": _ts()})
    events.publish(org, "job", {"id": jid, "kind": kind, "status": "queued", "entry_id": entry_id,
                                "project_id": project_id})
    _wake[lane].set()
    return jid


def backoff(attempt: int) -> float:
    """Seconds before retry n: 2, 4, 8, 16 … capped at 10 minutes, with ±30% jitter so retries don't stampede."""
    base = min(600, 2 ** max(1, attempt))
    return base * random.uniform(0.7, 1.3)


# ---------------------------------------------------------------- controls
# Each organization pauses and resumes its own share of the queue (Settings → Jobs); that is stored on its
# organizations row, which the claim below checks. An operator can also stop a lane for everybody
# (`rl jobs pause --all`), stored in meta, which in PostgreSQL only the schema owner can write.
def _meta(c, key, default=None):
    r = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(r["value"]) if r else default


def _set_meta(c, key, value):
    try:
        with db.tx(c):
            c.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))
    except Exception as e:
        if db.is_privilege_error(e):
            raise PermissionError("Pausing for every organization needs the schema owner's database connection "
                                  "(run the command in the migrate task).") from e
        raise


def paused_everywhere(c=None) -> list:
    return _meta(c or db.conn(), "queue_paused", []) or []


def _org_paused(c) -> list:
    r = c.execute("SELECT queue_paused FROM organizations WHERE id=?", (db.current_org.get(),)).fetchone()
    try:
        return json.loads(r["queue_paused"] or "[]") if r else []
    except ValueError:
        return []


def _set_org_paused(c, lanes):
    with db.tx(c):
        c.execute("UPDATE organizations SET queue_paused=? WHERE id=?", (json.dumps(sorted(lanes)), db.current_org.get()))


def paused(c=None) -> list:
    c = c or db.conn()
    return sorted(set(_org_paused(c)) | set(paused_everywhere(c)))


def pause(lanes=LANES, c=None, everywhere=False):
    c = c or db.conn()
    if everywhere:
        _set_meta(c, "queue_paused", sorted(set(paused_everywhere(c)) | set(lanes)))
    else:
        _set_org_paused(c, set(_org_paused(c)) | set(lanes))


def resume(lanes=LANES, c=None, everywhere=False):
    c = c or db.conn()
    if everywhere:
        _set_meta(c, "queue_paused", sorted(set(paused_everywhere(c)) - set(lanes)))
    else:
        _set_org_paused(c, set(_org_paused(c)) - set(lanes))
    for lane in lanes:
        _wake[lane].set()


# ---------------------------------------------------------------- claiming and running
def _claim(c, lane, worker, org=None):
    """The next due job in a lane, skipping organizations that paused it (and, for a drain, other organizations)."""
    now = _ts()
    where = ("status='queued' AND lane=? AND run_after<=? AND org_id NOT IN "
             "(SELECT id FROM organizations WHERE queue_paused LIKE ?)")
    args = [lane, now, f'%"{lane}"%']
    if org is not None:
        where += " AND org_id=?"
        args.append(org)
    if c.pg:
        return c.execute("UPDATE jobs SET status='running', attempts=attempts+1, locked_by=?, locked_at=?, "
                         f"started_at=coalesce(started_at, ?) WHERE id = (SELECT id FROM jobs WHERE {where} "
                         "ORDER BY priority, id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *",
                         (worker, now, now, *args)).fetchone()
    with db.tx(c):
        r = c.execute(f"SELECT id FROM jobs WHERE {where} ORDER BY priority, id LIMIT 1", args).fetchone()
        if not r:
            return None
        c.execute("UPDATE jobs SET status='running', attempts=attempts+1, locked_by=?, locked_at=?, "
                  "started_at=coalesce(started_at, ?) WHERE id=? AND status='queued'", (worker, now, now, r["id"]))
        return c.execute("SELECT * FROM jobs WHERE id=?", (r["id"],)).fetchone()


def _finish(c, job, **fields):
    sets = ",".join(f"{k}=?" for k in fields)
    with db.tx(c):
        c.execute(f"UPDATE jobs SET {sets} WHERE id=?", [*fields.values(), job["id"]])
    events.publish(job["org_id"], "job", {"id": job["id"], "kind": job["kind"], "status": fields.get("status"),
                                          "entry_id": job["entry_id"], "project_id": job["project_id"],
                                          "error": fields.get("last_error"), "attempts": job["attempts"]})


def run_one(lane="fast", worker=None, c=None, org=None) -> bool:
    """Claim and run one due job in a lane. Returns False when there was nothing to do (or the lane is paused).
    org limits it to one organization's jobs (a drain asked for from the app)."""
    c = c or db.conn()
    if lane in paused_everywhere(c):
        return False
    job = _claim(c, lane, worker or f"{socket.gethostname()}:{os.getpid()}:{threading.get_ident()}", org)
    if not job:
        return False
    h = HANDLERS.get(job["kind"])
    tok_org = db.current_org.set(job["org_id"])
    tok_cor = db.correlation.set(job["correlation_id"] or f"job-{job['id']}")
    try:
        events.publish(job["org_id"], "job", {"id": job["id"], "kind": job["kind"], "status": "running",
                                              "entry_id": job["entry_id"], "project_id": job["project_id"]})
        if not h:
            raise Permanent(f"No handler for job type '{job['kind']}'")
        with telemetry.span(f"job {job['kind']}", **{"job.id": job["id"], "job.kind": job["kind"], "job.lane": job["lane"],
                                                    "job.attempt": job["attempts"], "entry_id": job["entry_id"],
                                                    "project_id": job["project_id"]}), \
                telemetry.timed(telemetry.JOB_SECONDS, job["kind"]):
            result = h["fn"](job | {"payload": json.loads(job["payload"] or "{}")})
        _finish(c, job, status="done", finished_at=_ts(), last_error=None,
                result=json.dumps(result or {}, default=str)[:20000])
        telemetry.JOBS.labels(job["kind"], "done").inc()
    except Defer as d:
        _finish(c, job, status="queued", attempts=max(0, job["attempts"] - 1), last_error=str(d)[:1000],
                run_after=_ts(datetime.now(timezone.utc) + timedelta(seconds=d.seconds)))
        telemetry.JOBS.labels(job["kind"], "deferred").inc()
    except Exception as e:
        final = isinstance(e, Permanent) or job["attempts"] >= job["max_attempts"]
        telemetry.JOBS.labels(job["kind"], "dead" if final else "retry").inc()
        _finish(c, job, status="dead" if final else "queued", last_error=f"{type(e).__name__}: {e}"[:1000],
                run_after=_ts(datetime.now(timezone.utc) + timedelta(seconds=0 if final else backoff(job["attempts"]))),
                finished_at=_ts() if final else None)
        if final and h and h.get("on_dead"):
            pass
    finally:
        db.correlation.reset(tok_cor)
        db.current_org.reset(tok_org)
    return True


def run_pending(lanes=LANES, limit=1000, c=None, org=None) -> int:
    """Run due jobs in this thread until none are left (tests, the CLI, and a drain; org = only that one's)."""
    n = 0
    progress = True
    while progress and n < limit:
        progress = False
        for lane in lanes:
            if run_one(lane, "inline", c, org):
                n += 1
                progress = True
    return n


def recover_stale(c=None) -> int:
    """Jobs left running by a crash or a killed process go back to the queue."""
    c = c or db.conn()
    cutoff = _ts(datetime.now(timezone.utc) - STALE_AFTER)
    with db.tx(c):
        n = c.execute("UPDATE jobs SET status='queued', locked_by=NULL, last_error='Recovered after a restart' "
                      "WHERE status='running' AND (locked_at IS NULL OR locked_at<?)", (cutoff,)).rowcount
    return n or 0


class Worker(threading.Thread):
    def __init__(self, lane, n):
        super().__init__(name=f"rl-{lane}-{n}", daemon=True)
        self.lane = lane

    def run(self):
        while not _stop.is_set():
            try:
                did = run_one(self.lane, self.name)
            except Exception:
                did = False
                time.sleep(2)
            if not did:
                _wake[self.lane].wait(1.0)
                _wake[self.lane].clear()


def start(c=None):
    c = c or db.conn()
    if _workers:
        return
    _stop.clear()
    recover_stale(c)
    counts = {"fast": int(db.get_setting("queue_fast_workers", c) or 2),
              "bulk": int(db.get_setting("queue_bulk_workers", c) or 1)}
    for lane, n in counts.items():
        for i in range(max(1, n)):
            w = Worker(lane, i)
            w.start()
            _workers.append(w)


def stop(timeout=5):
    _stop.set()
    for e in _wake.values():
        e.set()
    for w in _workers:
        w.join(timeout)
    _workers.clear()


# ---------------------------------------------------------------- inspection & replay
def get(job_id, c=None):
    c = c or db.conn()
    r = c.execute("SELECT * FROM jobs WHERE id=? AND org_id=?", (job_id, db.current_org.get())).fetchone()
    if r:
        r["payload"] = json.loads(r["payload"] or "{}")
        r["result"] = json.loads(r["result"]) if r["result"] else None
    return r


def list_jobs(status=None, kind=None, limit=200, c=None):
    c = c or db.conn()
    where, args = ["org_id=?"], [db.current_org.get()]
    if status:
        st = status.split(",")
        where.append(f"status IN {db.in_clause(len(st))}")
        args += st
    if kind:
        where.append("kind=?")
        args.append(kind)
    rows = c.execute(f"SELECT id, kind, lane, status, attempts, max_attempts, entry_id, project_id, last_error, "
                     f"created_at, started_at, finished_at, run_after FROM jobs WHERE {' AND '.join(where)} "
                     f"ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    return rows


def summary(c=None):
    c = c or db.conn()
    out = {lane: {} for lane in LANES}
    for r in c.execute("SELECT lane, status, count(*) AS n FROM jobs WHERE org_id=? GROUP BY lane, status",
                       (db.current_org.get(),)):
        out.setdefault(r["lane"], {})[r["status"]] = r["n"]
    return {"lanes": out, "paused": paused(c), "workers": len(_workers)}


def replay(job_id, c=None):
    """Send a dead or failed job round again with a fresh set of attempts."""
    c = c or db.conn()
    with db.tx(c):
        n = c.execute("UPDATE jobs SET status='queued', attempts=0, run_after=?, last_error=NULL, finished_at=NULL "
                      "WHERE id=? AND org_id=? AND status IN ('dead','failed','cancelled')",
                      (_ts(), job_id, db.current_org.get())).rowcount
    for lane in LANES:
        _wake[lane].set()
    return bool(n)


def replay_dead(c=None, everywhere=False, kind=None) -> int:
    """Send the dead-letter list round again: this organization's, or (operator, after an outage) everybody's."""
    c = c or db.conn()
    if everywhere:
        q, args = "UPDATE jobs SET status='queued', attempts=0, run_after=?, last_error=NULL, finished_at=NULL " \
                  "WHERE status='dead'", [_ts()]
        if kind:
            q += " AND kind=?"
            args.append(kind)
        with db.tx(c):
            n = c.execute(q, args).rowcount or 0
        for lane in LANES:
            _wake[lane].set()
        return n
    q, args = "SELECT id FROM jobs WHERE status='dead' AND org_id=?", [db.current_org.get()]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    return sum(1 for r in c.execute(q, args).fetchall() if replay(r["id"], c))


def cancel(job_id, c=None):
    c = c or db.conn()
    with db.tx(c):
        n = c.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE id=? AND org_id=? AND status='queued'",
                      (_ts(), job_id, db.current_org.get())).rowcount
    return bool(n)


def purge(days=30, c=None) -> int:
    """Finished jobs older than `days` are removed (the dead-letter list is kept until replayed or cancelled)."""
    c = c or db.conn()
    cutoff = _ts(datetime.now(timezone.utc) - timedelta(days=days))
    with db.tx(c):
        return c.execute("DELETE FROM jobs WHERE status IN ('done','cancelled') AND coalesce(finished_at, created_at)<?",
                         (cutoff,)).rowcount or 0
