# Restoring data

## Hosted (PostgreSQL)

The database has point-in-time recovery (`backup_retention_period` in deploy/terraform/database.tf); the bucket keeps
every version of every object, and object lock protects them for 35 days.

1. **Restore the database to a new instance** at a moment before the damage:
   `aws rds restore-db-instance-to-point-in-time --source-db-instance-identifier receipt-ledger
   --target-db-instance-identifier receipt-ledger-restored --restore-time <UTC time> --db-subnet-group-name <private>`
2. **Check it before use:** `rl restore-drill --database-url <owner URL of the restored instance>`. It checks the
   schema version, every organization's audit chain, row counts, and a sample of stored files and packets.
3. **Switch over:** point the `database_url` secrets at the restored instance and redeploy, or copy the affected
   organization's rows across with the schema owner's connection (row-level security applies to the owner too:
   `SET app.org_id = '<id>'` first).
4. **Objects:** a deleted or overwritten file comes back from its previous version
   (`aws s3api list-object-versions --bucket <bucket> --prefix vault/...`).

The monthly drill (deploy/scripts/monthly_restore_drill.py, scheduled in deploy/terraform/drill.tf) does steps 1-2 on
its own, deletes the instance, and alarms (`RestoreDrillFailed`) if anything was wrong.

## Mac app (SQLite)

`rl backup --full` makes a backup with the files; `rl restore-drill` restores the latest into a scratch copy and
checks it. To restore: quit the app, copy the backup's `ledger.db` over the data folder's, start the app.
