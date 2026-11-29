"""Receipt Ledger command line. Every recurring duty can run without the web app (and without Claude):

  rl serve --open                start the app (http://127.0.0.1:8787)
  rl import [--read]             pick up new files from watched folders (+ email)
  rl watch                       keep watching folders (no web app)
  rl email-sync                  pull receipts from email (IMAP)
  rl ingest FILES...             add files directly (folders and ZIPs too)
  rl read [--all]                read queued receipts with Gemini now
  rl jobs [list|run|replay|pause|resume|status]   the background queue
  rl reconcile CSV               import a card statement and match it
  rl projects                    list projects
  rl export ID [--format]        build a packet (zip/pdf/xlsx/csv presets)
  rl verify PACKET.zip           check a packet's fingerprints and seal
  rl audit                       verify the hash-chained history
  rl backup [--full] [--verify]  back up (and restore-check) the database
  rl restore-drill               back up, restore into a scratch copy, check it
  rl retention [--apply]         remove long-deleted receipts and old raw AI output
  rl fx refresh | import FILE | show CUR [--day]   exchange rates
  rl usage                       AI usage, cost per page and per 100 receipts
  rl bench make|run [...]        the receipt-reading benchmark (golden set, scores, regression gate)
  rl corrections [--promote D]   where people fixed what the reader found (and promote hard examples)
  rl flags [set NAME on|off]     runtime feature flags (--all: every organization)
  rl jobs pause|resume|drain|replay [--lane L] [--all]   queue controls and the dead-letter list
  rl migrate [--database-url]    create or upgrade the schema (hosted: run as the schema owner)
  rl ai "instruction"            let Gemini operate the ledger from the terminal
  rl mcp                         MCP server for Claude and other AI clients
  rl install-agent               start Receipt Ledger at login (macOS)
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, agent, ai, audit, backups, db, fx, governor, importers, jobs, ledger, metering, money, packet
from . import projects, reconcile, retention, splitter  # noqa: F401  (registers job handlers)
from .config import paths


def _owner():
    o = db.owner()
    if not o:
        sys.exit("Receipt Ledger isn't set up yet. Run `rl serve --open` and finish setup.")
    return o


def _money(cents):
    return money.fmt(cents or 0, db.get_setting("home_currency") or "USD")


def cmd_serve(a):
    from .server import serve
    serve(a.host, a.port, a.open)


def cmd_import(a):
    print(json.dumps(importers.run_all("cli"), indent=2))
    if a.read:
        cmd_read(a)


def cmd_watch(a):
    print(f"Watching {', '.join(str(p) for p in importers.watch_folders()) or '(no folders set)'} — Ctrl+C to stop")
    try:
        while True:
            res = importers.scan_folders("cli-watch")
            if res["new"]:
                print(db.local_now().strftime("%H:%M:%S"), f"{res['new']} new")
                jobs.run_pending()
            time.sleep(max(5, int(db.get_setting("watch_interval") or 30)))
    except KeyboardInterrupt:
        pass


def cmd_email(a):
    print(json.dumps(importers.imap_sync("cli", a.days), indent=2))


def cmd_ingest(a):
    _owner()
    from . import vault
    target = a.project if a.project is not None else "auto"
    for p in a.files:
        path = Path(p).expanduser()
        files = [x for x in path.rglob("*") if x.is_file()] if path.is_dir() else [path]
        for f in files:
            data = f.read_bytes()
            items = vault.unzip_safely(data) if vault.sniff(data, f.name) == "application/zip" else [(f.name, data)]
            for name, body in items:
                try:
                    r = ledger.ingest(body, name, "cli", project_id=target, category=a.folder, skip_if_known=a.skip_known)
                    print(("skipped " if r["skipped"] else "added   ") + f"{r.get('rec') or '#' + str(r['entry_id'])}  {name}")
                except ledger.LedgerError as e:
                    print(f"error   {name}: {e}")


def cmd_read(a):
    if not ai.configured():
        sys.exit("No Gemini API key. Add one in Settings → AI or set GEMINI_API_KEY.")
    c = db.conn()
    states = ("'queued','error','none'" if getattr(a, "all", False) else "'queued','error'")
    ids = [r["id"] for r in c.execute(f"SELECT id FROM ledger_entries WHERE deleted_at IS NULL AND file_sha IS NOT NULL "
                                      f"AND ai_state IN ({states})")]
    ai.queue_reads(ids)
    n = jobs.run_pending()
    print(f"ran {n} jobs")
    for j in jobs.list_jobs("dead", "read", 20):
        print(f"  failed: line {j['entry_id']}: {j['last_error']}")


def cmd_jobs(a):
    with db.use_org(a.org or db.current_org.get()):
        _jobs(a)


def _jobs(a):
    if a.action == "list":
        for j in jobs.list_jobs(a.status, a.kind):
            print(f"#{j['id']:<5} {j['kind']:<12} {j['lane']:<4} {j['status']:<9} tries {j['attempts']}/{j['max_attempts']}"
                  + (f"  {j['last_error'][:70]}" if j["last_error"] else ""))
    elif a.action in ("run", "drain"):   # work through what's due now, in this process
        print(f"ran {jobs.run_pending([a.lane] if a.lane else jobs.LANES)} jobs")
    elif a.action == "replay":
        print(f"replayed {jobs.replay(a.id) if a.id else jobs.replay_dead(everywhere=a.all, kind=a.kind)}")
    elif a.action == "pause":
        jobs.pause([a.lane] if a.lane else jobs.LANES, everywhere=a.all)
        print("paused" + (f" {a.lane}" if a.lane else "") + (" for every organization" if a.all else ""))
    elif a.action == "resume":
        jobs.resume([a.lane] if a.lane else jobs.LANES, everywhere=a.all)
        print("resumed" + (f" {a.lane}" if a.lane else "") + (" for every organization" if a.all else ""))
    else:
        print(json.dumps(jobs.summary(), indent=2))


def cmd_flags(a):
    from . import flags
    with db.use_org(a.org or db.current_org.get()):
        try:
            if a.action == "set":
                if not (a.name and a.value):
                    sys.exit("usage: rl flags set NAME on|off [--all | --org N]")
                (flags.set_for_everyone if a.all else flags.set_for_org)(a.name, a.value == "on")
            elif a.action == "clear":
                (flags.set_for_everyone if a.all else flags.set_for_org)(a.name, None)
        except flags.FlagError as e:
            sys.exit(f"{e}{' Add --all to switch it for every organization.' if 'operator' in str(e) else ''}")
        for f in flags.listing():
            print(f"{f['name']:<16} {'on ' if f['value'] else 'off'}  ({f['source']}{', per organization' if f['tenant'] else ''})"
                  f"  {f['label']}")


def cmd_packets(a):
    """Manual packet rebuild (runbook: docs/runbooks/packet-rebuild.md)."""
    with db.use_org(a.org or db.current_org.get()):
        p = projects.get_project(a.project)
        v = a.version or max((x["version"] for x in p["versions"]), default=0)
        if not v:
            sys.exit("That project has never been submitted, so it has no packet to build.")
        old = next((x for x in p.get("packets", []) if x["version"] == v and x["status"] == "ready"), None)
        r = packet.build_packet(a.project, v, force=a.force)
        print(f"packet {r['id']} for {p['title']} v{v}: {r['status']}, seal {r['seal']}")
        if old and a.force and old.get("seal") and old["seal"] != r["seal"]:
            sys.exit(f"warning: the seal changed (was {old['seal']}). The frozen version differs from what was sent.")


def cmd_worker(a):
    """Hosted: the background workers and housekeeping, without the web app, so each scales on its own. Metrics for
    a collector in the same task on 127.0.0.1:<--metrics-port>; stops cleanly on SIGTERM (a deploy)."""
    import signal
    import threading
    from . import server, telemetry
    port = int(a.metrics_port or os.environ.get("RL_WORKER_METRICS_PORT") or 9100)
    if telemetry.PROM and port:
        from prometheus_client import start_http_server
        start_http_server(port, addr="127.0.0.1", registry=telemetry.REGISTRY)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    jobs.start()
    threading.Thread(target=server._scheduler, args=(stop,), name="rl-scheduler", daemon=True).start()
    print(f"workers running (metrics on 127.0.0.1:{port}); SIGTERM to stop", flush=True)
    stop.wait()
    jobs.stop(timeout=float(os.environ.get("RL_WORKER_STOP_SECONDS") or 100))


def cmd_reconcile(a):
    p = Path(a.csv).expanduser()
    res = reconcile.import_statement(p.read_bytes(), p.name, "cli")
    print(f"{res['lines']} new charges, {res['matched']} matched automatically")
    for l in reconcile.summary()["unmatched"]:
        print(f"  no receipt: {l['txn_date']}  {(l['description'] or '')[:40]:40}  {_money(l['amount_cents'])}")


def cmd_projects(a):
    for p in projects.list_projects():
        print(f"#{p['id']:<4} {p['status_label']:<18} {_money(p['total_cents']):>14}  {p['count']:>3} lines  {p['title']}")


def cmd_export(a):
    out = Path(a.out or paths.exports).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    p = projects.get_project(a.project)
    v = {"version": p["versions"][0]["version"]} if p["locked"] and p["versions"] else None
    if a.format == "pdf":
        data, seal, *_ = packet.build_pdf(a.project)
        f = out / packet.packet_filename(p, v, "pdf")
        f.write_bytes(data)
    elif a.format == "zip":
        f = out / packet.packet_filename(p, v, "zip")
        packet.build_zip(a.project, dest=str(f))
    elif a.format == "xlsx":
        f = out / packet.packet_filename(p, v, "xlsx").replace("_packet", "_ledger")
        f.write_bytes(packet.xlsx_bytes(a.project))
    else:
        f = out / packet.packet_filename(p, v, "csv").replace("_packet", f"_{a.format}")
        f.write_bytes(packet.csv_rows(a.project, a.format).encode())
    print(f"wrote {f}")


def cmd_verify(a):
    res = packet.verify_zip(Path(a.packet).expanduser().read_bytes())
    print(("VERIFIED" if res["ok"] else "PROBLEMS FOUND") + f" — seal {res['seal']}")
    for l in res["lines"]:
        mark = "ok " if l["ok"] else "BAD"
        print(f"  {mark} {str(l.get('rec') or l.get('n') or ''):>8} {str(l['vendor'])[:30]:30} "
              f"{money.from_cents(l['amount_cents']):>10}  " + "; ".join(m for s, m in l["checks"] if s != "ok"))
    if res["known_version"]:
        k = res["known_version"]
        print(f"  matches project #{k['id']} “{k['title']}” version {k['version']} ({k['decision'] or 'submitted'})")
    sys.exit(0 if res["ok"] else 1)


def cmd_audit(a):
    res = audit.verify()
    print(("History intact" if res["ok"] else f"History BROKEN at entry {res['broken_at']}") + f" — {res['entries']} entries")
    sys.exit(0 if res["ok"] else 1)


def cmd_backup(a):
    p = backups.make_backup(full=a.full, tag="manual")
    print(f"backed up to {p}" + ("" if a.full else f" (originals stay in {paths.vault})"))
    if a.verify:
        r = backups.verify_backup(p)
        print(("restore check passed" if r["ok"] else "RESTORE CHECK FAILED") + f": integrity {r['integrity']}, "
              f"audit chain {'ok' if r['audit_chain'] else 'BROKEN'}, counts {r['counts']}")
        sys.exit(0 if r["ok"] else 1)


def cmd_restore_drill(a):
    """SQLite: restore the latest backup and check it. PostgreSQL (--database-url, e.g. a point-in-time restore):
    check the restored database and a sample of its stored files (docs/runbooks/restore.md)."""
    if a.database_url:
        os.environ["RL_DATABASE_URL"] = a.database_url
    if a.database_url or db.is_pg():
        from . import drill
        db.configure()
        r = drill.verify_database(sample=a.sample, check_files=not a.no_files)
    else:
        r = backups.restore_drill(full=a.full)
    # One-line summary for cron/alerts; full JSON follows for tooling.
    print(("DRILL PASS" if r.get("ok") else "DRILL FAIL") + f": {json.dumps(r.get('problems') or r.get('counts') or r)[:240]}")
    print(json.dumps(r, indent=2, default=str))
    sys.exit(0 if r["ok"] else 1)


def cmd_retention(a):
    p = retention.apply("cli") if a.apply else retention.plan()
    verb = "removed" if a.apply else "would remove"
    print(f"{verb} {len(p['entries'])} deleted lines, {len(p['files'])} files; raw AI answers trimmed: "
          f"{p['raw_extractions']}")


def cmd_fx(a):
    if a.action == "refresh":
        print(f"stored {fx.refresh()} rates; coverage {fx.coverage()}")
    elif a.action == "import":
        print(f"stored {fx.import_ecb(Path(a.arg).expanduser().read_bytes())} rates; coverage {fx.coverage()}")
    elif a.action == "show":
        got = fx.lookup(a.arg, a.base or db.get_setting("home_currency"), a.day or db.today())
        print(f"1 {a.arg.upper()} = {money.micros_str(got['rate_micros'])} {a.base or db.get_setting('home_currency')} "
              f"({got['source']}, {got['day']})" if got else "no rate for that day; run `rl fx refresh`")
    else:
        print(fx.coverage())


def cmd_usage(a):
    with db.use_org(getattr(a, "org", None) or db.current_org.get()):
        s = metering.summary(a.days)
        for r in s["rows"]:
            print(f"{r['kind']:<12} {r['model'][:28]:<28} calls {r['calls']:>5}  pages {r['pages']:>5}  "
                  f"tokens {r['tokens_in']:>8}/{r['tokens_out']:<8} ${r['cost_micros'] / 1e6:,.4f}")
        pp = s["per_page"]
        if pp["cost_micros"] is not None:
            print(f"per page: ${pp['cost_micros'] / 1e6:.5f}, {pp['latency_ms']} ms · per 100 receipts: "
                  f"${(s['per_100_receipts_micros'] or 0) / 1e6:.3f} · pages today {s['pages_today']}/{s['daily_page_cap']}")
        spent = governor.total_spent()
        print(f"ember spend: ${spent / 1e6:.4f} (soft $8.00 / hard $9.50 / cap $10.00)")


def cmd_trace(a):
    """Item 4: write spend_trace.json from spend_ledger. Complete or refuse — never truncate."""
    with db.use_org(getattr(a, "org", None) or db.current_org.get()):
        rows = governor.export_rows()
        if not rows:
            sys.exit("spend_ledger is empty; nothing to export.")
        out = []
        total = 0
        for r in rows:
            if r["status"] != "settled":
                continue
            total += int(r["cost_micros"] or 0)
            out.append({"ts": r["ts"], "call_id": r["call_id"], "model": r["model"], "kind": r["kind"],
                        "project_id": r["project_id"], "prompt": r["prompt"], "prompt_hash": r["prompt_hash"],
                        "estimate_tokens": r["estimate_tokens"], "prompt_tokens": r["prompt_tokens"],
                        "cached_tokens": r["cached_tokens"], "output_tokens": r["output_tokens"],
                        "cost_micros": r["cost_micros"], "estimate_cost_micros": r["estimate_cost_micros"],
                        "rate_snapshot": json.loads(r["rate_snapshot"] or "{}"),
                        "running_total_micros": total, "running_total_usd": total / 1_000_000})
        settled = sum(1 for r in rows if r["status"] == "settled")
        reserved = sum(1 for r in rows if r["status"] == "reserved")
        # Refuse if a cap would truncate: export everything or fail loudly with counts.
        limit = int(getattr(a, "limit", 0) or 0)
        if limit and len(out) > limit:
            sys.exit(f"trace export refused: ledger holds {len(out)} settled rows, limit is {limit}. "
                     "Re-run without --limit to export the complete trace.")
        dest = Path(a.out or "spend_trace.json").expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        body = {"cap_usd": 10.0, "soft_usd": 8.0, "hard_usd": 9.5, "total_micros": total,
                "total_usd": total / 1_000_000, "settled_rows": settled, "reserved_rows": reserved,
                "rows": out}
        dest.write_text(json.dumps(body, indent=1))
        print(f"wrote {dest} ({len(out)} settled rows, total ${total / 1e6:.4f})")


def cmd_bench(a):
    from . import bench
    sys.exit(bench.main(a.rest or ["--help"]))


def cmd_corrections(a):
    from . import bench
    rep = bench.corrections(a.days, anonymize=a.anonymize)
    print(json.dumps(rep, indent=1) if a.json else bench.corrections_text(rep))
    if a.promote:
        n = bench.promote(rep, a.promote, a.top)
        print(f"Promoted {n} receipt{'s' if n != 1 else ''} into {a.promote}")


def cmd_migrate(a):
    from . import migrate
    if a.database_url:
        os.environ["RL_DATABASE_URL"] = a.database_url
    c = db.configure()
    print(f"schema version {migrate.version(c)} ({db.dialect()})")
    if a.app_role:
        migrate.grant_app(c, a.app_role)
        print(f"granted row access to {a.app_role}")
    if c.pg:
        chk = migrate.check_app_role(c)
        if not a.app_role and not chk["ok"]:
            print(f"note: connected as {chk['role']} ({'; '.join(chk['problems'])}). That is right for migrating; "
                  "the app itself must connect as a separate role (see --app-role).")


def cmd_ai(a):
    user = _owner()
    if db.get_setting("ai_control") not in ("assist", "pilot"):
        sys.exit("AI control is off. Turn it on in Settings → AI.")
    res = agent.chat(" ".join(a.instruction), user, a.conversation)
    shown = 1
    while True:
        for t in res["transcript"][shown:]:
            if t["role"] == "assistant":
                print(f"\n{t['text']}")
            elif t["role"] == "action":
                print(f"  · {t['text']}" + (f"  ({t['error']})" if t.get("error") else ""))
        shown = len(res["transcript"])
        if not res["pending"]:
            break
        ans = "y" if a.yes else input(f"\nAllow: {res['pending']['summary']}? [y/N] ").strip().lower()
        res = agent.resolve(res["conversation_id"], ans in ("y", "yes"), user)
    print(f"\n(conversation {res['conversation_id']})")


def cmd_mcp(a):
    from .mcp_server import main
    main()


PLIST = Path.home() / "Library/LaunchAgents/com.receiptledger.app.plist"


def cmd_install_agent(a):
    if sys.platform != "darwin":
        sys.exit("Login items are macOS only. Use cron or systemd to run `rl serve`.")
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    log = paths.root / "server.log"
    PLIST.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.receiptledger.app</string>
  <key>ProgramArguments</key><array><string>{sys.executable}</string><string>-m</string><string>receipt_ledger</string><string>serve</string></array>
  <key>WorkingDirectory</key><string>{Path(__file__).resolve().parents[1]}</string>
  <key>EnvironmentVariables</key><dict><key>RL_HOME</key><string>{paths.root}</string></dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{log}</string><key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
""")
    subprocess.run(["launchctl", "unload", str(PLIST)], capture_output=True)
    subprocess.run(["launchctl", "load", str(PLIST)], check=False)
    print(f"Receipt Ledger will start at login. Open http://127.0.0.1:8787  (logs: {log})")


