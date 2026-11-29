"""Operations (spec items 97-100): expand-only schema steps, alert rules that point at real metrics and real runbooks,
runbook commands that exist, the restore drill, the Terraform's safety properties and the image."""
import glob
import json
import re
import shlex
from pathlib import Path

import pytest

from receipt_ledger import drill, migrate, telemetry
from receipt_ledger.__main__ import parser
from tests.conftest import A, make_image

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- 98: expand and contract
def test_every_schema_step_only_expands():
    for v, step in sorted(migrate.LATER.items()):
        for pg in (False, True):
            problems = migrate.lint_step(step, pg)
            assert not problems or getattr(step, "contract", False), (v, problems)


@pytest.mark.parametrize("sql", ["ALTER TABLE projects DROP COLUMN purpose", "DROP TABLE comments",
                                 "ALTER TABLE projects RENAME COLUMN title TO name", "ALTER TABLE x RENAME TO y",
                                 "ALTER TABLE jobs ALTER COLUMN priority TYPE bigint",
                                 "ALTER TABLE jobs ALTER COLUMN result SET NOT NULL",
                                 "ALTER TABLE jobs ADD COLUMN owner TEXT NOT NULL", "TRUNCATE jobs"])
def test_breaking_schema_changes_are_caught(sql):
    assert migrate.lint_sql(sql)


@pytest.mark.parametrize("sql", ["ALTER TABLE jobs ADD COLUMN note TEXT",
                                 "ALTER TABLE organizations ADD COLUMN plan TEXT NOT NULL DEFAULT 'free'",
                                 "CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY)",
                                 "CREATE INDEX IF NOT EXISTS ix_jobs_kind ON jobs(kind)"])
def test_additive_changes_pass(sql):
    assert migrate.lint_sql(sql) == []


# ---------------------------------------------------------------- 97: alert rules
def _metric_names(app_db):
    """Every series name the app can export, whether or not it has been observed yet."""
    suffixes = {"counter": ("_total", "_created"), "histogram": ("_bucket", "_count", "_sum", "_created"),
                "gauge": ("",)}
    names = set()
    for fam in telemetry.REGISTRY.collect():
        names |= {fam.name + sfx for sfx in suffixes.get(fam.type, ("",))} | {s.name for s in fam.samples}
    return names


def test_alerts_use_real_metrics_and_name_real_runbooks(app_db):
    import yaml
    rules = yaml.safe_load((ROOT / "deploy/observability/alerts.yml").read_text())["groups"][0]["rules"]
    have = _metric_names(app_db)
    recorded = {r["record"] for r in rules if "record" in r}
    alerts = [r for r in rules if "alert" in r]
    assert {a["alert"] for a in alerts} >= {"ApiErrorBudgetFastBurn", "UploadToReadySlow", "OcrErrorRateHigh",
                                            "PacketBuildsFailing", "DeadLettersGrowing", "FastLaneLagging",
                                            "WorkersStuck", "TenantOcrSpendSpike"}
    for r in rules:
        expr = r["expr"]
        assert expr.count("(") == expr.count(")"), r
        for name in set(re.findall(r"\b(rl_[a-z_]+|rl:[a-z0-9_:]+)\b", expr)):
            assert name in have or name in recorded, (r.get("alert") or r.get("record"), name)
    for a in alerts:
        assert a["labels"]["severity"] in ("page", "ticket"), a["alert"]
        assert (ROOT / a["annotations"]["runbook"]).exists(), a["annotations"]["runbook"]


def test_runbook_commands_are_real():
    """Every `rl ...` command in the runbooks parses with the actual CLI."""
    p = parser()
    seen = 0
    for f in sorted(glob.glob(str(ROOT / "docs/runbooks/*.md"))):
        for cmd in re.findall(r"`(rl [^`]+)`", Path(f).read_text()):
            line = re.sub(r"<[^>]+>", "7", cmd).replace("[", "").replace("]", "")
            line = re.sub(r"(\S+?)\|\S+", r"\1", line)          # "fast|bulk", "on|off": try the first choice
            try:
                p.parse_args(shlex.split(line)[1:])
            except SystemExit:
                pytest.fail(f"{Path(f).name}: `{cmd}` isn't a valid command")
            seen += 1
    assert seen >= 15


# ---------------------------------------------------------------- 99: restore drill
def test_restore_drill_checks_chains_and_files(app_db, owner, project):
    from receipt_ledger import ledger, storage
    r = ledger.ingest(make_image("drill"), "2026-11-05_drill_5.00.jpg", A)
    rep = drill.verify_database(sample=5)
    assert rep["ok"] and rep["schema"] == migrate.latest() and rep["orgs"][0]["files_checked"] == 1, rep
    key = app_db.execute("SELECT storage_key FROM source_files WHERE sha256=?", (r["sha"],)).fetchone()["storage_key"]
    path = storage.get().path(key)
    path.chmod(0o600)
    path.write_bytes(b"not the original")                         # a damaged object in storage
    rep = drill.verify_database(sample=5)
    assert not rep["ok"] and "doesn't match its SHA-256" in rep["problems"][0]


