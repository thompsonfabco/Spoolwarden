"""Explicit user order admission and manual lifecycle operations on a sealed transaction."""
from datetime import datetime
from math import isfinite
from uuid import UUID

from .. import jsonb
from . import production_retention

from ....plugins.print_management import admission_anchor


def _valid(payload):
    if not isinstance(payload,dict) or type(payload.get("schema_version")) is not int or payload["schema_version"] != 2:
        return False
    allowed = {"schema_version","artifact_id","plates","profile_revision","executable_policy_revision",
               "effective_configuration_revision","due_at","approved","approval_required","project_id","printer_id","pool_id"}
    if set(payload)-allowed or ("printer_id" in payload and "pool_id" in payload):
        return False
    try:
        UUID(payload["artifact_id"])
        if "due_at" in payload and datetime.fromisoformat(payload["due_at"].replace("Z","+00:00")).utcoffset() is None:
            return False
    except (KeyError,TypeError,ValueError,AttributeError):
        return False
    for name in ("approved","approval_required"):
        if name in payload and type(payload[name]) is not bool:
            return False
    for name in ("profile_revision","executable_policy_revision","effective_configuration_revision","project_id","printer_id","pool_id"):
        if name in payload and (not isinstance(payload[name],str) or not 1<=len(payload[name])<=160):
            return False
    units = payload.get("plates")
    if not isinstance(units,list) or not 1<=len(units)<=100:
        return False
    total = 0
    indices = set()
    for unit in units:
        if not isinstance(unit,dict) or set(unit)-{"plate_index","copies","expected_quantity","material_channels"}:
            return False
        for name,maximum in (("plate_index",9999),("copies",100),("expected_quantity",1000)):
            value = unit.get(name,1 if name=="expected_quantity" else None)
            if type(value) is not int or not 1<=value<=maximum:
                return False
        if unit["plate_index"] in indices:
            return False
        indices.add(unit["plate_index"])
        total += unit["copies"]
        channels = unit.get("material_channels",[])
        if not isinstance(channels,list) or len(channels)>32:
            return False
        used = set()
        for material in channels:
            if not isinstance(material,dict) or set(material)-{"channel","material","color","estimated_print_g","estimated_purge_g"}:
                return False
            slot = material.get("channel")
            if type(slot) is not int or not 0<=slot<32 or slot in used:
                return False
            used.add(slot)
            for name in ("material","color"):
                if name in material and (not isinstance(material[name],str) or not 1<=len(material[name])<=80):
                    return False
            for name in ("estimated_print_g","estimated_purge_g"):
                if name in material and (type(material[name]) not in (int,float) or not 0<=material[name]<=1e6
                                         or not isfinite(material[name])):
                    return False
    return total<=100


def _epoch():
    try:
        return admission_anchor.read()
    except OSError:
        return None


def new_context(tx, *, project,destination,key,payload):
    if not _valid(payload):
        return {"outcome":"invalid"}
    tx.cur.execute("SELECT api.production_new_job_context(%s,%s,%s,%s,%s)",(_epoch(),project,destination,key,jsonb(payload)))
    return tx.cur.fetchone()[0]


def submit(tx, *, project,destination,key,payload,context,epoch):
    if not _valid(payload):
        return {"outcome":"invalid"}
    tx.cur.execute("SELECT api.production_submit_job(%s,%s,%s,%s,%s,%s,%s)",
                   (context,_epoch(),epoch,project,destination,key,jsonb(payload)))
    return tx.cur.fetchone()[0]


def change(tx,job_id,*,action,revision,reason=""):
    tx.cur.execute("SELECT api.production_change_job(%s,%s,%s,%s)",(job_id,action,revision,reason))
    return tx.cur.fetchone()[0]


def reconcile(tx,receipt_id,*,reason,evidence=""):
    tx.cur.execute("SELECT api.production_review_submission(%s,%s,%s)",(receipt_id,reason,evidence))
    return tx.cur.fetchone()[0]


def reconciliation(tx,*,key=None,project=""):
    tx.cur.execute("SELECT ctx.production_reconciliation(%s,%s)",(key,project))
    return tx.cur.fetchone()[0]