def cmd_uninstall_agent(a):
    if PLIST.exists():
        subprocess.run(["launchctl", "unload", str(PLIST)], capture_output=True)
        PLIST.unlink()
    print("Removed the login item.")


def cmd_token(a):
    o = _owner()
    print(db.new_api_token(o["id"], "CLI"))
    print("Use as:  Authorization: Bearer <token>   (shown once; create a new one to rotate)")


def parser():
    p = argparse.ArgumentParser(prog="rl", description=f"Receipt Ledger {__version__}")
    p.add_argument("--home", help="data folder (default ~/ReceiptLedger or $RL_HOME)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--host"); s.add_argument("--port", type=int); s.add_argument("--open", action="store_true"); s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("import"); s.add_argument("--read", action="store_true", help="also read new receipts with AI"); s.set_defaults(fn=cmd_import)
    s = sub.add_parser("watch"); s.set_defaults(fn=cmd_watch)
    s = sub.add_parser("email-sync"); s.add_argument("--days", type=int); s.set_defaults(fn=cmd_email)
    s = sub.add_parser("ingest"); s.add_argument("files", nargs="+"); s.add_argument("--project", type=int); s.add_argument("--folder"); s.add_argument("--skip-known", action="store_true"); s.set_defaults(fn=cmd_ingest)
    s = sub.add_parser("read"); s.add_argument("--all", action="store_true", help="also lines never read"); s.set_defaults(fn=cmd_read)
    s = sub.add_parser("jobs"); s.add_argument("action", nargs="?", default="status", choices=["status", "list", "run", "drain", "replay", "pause", "resume"]); s.add_argument("--status"); s.add_argument("--id", type=int); s.add_argument("--kind"); s.add_argument("--lane", choices=["fast", "bulk"]); s.add_argument("--all", action="store_true", help="every organization (operator): pause/resume need the owner's connection in PostgreSQL"); s.add_argument("--org", type=int, help="act as this organization"); s.set_defaults(fn=cmd_jobs)
    s = sub.add_parser("worker", help="hosted: background workers only"); s.add_argument("--metrics-port", type=int); s.set_defaults(fn=cmd_worker)
    s = sub.add_parser("packets", help="manual packet rebuild"); s.add_argument("action", choices=["rebuild"]); s.add_argument("project", type=int); s.add_argument("--version", type=int); s.add_argument("--force", action="store_true", help="replace a ready packet (e.g. its files went missing)"); s.add_argument("--org", type=int); s.set_defaults(fn=cmd_packets)
    s = sub.add_parser("flags", help="runtime feature flags"); s.add_argument("action", nargs="?", default="list", choices=["list", "set", "clear"]); s.add_argument("name", nargs="?"); s.add_argument("value", nargs="?", choices=["on", "off"]); s.add_argument("--all", action="store_true", help="for every organization (operator)"); s.add_argument("--org", type=int, help="act as this organization"); s.set_defaults(fn=cmd_flags)
    s = sub.add_parser("reconcile"); s.add_argument("csv"); s.set_defaults(fn=cmd_reconcile)
    s = sub.add_parser("projects"); s.set_defaults(fn=cmd_projects)
    s = sub.add_parser("export"); s.add_argument("project", type=int); s.add_argument("--format", default="zip", choices=["zip", "pdf", "xlsx", "quickbooks3", "quickbooks4", "xero", "generic"]); s.add_argument("--out"); s.set_defaults(fn=cmd_export)
    s = sub.add_parser("verify"); s.add_argument("packet"); s.set_defaults(fn=cmd_verify)
    s = sub.add_parser("audit"); s.set_defaults(fn=cmd_audit)
    s = sub.add_parser("backup"); s.add_argument("--full", action="store_true"); s.add_argument("--verify", action="store_true"); s.set_defaults(fn=cmd_backup)
    s = sub.add_parser("restore-drill"); s.add_argument("--full", action="store_true"); s.add_argument("--database-url", help="PostgreSQL: a restored database to check"); s.add_argument("--sample", type=int, default=20); s.add_argument("--no-files", action="store_true"); s.set_defaults(fn=cmd_restore_drill)
    s = sub.add_parser("retention"); s.add_argument("--apply", action="store_true"); s.set_defaults(fn=cmd_retention)
    s = sub.add_parser("fx"); s.add_argument("action", choices=["refresh", "import", "show", "coverage"]); s.add_argument("arg", nargs="?"); s.add_argument("--base"); s.add_argument("--day"); s.set_defaults(fn=cmd_fx)
    s = sub.add_parser("usage"); s.add_argument("--days", type=int, default=31); s.add_argument("--org", type=int, help="act as this organization"); s.set_defaults(fn=cmd_usage)
    s = sub.add_parser("trace", help="write spend_trace.json from spend_ledger (complete or refuse, never truncate)"); s.add_argument("--out", default="spend_trace.json"); s.add_argument("--limit", type=int, default=0, help="diagnostic only: refuse if settled rows exceed this"); s.add_argument("--org", type=int, help="act as this organization"); s.set_defaults(fn=cmd_trace)
    s = sub.add_parser("bench", add_help=False, help="receipt-reading benchmark: make | run (see rl bench --help)"); s.add_argument("rest", nargs=argparse.REMAINDER); s.set_defaults(fn=cmd_bench)
    s = sub.add_parser("corrections", help="where people fixed what the reader found"); s.add_argument("--days", type=int, default=90); s.add_argument("--json", action="store_true"); s.add_argument("--anonymize", action="store_true"); s.add_argument("--promote", metavar="FOLDER", help="copy the hardest corrected receipts into a golden set"); s.add_argument("--top", type=int, default=25); s.set_defaults(fn=cmd_corrections)
    s = sub.add_parser("migrate"); s.add_argument("--database-url"); s.add_argument("--app-role", help="PostgreSQL: grant the app's login role row access (and nothing more)"); s.set_defaults(fn=cmd_migrate)
    s = sub.add_parser("ai"); s.add_argument("instruction", nargs="+"); s.add_argument("--conversation"); s.add_argument("--yes", action="store_true", help="approve confirmations automatically"); s.set_defaults(fn=cmd_ai)
    s = sub.add_parser("mcp"); s.set_defaults(fn=cmd_mcp)
    s = sub.add_parser("install-agent"); s.set_defaults(fn=cmd_install_agent)
    s = sub.add_parser("uninstall-agent"); s.set_defaults(fn=cmd_uninstall_agent)
    s = sub.add_parser("token"); s.set_defaults(fn=cmd_token)
    return p


def main(argv=None):
    a = parser().parse_args(argv)
    if a.home:
        os.environ["RL_HOME"] = a.home
        paths.set_root(a.home)
    if a.cmd != "migrate" and not getattr(a, "database_url", None):
        db.configure()
    try:
        a.fn(a)
    except ledger.LedgerError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
