"""Restore drills for the hosted service (spec item 99).

PostgreSQL point-in-time recovery and versioned object storage only count if a restore is tried. Once a month
deploy/scripts/monthly_restore_drill.py restores the production database to a throwaway instance and runs

    rl restore-drill --database-url <the restored database>

which checks what a restore must give back: the schema this code expects, every organization's audit chain intact
(a broken chain means a row changed or went missing), row counts, and a sample of stored files and packets that are
really in the bucket with the bytes their SHA-256 promises. It exits 1 on any problem, so the schedule can alert.
The SQLite app has its own drill (backups.restore_drill), which `rl restore-drill` runs when no URL is given."""
from __future__ import annotations

import hashlib
import random

from . import audit, db, migrate, storage

TABLES = ("projects", "ledger_entries", "source_files", "packets", "audit_events")


def verify_database(sample=20, check_files=True, seed=0, c=None) -> dict:
    """Check the database the app is connected to (and its storage). Run it as the schema owner or the app role."""
    c = c or db.conn()
    problems, orgs = [], []
    version = migrate.version(c)
    if version < migrate.latest():
        problems.append(f"schema version {version}, this code expects {migrate.latest()}")
    rnd = random.Random(seed)
    st = storage.get()
    for o in c.execute("SELECT id, name FROM organizations ORDER BY id").fetchall():
        with db.use_org(o["id"]):
            rep = {"org": o["id"], "counts": {t: c.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] for t in TABLES}}
            chain = audit.verify(c)
            rep["audit_ok"] = bool(chain["ok"])
            if not chain["ok"]:
                problems.append(f"organization {o['id']}: audit chain broken at event {chain.get('broken_at')}")
            if check_files:
                files = c.execute("SELECT sha256, storage_key FROM source_files").fetchall()
                for f in rnd.sample(files, min(sample, len(files))):
                    try:
                        data = st.get(f["storage_key"])
                    except Exception:  # noqa: BLE001
                        problems.append(f"organization {o['id']}: file {f['sha256'][:12]} is missing from storage")
                        continue
                    if hashlib.sha256(data).hexdigest() != f["sha256"]:
                        problems.append(f"organization {o['id']}: file {f['sha256'][:12]} doesn't match its SHA-256")
                packs = c.execute("SELECT id, pdf_sha, zip_sha FROM packets WHERE status='ready'").fetchall()
                for p in rnd.sample(packs, min(sample, len(packs))):
                    for key in (f"packets/{p['pdf_sha']}.pdf", f"packets/{p['zip_sha']}.zip"):
                        if not st.exists(key):
                            problems.append(f"organization {o['id']}: packet {p['id']} is missing {key}")
                rep["files_checked"] = min(sample, len(files))
            orgs.append(rep)
    return {"ok": not problems, "schema": version, "organizations": len(orgs), "orgs": orgs, "problems": problems}
