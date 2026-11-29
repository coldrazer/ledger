"""PostgreSQL only: the hosted service's tenant walls (row-level security) and what the app's own role can't do.

Runs with RL_TEST_PG=1 (sharing the suite's cluster), or on its own whenever PostgreSQL 16 is installed."""
import json

import pytest

from receipt_ledger import audit, db, jobs, ledger, migrate, projects
from tests import pgcluster
from tests.conftest import A, make_image, owner_sql

pytestmark = pytest.mark.skipif(not pgcluster.available(), reason="PostgreSQL is not installed")

RLS_TABLES = ['settings', 'categories', 'projects', 'source_files', 'document_pages', 'ledger_entries',
              'entry_page_links', 'extractions', 'entry_fields', 'ledger_allocations', 'duplicate_flags', 'entry_search',
              'project_versions', 'packet_entry_snapshots', 'packets', 'audit_events', 'comments', 'payouts',
              'statements', 'statement_lines', 'policies', 'imports', 'embeddings', 'ai_conversations',
              'idempotency_keys', 'metering']


@pytest.fixture()
def cluster(any_pg):
    return any_pg


@pytest.fixture()
def pg(cluster, tmp_path, monkeypatch):
    from receipt_ledger import storage
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    storage.use(storage.LocalStorage())
    url = cluster.fresh()
    c = db.configure(tmp_path / "home", url=url)
    yield c
    db.disconnect()
    cluster.drop(url)


def _org(c, name):
    """A second customer, made the way hosted sign-up makes one."""
    with db.tx(c):
        oid = c.insert("organizations", {"name": name, "mode": "business", "inbound_token": name.lower() * 3,
                                         "created_at": db.now()})
    return oid


def _seed(c, org, who, vendor):
    with db.use_org(org):
        with db.tx(c):
            db.add_user(who, "owner", f"{who.lower()}@example.com", c=c)
        ledger.seed_categories("business", c)
        p = projects.create_project(f"{who}'s trip", A, client_name="Client")
        projects.set_active(p["id"])
        img = make_image("same bytes in both organizations")
        r = ledger.ingest(img, f"2026-11-05_{vendor}_27.48.jpg", A)
        ledger.update_entry(r["entry_id"], {"vendor": vendor, "total": "27.48", "txn_date": "2026-11-05"}, A)
        with db.tx(c):
            db.set_setting("ai_key", f"key-of-{who}", c)
        return {"org": org, "project": p["id"], "entry": r["entry_id"], "sha": r["sha"]}


def test_the_app_role_cannot_lift_the_walls(pg):
    assert migrate.check_app_role(pg) == {"ok": True, "role": "rl_app", "problems": []}
    for sql in ("ALTER TABLE ledger_entries DISABLE ROW LEVEL SECURITY",      # only an owner can
                "ALTER TABLE ledger_entries NO FORCE ROW LEVEL SECURITY",
                "DROP POLICY tenant_isolation ON ledger_entries",
                "DROP TRIGGER audit_append_only ON audit_events",
                "ALTER TABLE audit_events DISABLE TRIGGER audit_append_only",
                "TRUNCATE audit_events", "TRUNCATE ledger_entries",
                "CREATE TABLE sneaky(id int)",
                "INSERT INTO meta(key,value) VALUES('schema_version','99')",
                "SET ROLE rl_owner"):
        with pytest.raises(Exception) as ei:
            with db.tx(pg):
                pg.execute(sql)
        assert type(ei.value).__name__ in ("InsufficientPrivilege", "ObjectNotInPrerequisiteState"), (sql, ei.value)
    # row_security=off doesn't show more rows: for a role that can't bypass, PostgreSQL refuses the query instead
    with pytest.raises(Exception, match="row-level security"):
        with db.tx(pg):
            pg.execute("SET LOCAL row_security = off")
            pg.execute("SELECT count(*) FROM ledger_entries")
    with pytest.raises(migrate.MigrationError, match="owns the tables"):
        _grant_as_owner("rl_owner")
    with pytest.raises(migrate.MigrationError, match="no role"):
        _grant_as_owner("nobody_here")


def _grant_as_owner(role):
    import psycopg
    from psycopg.rows import dict_row
    raw = psycopg.connect(db._state["url"].replace("rl_app@", "rl_owner@"), autocommit=True, row_factory=dict_row)
    try:
        migrate.grant_app(db.Conn(raw, True), role)
    finally:
        raw.close()


