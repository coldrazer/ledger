<div align="center">

![Receipt Ledger](.github/banner.jpg)

</div>

# Receipt Ledger

Turn a messy folder of receipts and invoices into a reimbursement packet that proves what work cost.

![Dashboard](docs/screenshots/dashboard.png)
![Workspace](docs/screenshots/workspace.png)
![Review queue](docs/screenshots/review.png)
![Settings AI](docs/screenshots/settings-ai.png)

**Authors:** main author **Apex Studio**; co-author **Muse Ember** (Meta's model) for the hackathon add-on — every Ember module opens with a Muse Ember author line and commits carry the `Co-authored-by: Muse Ember <info@apexstudiollc.com>` trailer.

Two ways to run it, from one codebase:

- **On your Mac (offline app):** a local app with a SQLite database, a dashboard at http://127.0.0.1:8787, a CLI for every recurring job, and optional AI that reads receipts, searches by meaning and can operate the ledger for you. No server, no account — data lives in `~/ReceiptLedger`.
- **Hosted (many organizations):** PostgreSQL with row-level security between customers, S3 for files, separate web/worker services, metrics, traces, alerts and runbooks, all described in `deploy/` Terraform.

## Start

```bash
./run.sh            # first run creates .venv, installs deps, opens http://127.0.0.1:8787
```

Needs Python 3.10+. Set `RL_HOME` to move the data folder. On first run the **onboarding wizard** opens: pick **Personal** or **Business**, then your name, company, currency, PIN — and connect the AI:

1. Choose a provider: **Muse Ember (Meta Model API)** or **Gemini (Google)**.
2. Paste the key (or set `MODEL_API_KEY` for Ember / `GEMINI_API_KEY` for Gemini) and press **Check connection**. The green light confirms you're connected; the model picker fills from your account (`muse-ember-1.0` default for Ember).
3. Set reading behaviour, first project, watch folder, date format, receipt prefix, FX/split/memo toggles, and theme — everything else lives in Settings later.

Keys are stored in the macOS Keychain (or the settings table elsewhere), never in exports. To start at login: `.venv/bin/python rl.py install-agent` (`uninstall-agent` to remove). The web app ships prebuilt in `receipt_ledger/static/app`; to change it, `cd web && npm ci && npm run build` (Vite, React 19, TypeScript).

## The workspace

- **Dashboard:** glass folders per category (drop files on one to file them there), totals, projects.
- **Workspace:** document left (zoom, pan, rotate, redact; the box for the field you're on lights up), ledger + inspector right. Tabs: All, Needs review, Unverified, Math errors, Duplicates, Verified, Excluded. Keyboard: `J`/`K` move, `⌘/Ctrl+Enter` verify-and-next, `⌘K` palette, `?` keys.
- **Lines:** receipts (vendor, date, tax/tip/fees, currency, card last-4), mileage (IRS rates by date: 72.5¢ to June 30 2026, 76¢ from July 1), per diem, and declared missing receipts (need a reason). Splits between categories/personal, duplicates (same file, same details, look-alike photos), multi-receipt PDFs split into separate lines.
- **Reviewer exception queue:** `GET /api/review/exceptions` — unverified lines with reasons, biggest dollars first. Verify once and they leave the queue.
- **Packets:** sealed versions (REC-### numbers frozen at submission), PDF stamping every original with its SHA-256 and bookmarks per line, ZIP with originals + `manifest.json` + seal, Excel/CSV/QuickBooks/Xero exports. `GET /api/projects/{pid}/versions/{v}/proof` returns the signer record (submitter/decider, timestamps, seal, per-line hashes + original SHAs). Business flow: review → approve/return → record payment. Hash-chained audit log; `rl verify packet.zip` re-checks any packet; `GET /api/audit/export` downloads it as CSV.
- **Capture:** uploads (folders too), watched folder, Gmail IMAP, forwarded email via signed webhook (reply-to-thread filing), phone camera over Wi-Fi with a blur gate (`POST /api/capture/check`).
- **Settings:** organization, team + Meta SSO, categories/cost codes, inbound email, packets/policy, rates, capture, AI (provider, models, confidence, usage, spend, trace), jobs/switches, data/backups. Themes: glass (deep green, default) and editorial (paper white), light/dark follows system.

## AI: providers, metering, and the budget

The provider is resolved through one module so the product build and hackathon build share code:

| | Gemini (product build) | Muse Ember (hackathon) |
|---|---|---|
| Client | `receipt_ledger/gemini.py` | `receipt_ledger/ember.py` (Meta Model API, `https://api.meta.ai/v1`) |
| Switch | `ai_provider` setting | `rl trace export` → `spend_trace.json` |
| Reading | fields + confidence + box per page | same shape, `muse-ember-1.0` |
| Cost brake | `ai_daily_page_cap` (pages/day) | budget governor, integer micros |

- **Gemini defaults:** `gemini-3.8-flash` reading/pilot, `gemini-3.5-flash-lite` fallback, `gemini-embedding-2` for meaning search. Every read returns fields with confidence and a box; fields under 90% are flagged; your edits are never overwritten.
- **Ember:** base URL `https://api.meta.ai/v1`, model `muse-ember-1.0`. Meaning search is off (the Meta catalog has no embedding model) — nothing falls back to Google. Rates default to $0.10 / $0.004 / $0.50 per million tokens (tripled above 200k input tokens).
- **Governor:** `receipt_ledger/governor.py` + `spend_ledger` reserve/settle on every Ember call. Soft stop $8.00 pauses, hard stop $9.50 refuses, ceiling $10.00 is a database CHECK. A settlement that crosses a threshold still writes; orphans settle at the full estimate on startup. `GET /api/spend`, `GET /api/spend/trace`, `rl trace export` (complete-or-refuse, never truncated).
- **Submission mode** (`RL_SUBMISSION=1`): Ember forced, Gemini blocked, `RL_AI_FALLBACK_BASE_URL` fallback disabled, governor is the brake (page cap does not apply).
- **Pricing:** Gemini calls cost at Google's published price on the day (Jan 2027 step-up lands automatically) or your own price (`ai_prices`). A model with neither is *unpriced*, never free. `GET /api/usage` shows per-page cost; `GET /api/alerts/cost` flags today > 5× the 28-day median.
- **AI control:** Off / Assist / Pilot (Pilot still asks before delete/submit/pay). No AI can approve/return/pay; every action is logged as `ai:<model>|user:<you>`. Terminal: `rl ai "find lines with no business purpose"`. MCP: `rl mcp`. REST: `/api/docs` with a token from Settings → AI.

## Optional: offline OCR and PDF pre-pass

Separate from the API path — install only if you want them (`pip install -r requirements-ocr.txt`):

- **PaddleOCR offline fallback** (`receipt_ledger/paddle_fallback.py`): separate, OCR-only. When the API key fails (401/402/403/429/billing) or is missing, `ai.read` falls back to local OCR and records the extraction as `paddle-ocr (offline)` with low-confidence fields. Never in submission mode. Status at `GET /api/ai/status` → `offline_ocr`.
- **Docling PDF pre-pass** (`receipt_ledger/docling_adapter.py`): layout-aware extraction used in `vault.pdf_text` / sandbox autotext only when `pypdf` text is thin. The app runs without Docling.

Vector search uses [sqlite-vec](https://github.com/asg017/sqlite-vec) on SQLite and [pgvector](https://github.com/pgvector/pgvector) on PostgreSQL (`vectors.py`, dual-write from `embed_missing`, index-first search with brute-force fallback). Sign-in uses [Authlib](https://github.com/authlib/authlib) Facebook Login (`/api/auth/sso/start|callback`).

## Command line

`rl` is `.venv/bin/python rl.py` (or `python -m receipt_ledger`):

```bash
rl import                    # watched folders + email; reading is queued
rl jobs drain                # run what's queued (pause|resume|replay|list too)
rl ingest ~/Downloads/receipts
rl reconcile ~/Downloads/chase.csv
rl export 3 --format zip     # zip | pdf | xlsx | quickbooks3 | quickbooks4 | xero | generic
rl verify packet.zip
rl backup --full --verify    # and: rl restore-drill, rl audit, rl retention [--apply]
rl trace export              # spend_trace.json from spend_ledger
rl usage                     # AI usage, cost per page, Ember spend
rl corrections               # where people fixed what the reader found
rl bench run --set bench/golden --reader simulated
rl flags                     # runtime switches
```

Duty scripts `scripts/daily.sh|weekly.sh|monthly.sh` run the recurring jobs without an agent (see `scripts/README.md`).

## Tests

```bash
pip install --require-hashes --no-deps -r requirements-dev.lock
python -m pytest -q                          # SQLite
RL_TEST_PG=1 python -m pytest -q             # whole suite on PostgreSQL 16 as the restricted role
RL_E2E=1 python -m pytest tests/test_browser.py   # Playwright + Chrome walkthrough
scripts/lock.sh --check                      # lockfiles up to date (CI)
```

The suite covers money (property-based), DB guards, concurrency/fault injection, export safety, packet immutability, tenant isolation over HTTP, S3 (moto), metrics/traces, feature flags, schema steps, alert rules/runbooks, Terraform safety. Stand-ins: `tests/fake_gemini.py` and `tests/fake_ember.py` (also handy for demos on a port).

## Hosted

`deploy/terraform`: VPC, RDS PostgreSQL 16 PITR, versioned KMS S3, ECS Fargate web/worker, ALB TLS 1.3, Secrets Manager, Prometheus + Alertmanager → SNS, monthly restore drill. Every tenant table is row-level-security isolated (`app.org_id`); the app connects as `rl_app` and can't bypass. Settings that can reach the network (AI base URLs, watch folders, LAN) are locked on hosted. What to do when an alert fires: `docs/runbooks/` (`docs/slo.md` has targets).

The Terraform tree describes the product deployment and is not part of the hackathon submission.

## Security notes

- Mac app binds `127.0.0.1`; phone access is HTTPS with a local cert + PIN. Mutating requests need the `x-rl` header (CSRF); unknown Hosts refused.
- PINs/passwords: PBKDF2-SHA256, 600k rounds, rehashed on sign-in; session/API tokens stored hashed. Hosted: email confirm/reset/invite, identical answers whether or not the account exists. Throttle doubles after the 5th miss.
- Roles: only reviewers/admins/owners record payments/exchange rates; you can't reset someone at/above your role; submitters see only their rows.
- The AI asks before changing money or verifying, even in pilot, and treats document text as data, not instructions. Uploads are parsed in a separate process (stdin only, empty folder, audit-hook jail, network namespace where available). Card numbers are masked in logs.
