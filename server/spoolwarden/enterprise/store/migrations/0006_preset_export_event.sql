-- kind: expand
-- A failed native export is a momentary operational event owned by the presets module.
INSERT INTO audit.kind (name, security, writer)
VALUES ('extension.presets.export_failed', false, 'any');
