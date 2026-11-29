-- PostgreSQL-only parts: the same guards as SQLite (as plpgsql triggers), row-level security so each
-- organization only ever sees its own rows, and trigram search. The app connects as a role that does NOT
-- own these tables and is not a superuser, so FORCE ROW LEVEL SECURITY applies to every query it runs.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE OR REPLACE FUNCTION rl_locked(p BIGINT) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT coalesce((SELECT status IN ('ready_for_review','approved_locked','paid','archived')
                   FROM projects WHERE id = p), false)
$$;

CREATE OR REPLACE FUNCTION rl_entry_locked(e BIGINT) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT coalesce((SELECT rl_locked(project_id) FROM ledger_entries WHERE id = e), false)
$$;

CREATE OR REPLACE FUNCTION rl_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'The audit log is append-only';
END $$;

CREATE OR REPLACE FUNCTION rl_guard_entries() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF rl_locked(NEW.project_id) THEN RAISE EXCEPTION 'That project is locked'; END IF;
    RETURN NEW;
  END IF;
  IF rl_locked(OLD.project_id) THEN RAISE EXCEPTION 'This line belongs to a locked project'; END IF;
  IF TG_OP = 'UPDATE' THEN
    IF rl_locked(NEW.project_id) THEN RAISE EXCEPTION 'This line belongs to a locked project'; END IF;
    RETURN NEW;
  END IF;
  RETURN OLD;
END $$;

CREATE OR REPLACE FUNCTION rl_guard_child() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP <> 'INSERT' THEN
    IF rl_entry_locked(OLD.entry_id) THEN RAISE EXCEPTION 'This line belongs to a locked project'; END IF;
  END IF;
  IF TG_OP <> 'DELETE' THEN
    IF rl_entry_locked(NEW.entry_id) THEN RAISE EXCEPTION 'This line belongs to a locked project'; END IF;
    RETURN NEW;
  END IF;
  RETURN OLD;
END $$;

CREATE OR REPLACE FUNCTION rl_versions_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'Submitted versions are frozen'; END IF;
  IF NEW.project_id IS DISTINCT FROM OLD.project_id OR NEW.version IS DISTINCT FROM OLD.version
     OR NEW.seal IS DISTINCT FROM OLD.seal OR NEW.audit_head IS DISTINCT FROM OLD.audit_head
     OR NEW.total_cents IS DISTINCT FROM OLD.total_cents OR NEW.entry_count IS DISTINCT FROM OLD.entry_count
     OR NEW.snapshot IS DISTINCT FROM OLD.snapshot THEN
    RAISE EXCEPTION 'Submitted versions are frozen';
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION rl_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'Submitted versions are frozen';
END $$;

CREATE OR REPLACE FUNCTION rl_spend_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'The spend ledger is append-only';
END $$;

DROP TRIGGER IF EXISTS audit_append_only ON audit_events;
CREATE TRIGGER audit_append_only BEFORE UPDATE OR DELETE ON audit_events
  FOR EACH ROW EXECUTE FUNCTION rl_append_only();
DROP TRIGGER IF EXISTS spend_append_only ON spend_ledger;
CREATE TRIGGER spend_append_only BEFORE DELETE ON spend_ledger
  FOR EACH ROW EXECUTE FUNCTION rl_spend_append_only();
DROP TRIGGER IF EXISTS entries_guard ON ledger_entries;
CREATE TRIGGER entries_guard BEFORE INSERT OR UPDATE OR DELETE ON ledger_entries
  FOR EACH ROW EXECUTE FUNCTION rl_guard_entries();
DROP TRIGGER IF EXISTS alloc_guard ON ledger_allocations;
CREATE TRIGGER alloc_guard BEFORE INSERT OR UPDATE OR DELETE ON ledger_allocations
  FOR EACH ROW EXECUTE FUNCTION rl_guard_child();
DROP TRIGGER IF EXISTS links_guard ON entry_page_links;
CREATE TRIGGER links_guard BEFORE INSERT OR UPDATE OR DELETE ON entry_page_links
  FOR EACH ROW EXECUTE FUNCTION rl_guard_child();
DROP TRIGGER IF EXISTS fields_guard ON entry_fields;
CREATE TRIGGER fields_guard BEFORE INSERT OR UPDATE ON entry_fields
  FOR EACH ROW EXECUTE FUNCTION rl_guard_child();
DROP TRIGGER IF EXISTS versions_guard ON project_versions;
CREATE TRIGGER versions_guard BEFORE UPDATE OR DELETE ON project_versions
  FOR EACH ROW EXECUTE FUNCTION rl_versions_frozen();
DROP TRIGGER IF EXISTS snapshots_guard ON packet_entry_snapshots;
CREATE TRIGGER snapshots_guard BEFORE UPDATE OR DELETE ON packet_entry_snapshots
  FOR EACH ROW EXECUTE FUNCTION rl_frozen();

-- Row-level security: every tenant table only shows and accepts rows of the organization named in
-- app.org_id, which the app sets per request and per background job.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['settings','categories','projects','source_files','document_pages','ledger_entries',
      'entry_page_links','extractions','entry_fields','ledger_allocations','duplicate_flags','entry_search',
      'project_versions','packet_entry_snapshots','packets','audit_events','comments','payouts','statements',
      'statement_lines','policies','imports','embeddings','ai_conversations','idempotency_keys','metering','spend_ledger'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (org_id = current_setting(''app.org_id'', true)::bigint) '
                   'WITH CHECK (org_id = current_setting(''app.org_id'', true)::bigint)', t);
  END LOOP;
END $$;

CREATE INDEX IF NOT EXISTS ix_search_trgm ON entry_search USING gin (body gin_trgm_ops);
CREATE INDEX IF NOT EXISTS ix_entries_vendor_trgm ON ledger_entries USING gin (vendor_norm gin_trgm_ops);
