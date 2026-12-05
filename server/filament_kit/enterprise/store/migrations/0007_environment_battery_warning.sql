-- kind: expand
-- Paired environmental detectors can raise a momentary binary low-warning event.
INSERT INTO audit.kind (name, security, writer)
VALUES ('extension.environment_monitoring.battery_low', false, 'any');
