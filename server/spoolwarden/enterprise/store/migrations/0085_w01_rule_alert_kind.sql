-- kind: expand
-- D1023: `rule.alert`, the alert a saved operational rule sends.

INSERT INTO audit.kind (name, security, writer) VALUES ('rule.alert', false, 'any');