def inspect_attempt(tx,attempt_id,*,revision,accepted,rejected,reason,correction_of=None):
    tx.cur.execute("SELECT api.production_inspect_attempt(%s,%s,%s,%s,%s,%s)",(attempt_id,revision,accepted,rejected,reason,correction_of))
    return tx.cur.fetchone()[0]


def control_proof(tx, attempt_id, action, epoch):
    """Read the current attempt proof for a single browser control, using the caller's scoped transaction."""
    tx.cur.execute("SELECT ctx.production_setup_control_proof(%s,%s,%s)", (attempt_id, action, epoch))
    return tx.cur.fetchone()[0]


def detail(tx,job_id):
    tx.cur.execute("SELECT revision,recovery_held,recovery_disposition,destination,reference_id,artifact_id "
                   "FROM v_self.production_job WHERE job_id=%s AND request_payload IS NOT NULL",(job_id,))
    row = tx.cur.fetchone()
    if not row:
        return {"outcome":"not_found"}
    tx.cur.execute("SELECT plate_id,ordinal,state,revision,expected_quantity FROM v_self.production_plate "
                   "WHERE job_id=%s ORDER BY ordinal",(job_id,))
    counts,plates = {},[]
    for ident,ordinal,state,revision,expected in tx.cur.fetchall():
        counts[state] = counts.get(state,0)+1
        plates.append({"plate_id":str(ident),"ordinal":ordinal,"state":state,"revision":revision,"expected_quantity":expected})
    tx.cur.execute("SELECT a.attempt_id,a.plate_id,a.state,a.revision,a.printer_id,a.run_identity FROM v_self.production_attempt a "
                   "JOIN v_self.production_plate p USING(plate_id) WHERE p.job_id=%s AND a.state NOT IN ('completed','cancelled','failed') "
                   "ORDER BY p.ordinal,a.attempt_id",(job_id,))
    unresolved = [{"attempt_id": str(a), "plate_id": str(p), "state": state, "revision": revision, "run_identity": run}
                  for a, p, state, revision, _printer_id, run in tx.cur.fetchall()]
    tx.cur.execute("SELECT a.attempt_id,a.plate_id,a.state,a.no_start_proven,a.revision,a.printer_id,a.run_identity FROM v_self.production_attempt a "
                   "JOIN v_self.production_plate p USING(plate_id) "
                   "WHERE p.job_id=%s ORDER BY p.ordinal,a.attempt_id LIMIT 101",(job_id,))
    history_rows = tx.cur.fetchall()
    history = [{"attempt_id":str(a),"plate_id":str(p),"state":"not_started" if no_start else "allocated" if state=="not_started" else state,
                "revision":revision,"printer_id":printer_id,"run_identity":run}
               for a,p,state,no_start,revision,printer_id,run in history_rows[:100]]
    tx.cur.execute("SELECT attempt_id,reservation_id,channel,reserved_g FROM v_self.production_material_reservation "
                   "WHERE state='uncertain' AND attempt_id=ANY(%s) ORDER BY channel,reservation_id",
                   ([a for a, *_ in history_rows[:100]],))
    uncertain = {}  # attempt id -> the material a restore holds for it
    for a, reservation_id, channel, grams in tx.cur.fetchall():
        uncertain.setdefault(str(a), []).append({"reservation_id": str(reservation_id), "channel": channel,
                                                 "reserved_g": float(grams)})
    for entry in history:
        entry["uncertain_reservations"] = uncertain.get(entry["attempt_id"], [])
    tx.cur.execute("SELECT i.plate_id,sum(i.accepted),sum(i.rejected) FROM v_self.production_inspection i "
                   "JOIN v_self.production_plate p ON p.plate_id=i.plate_id WHERE p.job_id=%s AND NOT EXISTS "
                   "(SELECT 1 FROM v_self.production_inspection newer WHERE newer.correction_of=i.inspection_id) "
                   "GROUP BY i.plate_id",(job_id,))
    quantities = {str(plate_id):(int(accepted),int(rejected)) for plate_id,accepted,rejected in tx.cur.fetchall()}
    requested = accepted = rejected = pending = outstanding = 0
    for p in plates:
        expected = p["expected_quantity"]
        good,bad = quantities.get(p["plate_id"],(0,0))
        requested += expected
        accepted += good
        rejected += bad
        if p["state"]!="cancelled" and row[2]!="already_fulfilled":
            pending += max(0,expected-good-bad)
            outstanding += max(0,expected-good)
    tx.cur.execute("SELECT EXISTS(SELECT 1 FROM v_self.production_plate p JOIN v_self.production_inspection i ON p.plate_id=i.plate_id "
                   "WHERE p.job_id=%s AND i.correction_of IS NOT NULL AND NOT EXISTS(SELECT 1 FROM v_self.production_inspection n "
                   "WHERE n.correction_of=i.inspection_id) AND ((p.state='accepted' AND i.accepted<p.expected_quantity) "
                   "OR (p.state='rework_required' AND i.accepted=p.expected_quantity)))",(job_id,))
    review_required = tx.cur.fetchone()[0]
    tx.cur.execute("SELECT ctx.production_job_commands(%s)",(job_id,))
    commands = tx.cur.fetchone()[0] or []
    artifact_digest_suffix = None
    if row[4] is not None:
        tx.cur.execute("SELECT manifest_digest FROM v_self.production_artifact_reference WHERE reference_id=%s",(row[4],))
        ref_row = tx.cur.fetchone()
        if ref_row and ref_row[0]:
            artifact_digest_suffix = ref_row[0][-8:]
    tx.cur.execute("SELECT ctx.production_job_hold_reason(%s)", (job_id,))
    review_hold = tx.cur.fetchone()[0]
    blob_hold = None
    if row[5] is not None:
        tx.cur.execute("SELECT ctx.production_artifact_blob_status(%s)", (row[5],))
        blob_hold = tx.cur.fetchone()[0]
    cleaned = production_retention.cleaned_at(tx, row[5]) if row[5] is not None else None
    hold_reason = review_hold or blob_hold or ("recovery_hold" if row[1] else ("preflight_hold" if counts.get("held", 0) > 0 else None))
    return {"outcome":"ok","job_id":str(job_id),"revision":row[0],"recovery_held":row[1],
            "recovery_disposition":row[2],"destination":row[3],"artifact_digest_suffix":artifact_digest_suffix,
            "hold_reason":hold_reason,"blob_hold_reason":blob_hold,"file_cleaned_at":cleaned,"work_orders_enabled":False,"approval_required":True,"counts":counts,"plates":plates,
            "requested_quantity":requested,"accepted_quantity":accepted,"rejected_quantity":rejected,
            "pending_quantity":pending,"open_quantity":outstanding,
            "quality_review_required":review_required,"unresolved_attempts":unresolved,
            "attempts":history,"attempts_truncated":len(history_rows)>100,"commands":commands}


