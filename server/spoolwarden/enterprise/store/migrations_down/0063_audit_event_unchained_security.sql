DROP TRIGGER event_mark_unchained ON audit.event;
DROP FUNCTION audit.trg_event_mark_unchained();
ALTER TABLE audit.event DROP COLUMN unchained_security CASCADE;  -- the views and the read policy use it; rendering remakes them
