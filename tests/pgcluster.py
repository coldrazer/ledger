"""A throwaway PostgreSQL cluster for tests (and for trying the hosted dialect on a laptop).

Two roles, as in production: `rl_owner` owns the schema and runs migrations; `rl_app` is what the app connects as.
It is not a superuser, does not own the tables and cannot bypass row-level security, so the tenant policies are
really in force. Each test gets its own database, copied from a migrated template in a few milliseconds.

    RL_TEST_PG=1 pytest          # the whole suite on PostgreSQL
    RL_PG_BIN=/opt/pg16/bin      # where initdb and pg_ctl live (default: /usr/lib/postgresql/16/bin)
"""
from __future__ import annotations

import os
import pwd
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

BIN = Path(os.environ.get("RL_PG_BIN", "/usr/lib/postgresql/16/bin"))
RUN_AS = "rlpg"   # initdb refuses to run as root


def available() -> bool:
    return (BIN / "initdb").exists() and (BIN / "pg_ctl").exists()


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Cluster:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="rlpg-"))
        self.data, self.log = self.dir / "data", self.dir / "server.log"
        self.port = _free_port()
        self._as = []
        if os.geteuid() == 0:
            try:
                pwd.getpwnam(RUN_AS)
            except KeyError:
                subprocess.run(["useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", RUN_AS],
                               check=True)
            shutil.chown(self.dir, RUN_AS, RUN_AS)
            self._as = ["runuser", "-u", RUN_AS, "--"]
        self._run(str(BIN / "initdb"), "-D", str(self.data), "-A", "trust", "-U", "postgres", "-E", "UTF8",
                  "--locale=C", "--no-sync")
        opts = (f"-k {self.dir} -p {self.port} -c listen_addresses='' -c fsync=off -c synchronous_commit=off "
                f"-c full_page_writes=off -c max_connections=200")
        self._run(str(BIN / "pg_ctl"), "-D", str(self.data), "-o", opts, "-l", str(self.log), "-w", "start")
        self.sql("postgres", "CREATE ROLE rl_owner LOGIN NOSUPERUSER NOBYPASSRLS",
                 "CREATE ROLE rl_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE",
                 "CREATE DATABASE rl_tmpl OWNER rl_owner")
        self._template_ready = False

    def _run(self, *cmd):
        r = subprocess.run([*self._as, *cmd], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"{' '.join(cmd[:2])} failed: {r.stderr or r.stdout}")

    def url(self, dbname="rl_tmpl", role="rl_app") -> str:
        return f"postgresql://{role}@/{dbname}?host={self.dir}&port={self.port}"

    def sql(self, dbname, *statements, role="postgres"):
        import psycopg
        with psycopg.connect(self.url(dbname, role), autocommit=True) as c:
            for s in statements:
                c.execute(s)

    def prepare_template(self, home):
        """Create the schema in the template as the owner (the way `rl migrate` does), make organization 1 (the
        single-organization app's), and let rl_app read and write rows."""
        if self._template_ready:
            return
        from receipt_ledger import db, migrate
        c = db.configure(home, url=self.url("rl_tmpl", "rl_owner"))
        with db.tx(c):
            c.execute("INSERT INTO organizations(id,name,mode,inbound_token,created_at) VALUES(1,'My receipts',"
                      "'personal',?,?) ON CONFLICT DO NOTHING", (uuid.uuid4().hex[:24], db.now()))
            c.execute("SELECT setval(pg_get_serial_sequence('organizations','id'), 1)")
        migrate.grant_app(c, "rl_app")
        db.disconnect()
        self._template_ready = True

    def fresh(self) -> str:
        """A new database copied from the template; returns the app role's URL for it."""
        name = "t_" + uuid.uuid4().hex[:12]
        for attempt in range(20):   # the template must have no open connections while it is copied
            try:
                self.sql("postgres", f"CREATE DATABASE {name} TEMPLATE rl_tmpl OWNER rl_owner")
                break
            except Exception as e:  # noqa: BLE001
                if "being accessed by other users" not in str(e) or attempt == 19:
                    raise
                time.sleep(0.1)
        return self.url(name)

    def drop(self, url):
        """Remove a test database, closing whatever connections still point at it."""
        from urllib.parse import urlsplit
        name = urlsplit(url).path.lstrip("/")
        if name.startswith("t_"):
            self.sql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")

    def stop(self):
        try:
            self._run(str(BIN / "pg_ctl"), "-D", str(self.data), "-m", "immediate", "stop")
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)
