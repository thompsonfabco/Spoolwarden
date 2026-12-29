-- kind: expand
-- ENTERPRISE_PG: what the Hub's usage keeps over a restart, as the files of the other modes do (the settlement plans with
-- the rows that wait for the owner's answer, each printer's last-print note, the Klipper counters, and the Klipper
-- printers' addresses that the printer listener names its reports by), the activity-audit switch as the inventory
-- service reads it, and `usage.reported`: the audit fact of a printer's report on that listener, which is never counted. Grants and policies come from manifest.xml.

CREATE TABLE ops.hub_usage_state (
  kind text NOT NULL CHECK (kind IN ('plan', 'last_print', 'klipper', 'address')),  -- what the row keeps
  printer text NOT NULL CHECK (length(printer) BETWEEN 1 AND 200),  -- the printer, or for `address` its IPv4 address
  name text NOT NULL DEFAULT '' CHECK (length(name) <= 200),       -- the print id of a plan; '' for the other kinds
  body text NOT NULL CHECK (length(body) <= 4194304),              -- what is kept, as JSON text in the file's form
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),       -- when it was written last
  PRIMARY KEY (kind, printer, name)
);
CREATE INDEX hub_usage_state_name_idx ON ops.hub_usage_state (kind, name);

-- The activity-audit switch of the newest policy document (on when there is none), for the inventory service, which
-- has no right on the policy schema: its usage audit rows follow the switch as the Hub's own do.
CREATE FUNCTION api.usage_audit_on() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT coalesce((SELECT 'activity_audit' = ANY(doc.toggles_on) FROM policy.document doc
                    ORDER BY doc.version DESC LIMIT 1), true)
$$;
REVOKE ALL ON FUNCTION api.usage_audit_on() FROM PUBLIC;

INSERT INTO audit.kind (name, security, writer) VALUES ('usage.reported', false, 'any');
