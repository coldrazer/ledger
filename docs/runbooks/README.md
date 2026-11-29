# Runbooks

Short, do-this-now pages for the hosted service. Commands run in a one-off task with the app's image
(`aws ecs run-task ... --overrides` with the command), using the app's database connection unless a page says to use
the schema owner's.

| Page | When |
|---|---|
| [deploy.md](deploy.md) | Shipping a release; schema changes (expand, then contract) |
| [queue.md](queue.md) | Lag, stuck jobs, dead letters, a lane left paused; upload-to-ready slow |
| [ocr-failover.md](ocr-failover.md) | Gemini failing or slow |
| [ocr-spend.md](ocr-spend.md) | One organization's reading spend jumps |
| [packet-rebuild.md](packet-rebuild.md) | A packet failed to build, or its files are missing |
| [api-errors.md](api-errors.md) | API 5xx errors |
| [restore.md](restore.md) | Restoring data; the monthly restore drill |
| [secrets.md](secrets.md) | Rotating a secret |
| [account-email.md](account-email.md) | Sign-up, reset or invitation emails not arriving |
