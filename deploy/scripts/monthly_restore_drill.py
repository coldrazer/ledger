"""Monthly restore drill (spec item 99): restore production to a point in time on a throwaway instance, check it with
`rl restore-drill`, report the result to CloudWatch, and delete the instance whatever happened.

Run by the scheduled ECS task in deploy/terraform/drill.tf. Environment:
    RL_DRILL_SOURCE_DB      the production instance identifier
    RL_DRILL_SUBNET_GROUP   DB subnet group for the drill instance (the private subnets)
    RL_DRILL_SECURITY_GROUP security group that lets this task reach it
    RL_DRILL_OWNER_SECRET_ID   Secrets Manager id of the schema owner's credentials ({"username","password","dbname"})
    RL_DRILL_INSTANCE_CLASS optional (default db.t4g.medium)

    python deploy/scripts/monthly_restore_drill.py [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
from urllib.parse import quote


def drill(rds, secrets, cloudwatch, run_check, now=None, poll=30, timeout=3600) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    source = os.environ["RL_DRILL_SOURCE_DB"]
    target = f"{source}-drill-{now:%Y%m%d%H%M}"
    restore_time = now - dt.timedelta(minutes=10)   # a point well inside the PITR window
    result = {"target": target, "restore_time": restore_time.isoformat(), "ok": False}
    try:
        rds.restore_db_instance_to_point_in_time(
            SourceDBInstanceIdentifier=source, TargetDBInstanceIdentifier=target, RestoreTime=restore_time,
            DBSubnetGroupName=os.environ["RL_DRILL_SUBNET_GROUP"],
            VpcSecurityGroupIds=[os.environ["RL_DRILL_SECURITY_GROUP"]],
            DBInstanceClass=os.environ.get("RL_DRILL_INSTANCE_CLASS", "db.t4g.medium"), MultiAZ=False,
            PubliclyAccessible=False, DeletionProtection=False, Tags=[{"Key": "purpose", "Value": "restore-drill"}])
        deadline = time.monotonic() + timeout
        while True:
            inst = rds.describe_db_instances(DBInstanceIdentifier=target)["DBInstances"][0]
            if inst["DBInstanceStatus"] == "available":
                break
            if time.monotonic() > deadline:
                raise TimeoutError(f"{target} not available after {timeout}s")
            time.sleep(poll)
        cred = json.loads(secrets.get_secret_value(SecretId=os.environ["RL_DRILL_OWNER_SECRET_ID"])["SecretString"])
        ep = inst["Endpoint"]
        url = (f"postgresql://{quote(cred['username'], safe='')}:{quote(cred['password'], safe='')}@{ep['Address']}:{ep['Port']}/"
               f"{cred.get('dbname', 'receipt_ledger')}?sslmode=require")
        result["check"] = run_check(url)
        result["ok"] = bool(result["check"].get("ok"))
    except Exception as e:  # noqa: BLE001 — a failed drill is a result to report, then clean up
        result["error"] = f"{type(e).__name__}: {e}"
    finally:
        try:
            rds.delete_db_instance(DBInstanceIdentifier=target, SkipFinalSnapshot=True, DeleteAutomatedBackups=True)
        except Exception as e:  # noqa: BLE001
            result["cleanup_error"] = str(e)
        cloudwatch.put_metric_data(Namespace="ReceiptLedger", MetricData=[
            {"MetricName": "RestoreDrillSuccess", "Value": 1.0 if result["ok"] else 0.0, "Unit": "Count"}])
    return result


def _check(url) -> dict:
    r = subprocess.run([sys.executable, "-m", "receipt_ledger", "restore-drill", "--database-url", url],
                       capture_output=True, text=True)
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"ok": False, "problems": [r.stderr[-2000:] or r.stdout[-2000:]]}


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true", help="say what would happen, touch nothing")
    a = p.parse_args(argv)
    if a.dry_run:
        print(f"would restore {os.environ.get('RL_DRILL_SOURCE_DB')} to a point 10 minutes ago, check it, delete it")
        return 0
    import boto3
    res = drill(boto3.client("rds"), boto3.client("secretsmanager"), boto3.client("cloudwatch"), _check)
    print(json.dumps(res, indent=2, default=str))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