def test_monthly_drill_cleans_up_and_reports_even_when_the_check_fails(monkeypatch):
    import datetime as dt
    import importlib.util
    spec = importlib.util.spec_from_file_location("mrd", ROOT / "deploy/scripts/monthly_restore_drill.py")
    mrd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mrd)
    for k, v in {"RL_DRILL_SOURCE_DB": "rl", "RL_DRILL_SUBNET_GROUP": "sg", "RL_DRILL_SECURITY_GROUP": "sg-1",
                 "RL_DRILL_OWNER_SECRET_ID": "arn:secret"}.items():
        monkeypatch.setenv(k, v)
    calls = []

    class RDS:
        def restore_db_instance_to_point_in_time(self, **kw):
            calls.append(("restore", kw["TargetDBInstanceIdentifier"], kw["PubliclyAccessible"]))

        def describe_db_instances(self, DBInstanceIdentifier):
            return {"DBInstances": [{"DBInstanceStatus": "available", "Endpoint": {"Address": "drill.host", "Port": 5432}}]}

        def delete_db_instance(self, **kw):
            calls.append(("delete", kw["DBInstanceIdentifier"], kw["SkipFinalSnapshot"]))

    class Secrets:
        def get_secret_value(self, SecretId):
            return {"SecretString": json.dumps({"username": "rl_owner", "password": "p@ss/w", "dbname": "rl"})}

    class CW:
        def put_metric_data(self, Namespace, MetricData):
            calls.append(("metric", Namespace, MetricData[0]["Value"]))

    urls = []
    now = dt.datetime(2026, 12, 1, 6, 0, tzinfo=dt.timezone.utc)
    res = mrd.drill(RDS(), Secrets(), CW(), lambda url: urls.append(url) or {"ok": False, "problems": ["x"]}, now=now,
                    poll=0)
    assert not res["ok"] and urls == ["postgresql://rl_owner:p%40ss%2Fw@drill.host:5432/rl?sslmode=require"]
    assert calls == [("restore", "rl-drill-202612010600", False), ("delete", "rl-drill-202612010600", True),
                     ("metric", "ReceiptLedger", 0.0)]
    calls.clear()
    res = mrd.drill(RDS(), Secrets(), CW(), lambda url: {"ok": True}, now=now, poll=0)
    assert res["ok"] and calls[-1] == ("metric", "ReceiptLedger", 1.0) and calls[1][0] == "delete"


# ---------------------------------------------------------------- 98: infrastructure as code
def _clean(x):
    """python-hcl2 keeps the quotes of string literals and marks blocks; give back plain values."""
    if isinstance(x, dict):
        return {_clean(k): _clean(v) for k, v in x.items() if k != "__is_block__"}
    if isinstance(x, list):
        return [_clean(v) for v in x]
    if isinstance(x, str) and len(x) >= 2 and x[0] == x[-1] == '"':
        return x[1:-1]
    return x


@pytest.fixture(scope="module")
def tf():
    hcl2 = pytest.importorskip("hcl2")
    res, data, local = {}, {}, {}
    for f in sorted(glob.glob(str(ROOT / "deploy/terraform/*.tf"))):
        with open(f) as fh:
            d = _clean(hcl2.load(fh))
        for block in d.get("resource", []):
            for rtype, named in block.items():
                for name, body in named.items():
                    res[(rtype, name)] = body
        for block in d.get("locals", []):
            local.update(block)
        for block in d.get("variable", []):
            data.update({f"var.{k}": v for k, v in block.items()})
    return {"res": res, "locals": local, "vars": data}


def _one(v):
    return v[0] if isinstance(v, list) and len(v) == 1 else v


def test_database_is_private_encrypted_and_recoverable(tf):
    db_ = tf["res"][("aws_db_instance", "main")]
    assert db_["engine"] == "postgres" and str(db_["engine_version"]).startswith("16")
    assert db_["storage_encrypted"] is True and db_["deletion_protection"] is True
    assert db_["publicly_accessible"] is False and db_["skip_final_snapshot"] is False
    assert "var.db_backup_days" in db_["backup_retention_period"] and tf["vars"]["var.db_backup_days"]["default"] >= 7
    params = {_one(p["name"]): _one(p["value"]) for p in tf["res"][("aws_db_parameter_group", "pg16")]["parameter"]}
    assert params["rds.force_ssl"] == "1"
    sg = tf["res"][("aws_security_group", "db")]
    assert all("cidr_blocks" not in i for i in sg["ingress"])            # only from the app's own security groups


