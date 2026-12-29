-- kind: expand
-- The named locks of the moved stores: fixed rows taken with SELECT ... FOR UPDATE, one table for the Hub and root
-- and one for the inventory service, so that neither holds the other's. Grants and policies come from manifest.xml.

CREATE TABLE ops.hub_lock (
  name text PRIMARY KEY CHECK (name IN ('I06', 'I08', 'I18', 'M03', 'M08', 'M13', 'M14', 'M15', 'M19', 'M20', 'S10', 'S12', 'S13', 'S14', 'S15', 'firstrun', 'languages', 'selection', 'vapid', 'voice'))  -- what the lock guards
);
INSERT INTO ops.hub_lock (name) VALUES ('I06'), ('I08'), ('I18'), ('M03'), ('M08'), ('M13'), ('M14'), ('M15'), ('M19'), ('M20'), ('S10'), ('S12'), ('S13'), ('S14'), ('S15'), ('firstrun'), ('languages'), ('selection'), ('vapid'), ('voice');

CREATE TABLE inventory.named_lock (
  name text PRIMARY KEY CHECK (name IN ('field', 'rating'))  -- what the lock guards
);
INSERT INTO inventory.named_lock (name) VALUES ('field'), ('rating');
