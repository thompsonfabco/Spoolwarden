-- kind: expand
-- T05-3 F7: who asked for each kept inventory request. A request accepted before a restart is still sent after it; the
-- row names the person, device or service it was accepted for. Grants and policies come from manifest.xml.

ALTER TABLE ops.inventory_outbox ADD COLUMN requested_by text;  -- who asked: "user:<id>", "device:<id>" or "hub"; null before 0074