def test_two_customers_never_see_each_other(pg):
    a = _seed(pg, 1, "Avery", "Staples")
    b = _seed(pg, _org(pg, "Birch"), "Blake", "Lardo")
    assert a["sha"] == b["sha"]   # the very same file, uploaded by both

    for me, other in ((a, b), (b, a)):
        with db.use_org(me["org"]):
            for t in RLS_TABLES:   # not one row of the other organization is visible anywhere
                n = pg.execute(f"SELECT count(*) AS n FROM {t} WHERE org_id<>?", (me["org"],)).fetchone()["n"]
                assert n == 0, t
            assert [e["id"] for e in ledger.list_entries("all")] == [me["entry"]]
            assert [p["id"] for p in projects.list_projects()] == [me["project"]]
            with pytest.raises(ledger.NotFound):
                ledger.get_entry(other["entry"])
            with pytest.raises(Exception):
                projects.get_project(other["project"])
            assert ledger.search_ids("Lardo" if me is a else "Staples") == []
            assert db.get_setting("ai_key") == f"key-of-{'Avery' if me is a else 'Blake'}"
            assert pg.execute("SELECT count(*) AS n FROM duplicate_flags").fetchone()["n"] == 0   # not each other's dup
            with db.tx(pg):   # writes aimed at the other organization's rows touch nothing
                assert pg.execute("UPDATE ledger_entries SET total_cents=1 WHERE id=?", (other["entry"],)).rowcount == 0
                assert pg.execute("DELETE FROM ledger_entries WHERE id=?", (other["entry"],)).rowcount == 0
                assert pg.execute("UPDATE settings SET value='\"stolen\"' WHERE key='ai_key' AND org_id=?",
                                  (other["org"],)).rowcount == 0
            with pytest.raises(Exception, match="row-level security"):   # and can't plant rows in it
                with db.tx(pg):
                    pg.execute("INSERT INTO comments(org_id,entry_id,body,created_at) VALUES(?,?,?,?)",
                               (other["org"], other["entry"], "planted", db.now()))
            assert audit.verify()["ok"]   # each organization's audit chain stands on its own

    with db.use_org(0):   # code that forgot to name an organization sees nothing and can't write
        assert pg.execute("SELECT count(*) AS n FROM ledger_entries").fetchone()["n"] == 0
        with pytest.raises(Exception):
            with db.tx(pg):
                pg.execute("INSERT INTO categories(key,name,created_at) VALUES('x','X',?)", (db.now(),))


@jobs.register("test_noop")
def _noop(job):
    return {"org": db.current_org.get()}


def test_jobs_and_queue_controls_are_per_customer(pg):
    a = _seed(pg, 1, "Avery", "Staples")
    b = _seed(pg, _org(pg, "Birch"), "Blake", "Lardo")
    with db.use_org(a["org"]):
        ja = jobs.enqueue("test_noop", entry_id=a["entry"])
    with db.use_org(b["org"]):
        jb = jobs.enqueue("test_noop", entry_id=b["entry"])
        ids = {j["id"] for j in jobs.list_jobs()}
        assert jb in ids and ja not in ids
        assert not jobs.cancel(ja) and not jobs.replay(ja)          # can't touch the other customer's job
        jobs.pause()                                                  # pausing stops only Birch's work
        assert jobs.paused() == ["bulk", "fast"]
    with db.use_org(a["org"]):
        assert jobs.paused() == []
    jobs.run_pending()
    status = {r["id"]: r["status"] for r in pg.execute("SELECT id, status FROM jobs")}
    assert status[ja] == "done" and status[jb] == "queued"
    with db.use_org(b["org"]):
        assert jobs.run_pending(org=b["org"]) == 0                    # still paused
        jobs.resume()
        assert jobs.run_pending(org=b["org"]) == 1
    done = {r["id"]: json.loads(r["result"]) for r in pg.execute("SELECT id, result FROM jobs WHERE status='done'")}
    assert done[ja] == {"org": a["org"]} and done[jb] == {"org": b["org"]}   # each ran as its own organization


def test_a_failed_switch_of_organization_inside_a_transaction_is_forgotten(pg):
    """set_config() inside a transaction is undone by ROLLBACK; the connection must not believe otherwise."""
    _seed(pg, 1, "Avery", "Staples")
    b = _org(pg, "Birch")
    with pytest.raises(RuntimeError):
        with db.tx(pg):
            with db.use_org(b):
                pg.execute("SELECT count(*) FROM projects").fetchone()
            raise RuntimeError("boom")
    with db.use_org(b):   # had the adapter kept believing it was scoped to Birch, it would now see Avery's rows
        assert pg.execute("SELECT count(*) AS n FROM projects").fetchone()["n"] == 0
    assert pg.execute("SELECT count(*) AS n FROM projects").fetchone()["n"] == 1


def test_schema_upgrades_need_the_owner(pg, cluster, monkeypatch):
    """Started as the app's role against an older schema, the app refuses with the fix, not a raw error."""
    owner_sql("UPDATE meta SET value='2' WHERE key='schema_version'")
    with pytest.raises(migrate.MigrationError, match="rl migrate"):
        migrate.ensure_schema(pg)
    owner_sql("UPDATE meta SET value=%s WHERE key='schema_version'" % f"'{migrate.latest()}'")
    assert json.loads(json.dumps(migrate.version(pg))) == migrate.latest()
