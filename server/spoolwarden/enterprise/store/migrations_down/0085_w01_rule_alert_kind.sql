-- Undo of 0085_w01_rule_alert_kind.sql
DELETE FROM audit.kind WHERE name = 'rule.alert';
