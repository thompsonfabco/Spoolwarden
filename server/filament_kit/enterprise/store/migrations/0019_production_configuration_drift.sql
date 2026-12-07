-- kind: expand
-- Preserve negative observations across restarts and digest reversion. Historical approvals remain immutable.
ALTER TABLE production.printer_profile ADD COLUMN configuration_floor bigint NOT NULL DEFAULT 1
  CHECK (configuration_floor>0);
ALTER TABLE production.printer_profile ADD COLUMN configuration_changed_at timestamptz;

CREATE FUNCTION production.check_qualification_floor() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,pg_temp AS $$
DECLARE p production.printer_profile%ROWTYPE;
BEGIN
  SELECT * INTO p FROM production.printer_profile WHERE printer_id=NEW.printer_id FOR SHARE;
  -- Archival rows at a former profile revision are permitted on restore and never qualify a current dispatch.
  IF FOUND AND p.revision=NEW.profile_revision AND NEW.configuration_revision<p.configuration_floor THEN
    RAISE EXCEPTION 'obsolete configuration review' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.check_qualification_floor() FROM PUBLIC;
CREATE TRIGGER qualification_floor BEFORE INSERT ON production.profile_qualification
  FOR EACH ROW EXECUTE FUNCTION production.check_qualification_floor();

CREATE TRIGGER immutable_configuration_drift BEFORE UPDATE OR DELETE ON production.private_event
  FOR EACH ROW WHEN (OLD.source='configuration_drift') EXECUTE FUNCTION production.keep_manual_evidence();

CREATE FUNCTION api.production_dispatch_configuration(p_printer text,p_attempt uuid,p_observed text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE p production.printer_profile%ROWTYPE; q production.profile_qualification%ROWTYPE;
  a production.artifact_approval%ROWTYPE; changed timestamptz;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_ingest' OR p_observed IS NULL OR p_observed !~ '^[0-9a-f]{64}$'
    THEN RETURN false; END IF;
  -- Private event sequence assignment also takes this row for update. Acquire in canonical order.
  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold FOR UPDATE;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO p FROM production.printer_profile WHERE printer_id=p_printer FOR UPDATE;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT q1.* INTO q FROM production.attempt t JOIN production.profile_qualification q1 USING(qualification_id)
    WHERE t.attempt_id=p_attempt AND t.printer_id=p_printer AND t.owner_id=p.owner_id
      AND t.project_key=coalesce(p.project_id,'') AND q1.profile_revision=p.revision
      AND q1.registration_generation=p.registry_generation AND q1.configuration_revision>=p.configuration_floor;
  IF NOT FOUND THEN RETURN false; END IF;
  IF p.config_digest IS DISTINCT FROM p_observed OR q.configuration_digest<>p_observed THEN
    changed:=clock_timestamp();
    UPDATE production.printer_profile SET revision=revision+1,config_digest=p_observed,
      configuration_floor=greatest(configuration_floor,1+(SELECT max(configuration_revision)
        FROM production.profile_qualification WHERE printer_id=p_printer)),configuration_changed_at=changed
      WHERE printer_id=p_printer;
    UPDATE production.readiness SET invalidated_at=changed WHERE printer_id=p_printer
      AND consumed_at IS NULL AND invalidated_at IS NULL;
    INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,source_key,payload)
      SELECT 'policy.changed',p.owner_id,nullif(p.project_id,''),p.pool_id,p_printer,changed,
        'configuration_drift',p_attempt::text,jsonb_build_object(
          'reason','effective_configuration_drift','attempt_id',p_attempt,'approval_id',t.approval_id,
          'qualification_id',q.qualification_id,'registration_generation',q.registration_generation,
          'profile_revision',q.profile_revision,'configuration_revision',q.configuration_revision,
          'approved_configuration_digest',q.configuration_digest,'observed_configuration_digest',p_observed)
      FROM production.attempt t WHERE t.attempt_id=p_attempt;
    RETURN false;
  END IF;
  SELECT a1.* INTO a FROM production.attempt t JOIN production.artifact_approval a1 USING(approval_id)
    WHERE t.attempt_id=p_attempt;
  RETURN FOUND AND a.configuration_revision=q.configuration_revision AND a.configuration_digest=p_observed
    AND a.expires_at>clock_timestamp() AND (p.configuration_changed_at IS NULL OR (a.approved_at>=p.configuration_changed_at
      AND EXISTS(SELECT 1 FROM production.readiness r JOIN production.attempt t ON t.plate_id=r.plate_id
        WHERE t.attempt_id=p_attempt AND r.printer_id=p_printer AND r.configuration_revision=q.configuration_revision
          AND r.checked_at>=p.configuration_changed_at AND r.invalidated_at IS NULL AND r.expires_at>clock_timestamp())));
END $$;
REVOKE ALL ON FUNCTION api.production_dispatch_configuration(text,uuid,text) FROM PUBLIC;



