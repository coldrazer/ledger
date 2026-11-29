# Deploying a release

1. **Migrate first, as the schema owner** (a one-off task with `RL_DATABASE_URL` set to the owner's secret):
   `rl migrate --app-role rl_app`. It applies new schema steps and re-grants row access to the app's role.
2. **Roll out** the new image. Tasks only receive traffic once `/readyz` answers 200, which needs the schema the code
   expects, so a task that started before step 1 waits instead of serving errors.
3. Watch `ApiErrorBudgetFastBurn` and the fast lane's lag for 15 minutes. To roll back, deploy the previous image;
   the schema stays, because every step is additive.

## Schema changes: expand, then contract

Old and new code run side by side during a rollout, and workers finish jobs the old code queued. So a schema step may
only add: tables, nullable or defaulted columns, indexes. The test suite runs `migrate.lint_step` on every step and
fails on a drop, rename, type change, new `NOT NULL` without a default, or `TRUNCATE`.

To remove or reshape something: release 1 adds the new shape and writes both; release 2 stops reading the old one;
release 3 adds a step marked `contract = True` that drops it. Never combine those in one release.