def test_bucket_is_private_versioned_locked_and_tls_only(tf):
    r = tf["res"]
    assert r[("aws_s3_bucket", "files")]["object_lock_enabled"] is True
    pab = r[("aws_s3_bucket_public_access_block", "files")]
    assert all(pab[k] is True for k in ("block_public_acls", "block_public_policy", "ignore_public_acls",
                                        "restrict_public_buckets"))
    assert _one(r[("aws_s3_bucket_versioning", "files")]["versioning_configuration"])["status"] == "Enabled"
    sse = _one(_one(r[("aws_s3_bucket_server_side_encryption_configuration", "files")]["rule"])
               ["apply_server_side_encryption_by_default"])
    assert sse["sse_algorithm"] == "aws:kms"
    lock = _one(_one(r[("aws_s3_bucket_object_lock_configuration", "files")]["rule"])["default_retention"])
    assert lock["mode"] == "GOVERNANCE"
    prefixes = [_one(x["filter"]).get("prefix") for x in r[("aws_s3_bucket_lifecycle_configuration", "files")]["rule"]]
    assert "incoming/" in prefixes


def test_load_balancer_is_https_only_and_hides_metrics(tf):
    r = tf["res"]
    assert r[("aws_lb_listener", "https")]["ssl_policy"].startswith("ELBSecurityPolicy-TLS13")
    assert _one(r[("aws_lb_listener", "http")]["default_action"])["type"] == "redirect"
    rule = r[("aws_lb_listener_rule", "no_metrics")]
    assert "/metrics" in _one(_one(rule["condition"])["path_pattern"])["values"]
    assert _one(r[("aws_lb_target_group", "web")]["health_check"])["path"] == "/readyz"


def test_tasks_keep_secrets_out_of_plain_environment(tf):
    loc = tf["locals"]
    secretish = re.compile(r"PASSWORD|SECRET$|TOKEN|DATABASE_URL|API_KEY")
    assert not [e["name"] for e in loc["env"] if secretish.search(e["name"])]
    assert "RL_DATABASE_URL" in {s_["name"] for s_ in loc["secrets"]}
    for key in ("web_containers", "worker_containers", "migrate_containers", "drill_containers"):
        app = loc[key][0]
        env = app.get("environment")
        extra = re.findall(r'name\s*=\s*"([A-Z_]+)"', env) if isinstance(env, str) else [e["name"] for e in env]
        assert not [n for n in extra if secretish.search(n)], (key, extra)
        assert app["readonlyRootFilesystem"] is True and app["user"] == "10001", key
    assert "RL_NO_WORKERS" in loc["web_containers"][0]["environment"]
    assert loc["worker_containers"][0]["command"][-3:] == ["worker", "--metrics-port", "9100"]
    migrate_secrets = json.dumps(loc["migrate_containers"][0]["secrets"])
    assert "owner_db" in migrate_secrets and "app_db" not in migrate_secrets


def test_drill_is_scheduled_monthly_and_alarmed(tf):
    r = tf["res"]
    assert r[("aws_scheduler_schedule", "restore_drill")]["schedule_expression"] == "cron(0 6 1 * ? *)"
    assert r[("aws_cloudwatch_metric_alarm", "restore_drill")]["metric_name"] == "RestoreDrillSuccess"
    assert "alerts.yml" in r[("aws_prometheus_rule_group_namespace", "slo")]["data"]


def test_image_runs_as_a_user_with_a_health_check():
    d = (ROOT / "Dockerfile").read_text()
    assert re.search(r"^USER rl$", d, re.M) and "HEALTHCHECK" in d and "RL_HOSTED=1" in d
    assert not re.search(r"^ADD\s+https?://", d, re.M)
    assert re.search(r"pip install .*--require-hashes.*requirements-hosted\.lock", d)   # exact, hash-checked versions
    stages = re.findall(r"^FROM (\S+)", d, re.M)
    assert all(":" in s and not s.endswith(":latest") for s in stages)


def test_lock_files_pin_and_hash_everything():
    for f in ("requirements.lock", "requirements-hosted.lock", "requirements-dev.lock"):
        text = (ROOT / f).read_text()
        pins = re.findall(r"^([A-Za-z0-9_.-]+)==\S+", text, re.M)
        assert len(pins) > 20, f
        blocks = re.split(r"^(?=[A-Za-z0-9_.-]+==)", text, flags=re.M)[1:]
        assert all("--hash=sha256:" in b for b in blocks), f
    hosted = (ROOT / "requirements-hosted.lock").read_text()
    for need in ("fastapi", "psycopg", "boto3", "pypdf"):
        assert re.search(rf"^{need}==", hosted, re.M), need
