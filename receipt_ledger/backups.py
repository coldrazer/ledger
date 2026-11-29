"""Backups and restore drills (spec item 99). A backup is a consistent copy of the database made while the app
runs (SQLite's online backup), optionally zipped with the vault. Every scheduled backup is then *restored*:
opened as a separate database, integrity-checked, its audit chain re-verified and its rows counted, so a bad
backup is found the day it's made, not the day it's needed. Old automatic backups are pruned.

The hosted service uses PostgreSQL point-in-time recovery instead (deploy/terraform, docs/runbooks)."""
import json
import os
import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import audit, db, jobs
from .config import paths


class BackupError(RuntimeError):
    pass


def make_backup(full=False, tag="manual") -> Path:
    if db.is_pg():
        raise BackupError("The hosted database is backed up by point-in-time recovery; see docs/runbooks/restore.md.")
    paths.backups.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.backups, 0o700)
    stamp = db.local_now().strftime("%Y%m%d-%H%M%S")
    n = 1
    while any((paths.backups / f"{tag}{x}-{stamp}{'' if n == 1 else f'-{n}'}{ext}").exists()
              for x, ext in (("", ".db"), ("-full", ".zip"))):
        n += 1                                   # two backups in the same second keep both
    if n > 1:
        stamp = f"{stamp}-{n}"
    dest = paths.backups / (f"{tag}-{stamp}.db" if not full else f".{tag}-{stamp}.db.partial")
    src = sqlite3.connect(str(paths.db))
    dest.touch(mode=0o600)                # a backup holds everything the ledger holds
    dst = sqlite3.connect(str(dest))
    src.backup(dst)
    dst.close()
    src.close()
    if not full:
        return dest
    zpath = paths.backups / f"{tag}-full-{stamp}.zip"
    zpath.touch(mode=0o600)
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(dest, "ledger.db")
        for f in paths.vault.rglob("*"):
            if f.is_file():
                z.write(f, str(Path("vault") / f.relative_to(paths.vault)))
    dest.unlink()
    return zpath


def verify_backup(path) -> dict:
    """Restore a backup into a throwaway connection and check it."""
    path = Path(path)
    tmp = None
    if path.suffix == ".zip":
        import tempfile
        tmp = Path(tempfile.mkdtemp()) / "ledger.db"
        with zipfile.ZipFile(path) as z:
            tmp.write_bytes(z.read("ledger.db"))
        target = tmp
    else:
        target = path
    raw = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    raw.row_factory = sqlite3.Row
    try:
        integrity = raw.execute("PRAGMA integrity_check").fetchone()[0]
        conn = db.Conn(raw, False)
        chain = audit.verify(conn)
        counts = {t: raw.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                  for t in ("projects", "ledger_entries", "source_files", "audit_events")}
    finally:
        raw.close()
        if tmp:
            tmp.unlink(missing_ok=True)
    ok = integrity == "ok" and chain["ok"]
    return {"ok": ok, "path": str(path), "integrity": integrity, "audit_chain": chain["ok"],
            "audit_entries": chain["entries"], "counts": counts, "bytes": path.stat().st_size}


def restore_drill(full=False) -> dict:
    """Back up, restore, check — and remember the result for Settings."""
    p = make_backup(full=full, tag="auto")
    report = verify_backup(p)
    c = db.conn()
    with db.tx(c):
        db.set_setting("backup_last", {"at": db.now(), "path": str(p), "ok": report["ok"], "counts": report["counts"]}, c)
    prune()
    return report


def prune(keep=None) -> int:
    keep = keep if keep is not None else int(db.get_setting("backup_keep") or 14)
    autos = sorted(paths.backups.glob("auto-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    n = 0
    for p in autos[keep:]:
        p.unlink(missing_ok=True)
        n += 1
    return n


def due(c=None) -> bool:
    last = db.get_setting("backup_last", c) or {}
    if not db.get_setting("backup_auto", c) or db.is_pg():
        return False
    if not last.get("at"):
        return True
    then = datetime.fromisoformat(last["at"])
    return datetime.now(timezone.utc) - then > timedelta(hours=24)


@jobs.register("backup", lane="bulk", max_attempts=3)
def _backup_job(job):
    return restore_drill(full=bool(job["payload"].get("full")))


def schedule_if_due(c=None):
    c = c or db.conn()
    if due(c):
        jobs.enqueue("backup", {}, lane="bulk", idempotency_key=f"backup:{db.today()}", c=c)
        return True
    return False


def listing() -> list:
    out = []
    for p in sorted(paths.backups.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)[:50]:
        if p.is_file() and not p.name.startswith("."):   # skip a full backup still being written
            out.append({"name": p.name, "bytes": p.stat().st_size,
                        "at": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).replace(microsecond=0).isoformat()})
    return out


def summary_json(report) -> str:
    return json.dumps(report, indent=2)
