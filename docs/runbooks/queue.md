# The job queue

Alerts: `FastLaneLagging`, `BulkLaneLagging`, `WorkersStuck`, `DeadLettersGrowing`, `LanePausedForEveryone`,
`UploadToReadySlow`.

**Look first.** `rl jobs` (counts by lane and status), `rl jobs list --status dead` (the last errors), the worker
service's CPU and running task count, and `OcrErrorRateHigh` (most lag is a slow or failing provider; if it is
firing, go to [ocr-failover.md](ocr-failover.md)).

**Lag with healthy workers:** scale the worker service up (`desired_count`); the bulk lane never blocks the fast one.

**Stuck jobs** (running far longer than any job should): a worker died holding them. Restarting the worker service
puts them back on the queue (`recover_stale` runs at start); each job runs at most once more.

**Dead letters growing:** read the errors (`rl jobs list --status dead`). Fix the cause first, then replay them:
`rl jobs replay --all --kind read` (every organization's dead read jobs; leave out `--kind` for all kinds).

**Stop work without losing it:** `rl jobs pause --all [--lane fast|bulk]` (needs the schema owner's connection);
everything queued waits. `rl jobs resume --all` to carry on. `rl jobs drain` runs what's due in the current process.
An organization can pause its own work in Settings → Jobs; `LanePausedForEveryone` fires only for operator pauses.