def drain_summary(tx):
    tx.cur.execute("SELECT ctx.production_drain_summary()")
    return tx.cur.fetchone()[0]




def observe_attempt(tx, *, observation_id,attempt_id,printer_id,generation,run,state,artifact_digest,plate_id,
                    operation_id,occurred_at,proof,epoch,enrollment):
    """Record an adapter's exact source facts on the sealed observation task, independently of any command initiator."""
    tx.cur.execute("SELECT api.production_observe_attempt(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                   (observation_id,attempt_id,printer_id,generation,run,state,artifact_digest,plate_id,
                    operation_id,occurred_at,proof,epoch,enrollment))
    return tx.cur.fetchone()[0]



def retain_receipt(tx,receipt_id,*,prune=False):
    tx.cur.execute("SELECT api.production_receipt_retention(%s,%s)",(receipt_id,prune))
    return tx.cur.fetchone()[0]


RECEIPT_RETENTION_BATCH = 1000  # Receipts archived (and archives pruned) per hourly tick, one short transaction each.


def retention_tick():
    from .... import config, demo
    from ....plugins.print_management import service
    from ... import store
    if demo.is_on() or config.load().get("print_management",{}).get("profile","manual_core")!="manual_core":
        return
    service.require_capability("core",during_drain=True)
    # Each call handles the oldest due row; keep calling until nothing is due so the backlog cannot grow.
    for prune in (False,True):
        for _ in range(RECEIPT_RETENTION_BATCH):
            with store.get("service").write.task("production_receipt_retention") as tx:
                if retain_receipt(tx,None,prune=prune).get("outcome") not in ("archived","pruned"):
                    break
