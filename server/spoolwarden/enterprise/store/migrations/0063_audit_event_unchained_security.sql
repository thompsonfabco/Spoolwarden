-- kind: expand
-- O01: an old event of a security kind that carries no hash must not become readable by every signed-in kind.
-- The marker stays out of the hash chain: such a row keeps security = false and never counts as verified.
ALTER TABLE audit.event ADD COLUMN unchained_security boolean NOT NULL DEFAULT false
  CONSTRAINT event_unchained_security_check CHECK (NOT unchained_security OR (NOT security AND hash IS NULL));

CREATE FUNCTION audit.trg_event_mark_unchained() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NOT NEW.security AND EXISTS (SELECT 1 FROM audit.kind k WHERE k.name = NEW.kind AND k.security) THEN
    NEW.unchained_security := true;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION audit.trg_event_mark_unchained() FROM PUBLIC;

CREATE TRIGGER event_mark_unchained
  BEFORE INSERT ON audit.event
  FOR EACH ROW
  WHEN (NEW.hash IS NULL)
  EXECUTE FUNCTION audit.trg_event_mark_unchained();

-- rows that are already there; no hashed column changes
ALTER TABLE audit.event DISABLE TRIGGER event_append_only_ud;
ALTER TABLE audit.event NO FORCE ROW LEVEL SECURITY;
UPDATE audit.event e SET unchained_security = true FROM audit.kind k
 WHERE k.name = e.kind AND k.security AND e.hash IS NULL AND NOT e.security;
ALTER TABLE audit.event FORCE ROW LEVEL SECURITY;
ALTER TABLE audit.event ENABLE TRIGGER event_append_only_ud;
