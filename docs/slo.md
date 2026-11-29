# Service levels (hosted)

Targets for the hosted service (spec item 97), measured from the app's own Prometheus metrics (`/metrics`). The
rules that turn these into alerts are in `deploy/observability/alerts.yml`; each alert names its runbook.

| What | Target (30 days) | Measured by | Pages when |
|---|---|---|---|
| API availability | 99.5% of `/api/*` requests are not 5xx | `rl_http_requests_total` | the error budget burns 14.4× too fast (1 h and 5 min windows) |
| Upload to ready | 95% of files read and ready within 2 minutes | `rl_upload_ready_seconds` | p95 over 30 min is above 2 minutes for 15 min |
| Reading (OCR) errors | under 5% of Gemini calls fail | `rl_ai_requests_total` | 20% fail for 10 min |
| Packet builds | 99.5% succeed | `rl_packets_total` | success under 99.5% over 6 h (with at least 20 builds) |
| Queue | the fast lane's oldest due job waits under 5 minutes | `rl_queue_lag_seconds` | over 5 minutes for 10 min |

Also alerted on: the dead-letter list growing (`rl_queue_jobs{status="dead"}`), jobs stuck running
(`rl_jobs_stuck`), a lane paused for everyone for 2 hours (`rl_queue_paused`), and one organization's Gemini spend in
an hour exceeding five times its own hourly average for the past week and $2 (`rl_ai_spend_usd_total`), and any
call to a model with no price on file (`rl_ai_unpriced_calls_total`), because its cost would be missing. Restore
drills alarm in CloudWatch (`ReceiptLedger/RestoreDrillSuccess`).

Every span and log line carries `rl.correlation_id` (the request's `X-Request-ID`, handed to the jobs it queues),
`rl.org_id` and, where there is one, `rl.project_id`, so an alert can be followed to the exact request and stage.
