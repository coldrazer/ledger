# API 5xx errors

Alerts: `ApiErrorBudgetFastBurn`, `ApiErrorBudgetSlowBurn`.

1. Which routes: `sum by (route, status) (rate(rl_http_requests_total{status=~"5.."}[5m]))`. Logs are JSON lines with
   `correlation_id` and `trace_id`; follow one failing request in the traces.
2. **Just deployed?** Roll back to the previous image ([deploy.md](deploy.md)); the schema is additive.
3. **Database:** RDS CPU, connections and free storage alarms. "The database refused a change the app is allowed to
   make" in a response means the app role lost a grant: run `rl migrate --app-role rl_app` as the schema owner.
4. **Storage:** S3 errors in the logs; the bucket policy only accepts TLS and the task role.
5. **One organization only?** Their data may trip a bug: find the correlation id, reproduce on staging.
