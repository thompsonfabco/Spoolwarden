-- kind: expand
-- `enterprise remove` leaves a security event; the catalogue matches event_kinds.py.
INSERT INTO audit.kind (name, security, writer)
VALUES ('enterprise.removed', true, 'helper');
