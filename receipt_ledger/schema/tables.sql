-- Receipt Ledger schema v2, shared by SQLite (the Mac app) and PostgreSQL (the hosted service).
-- {{PK}}, {{ORG}} and {{BLOB}} are filled in per database (db.schema_sql). Money is integer cents,
-- exchange and mileage rates are integer micros (x 1,000,000), quantities like miles are thousandths.
-- Dates are 'YYYY-MM-DD' text and timestamps ISO-8601 UTC text, so both databases compare them the same way.
-- Tenant tables carry org_id; PostgreSQL enforces it with row-level security (postgres_extra.sql).

CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

-- ---------------------------------------------------------------- system tables (no row-level security)
CREATE TABLE IF NOT EXISTS organizations(
  id {{PK}},
  name TEXT NOT NULL,
  slug TEXT UNIQUE,
  mode TEXT NOT NULL DEFAULT 'personal' CHECK(mode IN ('personal','business')),
  inbound_token TEXT UNIQUE,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS users(
  id {{PK}},
  name TEXT NOT NULL,
  email TEXT UNIQUE,
  password_hash TEXT,
  pin_hash TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS memberships(
  org_id BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL DEFAULT 'submitter' CHECK(role IN ('owner','admin','submitter','reviewer')),
  active INTEGER NOT NULL DEFAULT 1,
  deactivated_at TEXT,
  created_at TEXT,
  PRIMARY KEY(org_id, user_id)
);

CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY,
  user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  org_id BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  created_at TEXT,
  expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens(
  token_hash TEXT PRIMARY KEY,
  org_id BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
  label TEXT,
  created_at TEXT,
  last_used_at TEXT
);

CREATE TABLE IF NOT EXISTS jobs(
  id {{PK}},
  org_id BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  lane TEXT NOT NULL DEFAULT 'fast' CHECK(lane IN ('fast','bulk')),
  status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','done','failed','dead','cancelled')),
  priority INTEGER NOT NULL DEFAULT 5,
  payload TEXT NOT NULL DEFAULT '{}',
  entry_id BIGINT,
  project_id BIGINT,
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 5,
  run_after TEXT NOT NULL,
  locked_by TEXT,
  locked_at TEXT,
  last_error TEXT,
  result TEXT,
  correlation_id TEXT,
  idempotency_key TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  UNIQUE(org_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS ix_jobs_due ON jobs(status, lane, run_after);
CREATE INDEX IF NOT EXISTS ix_jobs_entry ON jobs(entry_id);

CREATE TABLE IF NOT EXISTS fx_rates(
  day TEXT NOT NULL,
  base TEXT NOT NULL,
  quote TEXT NOT NULL,
  rate_micros BIGINT NOT NULL CHECK(rate_micros > 0),
  source TEXT NOT NULL DEFAULT 'ecb',
  fetched_at TEXT,
  PRIMARY KEY(day, base, quote, source)
);

-- ---------------------------------------------------------------- tenant tables
CREATE TABLE IF NOT EXISTS settings(
  {{ORG}},
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  secret INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT,
  PRIMARY KEY(org_id, key)
);

CREATE TABLE IF NOT EXISTS categories(
  id {{PK}},
  {{ORG}},
  key TEXT NOT NULL,
  name TEXT NOT NULL,
  color TEXT NOT NULL DEFAULT '#e6f5c8',
  sort INTEGER NOT NULL DEFAULT 0,
  gl_code TEXT,
  keywords TEXT,
  default_reimbursable INTEGER NOT NULL DEFAULT 1,
  archived_at TEXT,
  UNIQUE(org_id, key)
);

CREATE TABLE IF NOT EXISTS projects(
  id {{PK}},
  {{ORG}},
  title TEXT NOT NULL,
  client_name TEXT,
  purpose TEXT,
  base_currency TEXT NOT NULL DEFAULT 'USD',
  status TEXT NOT NULL DEFAULT 'draft'
    CHECK(status IN ('draft','ready_for_review','approved_locked','returned','paid','archived')),
  submitter_id BIGINT REFERENCES users(id),
  reviewer_id BIGINT REFERENCES users(id),
  email_token TEXT UNIQUE,
  rec_seq BIGINT NOT NULL DEFAULT 0,
  submitted_once INTEGER NOT NULL DEFAULT 0,
  locked_at TEXT,
  locked_by BIGINT REFERENCES users(id),
  payment_complete INTEGER NOT NULL DEFAULT 0,
  row_version BIGINT NOT NULL DEFAULT 1,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS source_files(
  id {{PK}},
  {{ORG}},
  sha256 TEXT NOT NULL,
  storage_key TEXT NOT NULL,
  mime TEXT,
  size BIGINT,
  original_name TEXT,
  ingest_channel TEXT NOT NULL DEFAULT 'upload'
    CHECK(ingest_channel IN ('upload','folder','email','phone','api','sample','webhook','derived')),
  uploaded_by BIGINT REFERENCES users(id),
  dhash TEXT,
  text TEXT,
  pages INTEGER,
  width INTEGER,
  height INTEGER,
  has_thumb INTEGER NOT NULL DEFAULT 0,
  scan_status TEXT NOT NULL DEFAULT 'clean' CHECK(scan_status IN ('clean','unscanned','infected')),
  created_at TEXT,
  UNIQUE(org_id, sha256)
);

CREATE TABLE IF NOT EXISTS document_pages(
  id {{PK}},
  {{ORG}},
  file_sha TEXT NOT NULL,
  page_no INTEGER NOT NULL,
  width INTEGER,
  height INTEGER,
  rotation INTEGER NOT NULL DEFAULT 0 CHECK(rotation IN (0,90,180,270)),
  dpi INTEGER,
  skew REAL,
  image_key TEXT,
  text TEXT,
  created_at TEXT,
  UNIQUE(org_id, file_sha, page_no)
);

CREATE TABLE IF NOT EXISTS ledger_entries(
  id {{PK}},
  {{ORG}},
  project_id BIGINT REFERENCES projects(id),
  rec_no INTEGER,
  kind TEXT NOT NULL DEFAULT 'receipt' CHECK(kind IN ('receipt','mileage','per_diem','missing')),
  file_sha TEXT,
  display_sha TEXT,
  vendor TEXT,
  vendor_norm TEXT,
  txn_date TEXT,
  currency TEXT NOT NULL DEFAULT 'USD',
  subtotal_cents BIGINT,
  tax_cents BIGINT,
  tip_cents BIGINT,
  fee_cents BIGINT,
  total_cents BIGINT NOT NULL DEFAULT 0 CHECK(total_cents >= 0),
  fx_rate_micros BIGINT CHECK(fx_rate_micros IS NULL OR fx_rate_micros > 0),
  fx_date TEXT,
  fx_source TEXT,
  amount_cents BIGINT NOT NULL DEFAULT 0 CHECK(amount_cents >= 0),
  payment_method TEXT,
  card_last4 TEXT,
  invoice_no TEXT,
  reference_code TEXT,
  category_key TEXT,
  work_tag TEXT,
  purpose TEXT,
  attendees TEXT,
  note TEXT,
  justification TEXT,
  missing_reason TEXT,
  reimbursable INTEGER NOT NULL DEFAULT 1,
  miles_milli BIGINT,
  rate_micros BIGINT,
  origin TEXT,
  destination TEXT,
  days_milli BIGINT,
  location TEXT,
  source TEXT,
  source_ref TEXT,
  ai_state TEXT NOT NULL DEFAULT 'none' CHECK(ai_state IN ('none','queued','running','done','error','skipped')),
  ai_error TEXT,
  ai_model TEXT,
  ai_meta TEXT,
  user_edited TEXT NOT NULL DEFAULT '[]',
  verification_status TEXT NOT NULL DEFAULT 'unverified'
    CHECK(verification_status IN ('unverified','needs_review','verified')),
  verified_by BIGINT REFERENCES users(id),
  verified_at TEXT,
  math_status TEXT NOT NULL DEFAULT 'incomplete' CHECK(math_status IN ('ok','mismatch','incomplete')),
  redactions TEXT NOT NULL DEFAULT '[]',
  not_dup INTEGER NOT NULL DEFAULT 0,
  created_by BIGINT REFERENCES users(id),
  deleted_at TEXT,
  row_version BIGINT NOT NULL DEFAULT 1,
  created_at TEXT,
  updated_at TEXT,
  UNIQUE(project_id, rec_no),
  CHECK(kind <> 'missing' OR length(trim(coalesce(missing_reason, ''))) > 0)
);
CREATE INDEX IF NOT EXISTS ix_entries_project ON ledger_entries(project_id);
CREATE INDEX IF NOT EXISTS ix_entries_date ON ledger_entries(txn_date);
CREATE INDEX IF NOT EXISTS ix_entries_file ON ledger_entries(file_sha);
CREATE INDEX IF NOT EXISTS ix_entries_status ON ledger_entries(verification_status, deleted_at);
CREATE INDEX IF NOT EXISTS ix_entries_vendor ON ledger_entries(vendor_norm, txn_date);

CREATE TABLE IF NOT EXISTS entry_page_links(
  {{ORG}},
  entry_id BIGINT NOT NULL REFERENCES ledger_entries(id) ON DELETE CASCADE,
  ord INTEGER NOT NULL,
  file_sha TEXT NOT NULL,
  page_no INTEGER NOT NULL,
  PRIMARY KEY(entry_id, ord)
);
CREATE INDEX IF NOT EXISTS ix_links_file ON entry_page_links(file_sha, page_no);

CREATE TABLE IF NOT EXISTS extractions(
  id {{PK}},
  {{ORG}},
  entry_id BIGINT REFERENCES ledger_entries(id) ON DELETE SET NULL,
  file_sha TEXT,
  job_id BIGINT,
  model TEXT,
  raw_json TEXT NOT NULL,
  fields_json TEXT,
  latency_ms INTEGER,
  tokens_in INTEGER,
  tokens_out INTEGER,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_extractions_entry ON extractions(entry_id);

CREATE TABLE IF NOT EXISTS entry_fields(
  id {{PK}},
  {{ORG}},
  entry_id BIGINT NOT NULL REFERENCES ledger_entries(id) ON DELETE CASCADE,
  field TEXT NOT NULL,
  value TEXT,
  confidence REAL,
  page_no INTEGER,
  x REAL, y REAL, w REAL, h REAL,
  source TEXT NOT NULL DEFAULT 'ai' CHECK(source IN ('ai','user','rule')),
  extraction_id BIGINT,
  updated_at TEXT,
  UNIQUE(entry_id, field)
);

CREATE TABLE IF NOT EXISTS ledger_allocations(
  id {{PK}},
  {{ORG}},
  entry_id BIGINT NOT NULL REFERENCES ledger_entries(id) ON DELETE CASCADE,
  allocation_type TEXT NOT NULL DEFAULT 'business' CHECK(allocation_type IN ('business','personal','excluded')),
  category_key TEXT,
  work_tag TEXT,
  amount_cents BIGINT NOT NULL CHECK(amount_cents > 0),
  note TEXT,
  ord INTEGER NOT NULL DEFAULT 0,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_alloc_entry ON ledger_allocations(entry_id);

CREATE TABLE IF NOT EXISTS duplicate_flags(
  id {{PK}},
  {{ORG}},
  entry_id BIGINT NOT NULL REFERENCES ledger_entries(id) ON DELETE CASCADE,
  other_id BIGINT NOT NULL REFERENCES ledger_entries(id) ON DELETE CASCADE,
  match_type TEXT NOT NULL CHECK(match_type IN ('same_file','same_details','look_alike','similar')),
  score REAL,
  status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','dismissed','confirmed')),
  resolved_by BIGINT REFERENCES users(id),
  resolved_at TEXT,
  created_at TEXT,
  UNIQUE(entry_id, other_id, match_type)
);
CREATE INDEX IF NOT EXISTS ix_dups_other ON duplicate_flags(other_id);

CREATE TABLE IF NOT EXISTS entry_search(
  entry_id BIGINT PRIMARY KEY REFERENCES ledger_entries(id) ON DELETE CASCADE,
  {{ORG}},
  body TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_versions(
  id {{PK}},
  {{ORG}},
  project_id BIGINT NOT NULL REFERENCES projects(id),
  version INTEGER NOT NULL,
  seal TEXT NOT NULL,
  audit_head TEXT,
  total_cents BIGINT NOT NULL,
  entry_count INTEGER NOT NULL,
  snapshot TEXT NOT NULL,
  submitted_by BIGINT,
  submitted_at TEXT,
  decision TEXT CHECK(decision IS NULL OR decision IN ('approved','returned')),
  decided_by BIGINT,
  decided_at TEXT,
  decision_note TEXT,
  UNIQUE(project_id, version)
);

CREATE TABLE IF NOT EXISTS packet_entry_snapshots(
  id {{PK}},
  {{ORG}},
  project_id BIGINT NOT NULL REFERENCES projects(id),
  version INTEGER NOT NULL,
  entry_id BIGINT NOT NULL,
  rec_no INTEGER,
  line_hash TEXT NOT NULL,
  snapshot TEXT NOT NULL,
  UNIQUE(project_id, version, entry_id)
);

CREATE TABLE IF NOT EXISTS packets(
  id {{PK}},
  {{ORG}},
  project_id BIGINT NOT NULL REFERENCES projects(id),
  version INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','building','ready','failed')),
  job_id BIGINT,
  pdf_sha TEXT,
  zip_sha TEXT,
  pdf_pages INTEGER,
  entry_count INTEGER,
  total_cents BIGINT,
  seal TEXT,
  error TEXT,
  built_by BIGINT,
  approved_by BIGINT,
  created_at TEXT,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_packets_project ON packets(project_id, version);

CREATE TABLE IF NOT EXISTS audit_events(
  id {{PK}},
  {{ORG}},
  ts TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  entity TEXT,
  entity_id BIGINT,
  data TEXT,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL,
  correlation_id TEXT
);
CREATE INDEX IF NOT EXISTS ix_audit_entity ON audit_events(entity, entity_id);

CREATE TABLE IF NOT EXISTS comments(
  id {{PK}},
  {{ORG}},
  project_id BIGINT REFERENCES projects(id) ON DELETE CASCADE,
  entry_id BIGINT REFERENCES ledger_entries(id) ON DELETE CASCADE,
  user_id BIGINT REFERENCES users(id),
  body TEXT NOT NULL,
  resolved INTEGER NOT NULL DEFAULT 0,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS payouts(
  id {{PK}},
  {{ORG}},
  project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  amount_cents BIGINT NOT NULL CHECK(amount_cents > 0),
  paid_on TEXT,
  reference TEXT,
  note TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS statements(
  id {{PK}},
  {{ORG}},
  name TEXT,
  file_sha TEXT,
  columns TEXT,
  imported_at TEXT
);

CREATE TABLE IF NOT EXISTS statement_lines(
  id {{PK}},
  {{ORG}},
  statement_id BIGINT NOT NULL REFERENCES statements(id) ON DELETE CASCADE,
  txn_date TEXT,
  description TEXT,
  amount_cents BIGINT NOT NULL,
  entry_id BIGINT REFERENCES ledger_entries(id) ON DELETE SET NULL,
  match_score REAL,
  status TEXT NOT NULL DEFAULT 'unmatched' CHECK(status IN ('unmatched','matched','ignored','missing'))
);
CREATE INDEX IF NOT EXISTS ix_lines_entry ON statement_lines(entry_id);

CREATE TABLE IF NOT EXISTS policies(
  id {{PK}},
  {{ORG}},
  kind TEXT NOT NULL,
  category_key TEXT,
  amount_cents BIGINT,
  value TEXT,
  label TEXT,
  enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS imports(
  id {{PK}},
  {{ORG}},
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  file_sha TEXT,
  entry_id BIGINT,
  created_at TEXT,
  UNIQUE(org_id, source, ref)
);

CREATE TABLE IF NOT EXISTS embeddings(
  entry_id BIGINT PRIMARY KEY REFERENCES ledger_entries(id) ON DELETE CASCADE,
  {{ORG}},
  model TEXT,
  dims INTEGER,
  text_hash TEXT,
  vec {{BLOB}}
);

CREATE TABLE IF NOT EXISTS ai_conversations(
  id TEXT PRIMARY KEY,
  {{ORG}},
  user_id BIGINT,
  contents TEXT NOT NULL,
  transcript TEXT NOT NULL DEFAULT '[]',
  pending TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS idempotency_keys(
  {{ORG}},
  key TEXT NOT NULL,
  method TEXT NOT NULL,
  path TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  status_code INTEGER,
  response TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(org_id, key)
);

CREATE TABLE IF NOT EXISTS metering(
  {{ORG}},
  day TEXT NOT NULL,
  project_id BIGINT NOT NULL DEFAULT 0,
  kind TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT '',
  calls BIGINT NOT NULL DEFAULT 0,
  failures BIGINT NOT NULL DEFAULT 0,
  pages BIGINT NOT NULL DEFAULT 0,
  tokens_in BIGINT NOT NULL DEFAULT 0,
  tokens_out BIGINT NOT NULL DEFAULT 0,
  cost_micros BIGINT NOT NULL DEFAULT 0,
  latency_ms BIGINT NOT NULL DEFAULT 0,
  PRIMARY KEY(org_id, day, project_id, kind, model)
);

-- Muse Ember (Meta Model API) spend ledger for the hackathon $10 cap (addon.md item 3).
-- One append-only row per call: inserted as 'reserved' (cost = estimate), then settled in place.
-- UPDATE only moves reserved -> settled; DELETE is refused by trigger. The CHECK makes the
-- $10.00 ceiling uncrossable even if the governor has a bug. Money is integer micro-dollars.
CREATE TABLE IF NOT EXISTS spend_ledger(
  id {{PK}},
  {{ORG}},
  ts TEXT NOT NULL,
  call_id TEXT NOT NULL UNIQUE,
  model TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT '',
  project_id BIGINT NOT NULL DEFAULT 0,
  estimate_tokens BIGINT NOT NULL DEFAULT 0,
  prompt_tokens BIGINT NOT NULL DEFAULT 0,
  cached_tokens BIGINT NOT NULL DEFAULT 0,
  output_tokens BIGINT NOT NULL DEFAULT 0,
  rate_snapshot TEXT NOT NULL DEFAULT '{}',
  cost_micros BIGINT NOT NULL DEFAULT 0 CHECK(cost_micros >= 0 AND cost_micros <= 10000000),
  estimate_cost_micros BIGINT NOT NULL DEFAULT 0 CHECK(estimate_cost_micros >= 0 AND estimate_cost_micros <= 10000000),
  prompt TEXT,
  prompt_hash TEXT,
  status TEXT NOT NULL DEFAULT 'reserved' CHECK(status IN ('reserved','settled')),
  latency_ms BIGINT,
  error TEXT
);
CREATE INDEX IF NOT EXISTS ix_spend_ts ON spend_ledger(ts);
CREATE INDEX IF NOT EXISTS ix_spend_status ON spend_ledger(status);
