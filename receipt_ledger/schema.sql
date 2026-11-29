-- Receipt Ledger schema (SQLite). Money is stored in the home currency, rounded to cents.
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  secret INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  email TEXT,
  role TEXT NOT NULL DEFAULT 'member' CHECK(role IN ('owner','approver','member')),
  pin_hash TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT,
  expires_at TEXT
);

CREATE TABLE IF NOT EXISTS categories(
  key TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  color TEXT NOT NULL DEFAULT '#e6f5c8',
  sort INTEGER NOT NULL DEFAULT 0,
  gl_code TEXT,
  keywords TEXT,
  archived INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS claims(
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  purpose TEXT,
  claimant_id INTEGER REFERENCES users(id),
  approver_id INTEGER REFERENCES users(id),
  status TEXT NOT NULL DEFAULT 'draft'
    CHECK(status IN ('draft','submitted','approved','returned','paid','archived')),
  payment_complete INTEGER NOT NULL DEFAULT 0,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS files(
  sha256 TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  mime TEXT,
  size INTEGER,
  original_name TEXT,
  dhash TEXT,
  text TEXT,
  pages INTEGER,
  width INTEGER,
  height INTEGER,
  has_thumb INTEGER NOT NULL DEFAULT 0,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS receipts(
  id INTEGER PRIMARY KEY,
  claim_id INTEGER REFERENCES claims(id) ON DELETE SET NULL,
  kind TEXT NOT NULL DEFAULT 'receipt' CHECK(kind IN ('receipt','mileage','perdiem','missing')),
  file_sha TEXT REFERENCES files(sha256),
  display_sha TEXT REFERENCES files(sha256),
  vendor TEXT,
  vendor_norm TEXT,
  date TEXT,
  amount REAL NOT NULL DEFAULT 0,
  tax REAL,
  tip REAL,
  currency TEXT NOT NULL DEFAULT 'USD',
  orig_amount REAL,
  fx_rate REAL,
  fx_source TEXT,
  category TEXT,
  project TEXT,
  purpose TEXT,
  attendees TEXT,
  note TEXT,
  card_last4 TEXT,
  invoice_no TEXT,
  miles REAL,
  rate REAL,
  origin TEXT,
  destination TEXT,
  days REAL,
  location TEXT,
  source TEXT,
  source_ref TEXT,
  ai_state TEXT NOT NULL DEFAULT 'none',
  ai_error TEXT,
  ai_fields TEXT,
  user_edited TEXT,
  not_dup INTEGER NOT NULL DEFAULT 0,
  review_done INTEGER NOT NULL DEFAULT 0,
  justification TEXT,
  redactions TEXT,
  created_by INTEGER REFERENCES users(id),
  deleted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_receipts_claim ON receipts(claim_id);
CREATE INDEX IF NOT EXISTS ix_receipts_date ON receipts(date);
CREATE INDEX IF NOT EXISTS ix_receipts_file ON receipts(file_sha);

CREATE TABLE IF NOT EXISTS splits(
  id INTEGER PRIMARY KEY,
  receipt_id INTEGER NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
  amount REAL NOT NULL,
  category TEXT,
  project TEXT,
  note TEXT
);

CREATE TABLE IF NOT EXISTS statements(
  id INTEGER PRIMARY KEY,
  name TEXT,
  file_sha TEXT REFERENCES files(sha256),
  columns TEXT,
  imported_at TEXT
);

CREATE TABLE IF NOT EXISTS statement_lines(
  id INTEGER PRIMARY KEY,
  statement_id INTEGER NOT NULL REFERENCES statements(id) ON DELETE CASCADE,
  date TEXT,
  description TEXT,
  amount REAL NOT NULL,
  receipt_id INTEGER REFERENCES receipts(id) ON DELETE SET NULL,
  match_score REAL,
  status TEXT NOT NULL DEFAULT 'unmatched' CHECK(status IN ('unmatched','matched','ignored','missing'))
);
CREATE INDEX IF NOT EXISTS ix_lines_receipt ON statement_lines(receipt_id);

CREATE TABLE IF NOT EXISTS policies(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  category TEXT,
  amount REAL,
  value TEXT,
  label TEXT,
  enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  entity TEXT,
  entity_id INTEGER,
  data TEXT,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_entity ON audit(entity, entity_id);

CREATE TABLE IF NOT EXISTS claim_versions(
  id INTEGER PRIMARY KEY,
  claim_id INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  seal TEXT NOT NULL,
  audit_head TEXT,
  total REAL,
  snapshot TEXT NOT NULL,
  submitted_by INTEGER,
  submitted_at TEXT,
  decision TEXT,
  decided_by INTEGER,
  decided_at TEXT,
  decision_note TEXT
);

CREATE TABLE IF NOT EXISTS comments(
  id INTEGER PRIMARY KEY,
  claim_id INTEGER REFERENCES claims(id) ON DELETE CASCADE,
  receipt_id INTEGER REFERENCES receipts(id) ON DELETE CASCADE,
  user_id INTEGER REFERENCES users(id),
  body TEXT NOT NULL,
  resolved INTEGER NOT NULL DEFAULT 0,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS payouts(
  id INTEGER PRIMARY KEY,
  claim_id INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
  amount REAL NOT NULL,
  paid_on TEXT,
  reference TEXT,
  note TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS imports(
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  file_sha TEXT,
  receipt_id INTEGER,
  created_at TEXT,
  UNIQUE(source, ref)
);

CREATE TABLE IF NOT EXISTS embeddings(
  receipt_id INTEGER PRIMARY KEY REFERENCES receipts(id) ON DELETE CASCADE,
  model TEXT,
  dims INTEGER,
  text_hash TEXT,
  vec BLOB
);

CREATE TABLE IF NOT EXISTS ai_runs(
  id INTEGER PRIMARY KEY,
  ts TEXT,
  kind TEXT,
  model TEXT,
  prompt_tokens INTEGER,
  output_tokens INTEGER,
  ok INTEGER,
  error TEXT
);

CREATE TABLE IF NOT EXISTS ai_conversations(
  id TEXT PRIMARY KEY,
  user_id INTEGER,
  contents TEXT NOT NULL,
  transcript TEXT NOT NULL DEFAULT '[]',
  pending TEXT,
  updated_at TEXT
);

-- Integrity guards. The app checks these rules first; the triggers refuse the write even if a bug or a
-- direct SQL session tries. The audit log is append-only, and lines in a locked claim are frozen.
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'The audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'The audit log is append-only'); END;

CREATE TRIGGER IF NOT EXISTS receipts_lock_insert BEFORE INSERT ON receipts
WHEN (SELECT status FROM claims WHERE id = NEW.claim_id) IN ('submitted','approved','paid','archived')
BEGIN SELECT RAISE(ABORT, 'That claim is locked'); END;
CREATE TRIGGER IF NOT EXISTS receipts_lock_update BEFORE UPDATE ON receipts
WHEN (SELECT status FROM claims WHERE id = OLD.claim_id) IN ('submitted','approved','paid','archived')
  OR (SELECT status FROM claims WHERE id = NEW.claim_id) IN ('submitted','approved','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked claim'); END;
CREATE TRIGGER IF NOT EXISTS receipts_lock_delete BEFORE DELETE ON receipts
WHEN (SELECT status FROM claims WHERE id = OLD.claim_id) IN ('submitted','approved','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked claim'); END;

CREATE TRIGGER IF NOT EXISTS splits_lock_insert BEFORE INSERT ON splits
WHEN (SELECT c.status FROM receipts r JOIN claims c ON c.id = r.claim_id WHERE r.id = NEW.receipt_id)
  IN ('submitted','approved','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked claim'); END;
CREATE TRIGGER IF NOT EXISTS splits_lock_update BEFORE UPDATE ON splits
WHEN (SELECT c.status FROM receipts r JOIN claims c ON c.id = r.claim_id WHERE r.id = OLD.receipt_id)
  IN ('submitted','approved','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked claim'); END;
CREATE TRIGGER IF NOT EXISTS splits_lock_delete BEFORE DELETE ON splits
WHEN (SELECT c.status FROM receipts r JOIN claims c ON c.id = r.claim_id WHERE r.id = OLD.receipt_id)
  IN ('submitted','approved','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked claim'); END;

CREATE TRIGGER IF NOT EXISTS versions_frozen BEFORE UPDATE OF claim_id, version, seal, audit_head, total, snapshot
ON claim_versions BEGIN SELECT RAISE(ABORT, 'Submitted versions are frozen'); END;
CREATE TRIGGER IF NOT EXISTS versions_no_delete BEFORE DELETE ON claim_versions
BEGIN SELECT RAISE(ABORT, 'Submitted versions are frozen'); END;
