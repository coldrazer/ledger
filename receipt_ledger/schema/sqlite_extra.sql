-- SQLite-only parts: guard triggers and full-text search. The app checks these rules first; the triggers
-- refuse the write even if a bug or a direct SQL session tries. Locked = ready_for_review, approved_locked,
-- paid, archived.

CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'The audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'The audit log is append-only'); END;

CREATE TRIGGER IF NOT EXISTS spend_no_delete BEFORE DELETE ON spend_ledger
BEGIN SELECT RAISE(ABORT, 'The spend ledger is append-only'); END;

CREATE TRIGGER IF NOT EXISTS entries_lock_insert BEFORE INSERT ON ledger_entries
WHEN (SELECT status FROM projects WHERE id = NEW.project_id) IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'That project is locked'); END;
CREATE TRIGGER IF NOT EXISTS entries_lock_update BEFORE UPDATE ON ledger_entries
WHEN (SELECT status FROM projects WHERE id = OLD.project_id) IN ('ready_for_review','approved_locked','paid','archived')
  OR (SELECT status FROM projects WHERE id = NEW.project_id) IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked project'); END;
CREATE TRIGGER IF NOT EXISTS entries_lock_delete BEFORE DELETE ON ledger_entries
WHEN (SELECT status FROM projects WHERE id = OLD.project_id) IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked project'); END;

CREATE TRIGGER IF NOT EXISTS alloc_lock_insert BEFORE INSERT ON ledger_allocations
WHEN (SELECT p.status FROM ledger_entries e JOIN projects p ON p.id = e.project_id WHERE e.id = NEW.entry_id)
  IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked project'); END;
CREATE TRIGGER IF NOT EXISTS alloc_lock_update BEFORE UPDATE ON ledger_allocations
WHEN (SELECT p.status FROM ledger_entries e JOIN projects p ON p.id = e.project_id WHERE e.id = OLD.entry_id)
  IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked project'); END;
CREATE TRIGGER IF NOT EXISTS alloc_lock_delete BEFORE DELETE ON ledger_allocations
WHEN (SELECT p.status FROM ledger_entries e JOIN projects p ON p.id = e.project_id WHERE e.id = OLD.entry_id)
  IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked project'); END;

CREATE TRIGGER IF NOT EXISTS links_lock_insert BEFORE INSERT ON entry_page_links
WHEN (SELECT p.status FROM ledger_entries e JOIN projects p ON p.id = e.project_id WHERE e.id = NEW.entry_id)
  IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked project'); END;
CREATE TRIGGER IF NOT EXISTS links_lock_delete BEFORE DELETE ON entry_page_links
WHEN (SELECT p.status FROM ledger_entries e JOIN projects p ON p.id = e.project_id WHERE e.id = OLD.entry_id)
  IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked project'); END;

CREATE TRIGGER IF NOT EXISTS fields_lock_insert BEFORE INSERT ON entry_fields
WHEN (SELECT p.status FROM ledger_entries e JOIN projects p ON p.id = e.project_id WHERE e.id = NEW.entry_id)
  IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked project'); END;
CREATE TRIGGER IF NOT EXISTS fields_lock_update BEFORE UPDATE ON entry_fields
WHEN (SELECT p.status FROM ledger_entries e JOIN projects p ON p.id = e.project_id WHERE e.id = OLD.entry_id)
  IN ('ready_for_review','approved_locked','paid','archived')
BEGIN SELECT RAISE(ABORT, 'This line belongs to a locked project'); END;

CREATE TRIGGER IF NOT EXISTS versions_frozen
BEFORE UPDATE OF project_id, version, seal, audit_head, total_cents, entry_count, snapshot ON project_versions
BEGIN SELECT RAISE(ABORT, 'Submitted versions are frozen'); END;
CREATE TRIGGER IF NOT EXISTS versions_no_delete BEFORE DELETE ON project_versions
BEGIN SELECT RAISE(ABORT, 'Submitted versions are frozen'); END;
CREATE TRIGGER IF NOT EXISTS snapshots_frozen BEFORE UPDATE ON packet_entry_snapshots
BEGIN SELECT RAISE(ABORT, 'Submitted versions are frozen'); END;
CREATE TRIGGER IF NOT EXISTS snapshots_no_delete BEFORE DELETE ON packet_entry_snapshots
BEGIN SELECT RAISE(ABORT, 'Submitted versions are frozen'); END;

-- Full-text search over vendor, notes, purpose and the receipt's own text (rowid = entry id).
CREATE VIRTUAL TABLE IF NOT EXISTS entry_fts USING fts5(body, tokenize = 'unicode61 remove_diacritics 2');
