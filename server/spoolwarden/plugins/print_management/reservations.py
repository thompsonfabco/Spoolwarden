"""Manual commitment admission. Inventory observations finish before PostgreSQL guards are acquired."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import hashlib
import json
from pathlib import Path
from uuid import UUID

from ... import config, inventory_identity, modules, storage, usage_cost
from ...enterprise import store
from ...enterprise.store.repos import production_manual, production_reservations as repo
from ...inventory_backends import configured_client
from ...inventory_port import inventory_provider
from ...inventory_client import InventoryError
from . import admission_anchor, service


def _digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()


def _grams(value):
    if type(value) not in (float,int,Decimal,str):
        raise ValueError
    parsed=Decimal(str(value))
    if not parsed.is_finite() or not 0<=parsed<=10**12:
        raise ValueError
    return parsed


def _stock(row, entry, locations, selected, sealed):
    if not row or inventory_identity.observation(row)!={"inventory_authority":selected,"spool_registered":entry["marker"]}:
        return {"lower_g":None,"reason":"identity_unverified"}
    location=row.get("location")
    if row.get("archived") or not location or location==sealed or location!=entry["location"] or locations[location]!=1:
        return {"lower_g":None,"reason":"location_unverified"}
    try:
        lower=_grams(row.get("remaining_weight"))
        if row.get("initial_weight") is not None and row.get("used_weight") is not None:
            lower=min(lower,max(Decimal(0),_grams(row["initial_weight"])-_grams(row["used_weight"])))
        lower=max(Decimal(0),lower-_grams(entry.get("uncertainty_g","0"))).quantize(Decimal(".001"),rounding=ROUND_FLOOR)
    except (InvalidOperation,ValueError):
        return {"lower_g":None,"reason":"mass_unknown"}
    filament=row.get("filament") or {}
    result={"lower_g":str(lower),"material":filament.get("material"),"color_hex":str(filament.get("color_hex") or "").lstrip("#").upper(),
            "location":location,"source_update":str(row.get("last_used") or "")}
    # The capture reads exactly the spool already observed during this inventory scan.
    class Observed:
        def get_spool(self, spool_id):
            return row if row.get("id")==spool_id else None
    price=usage_cost.snapshot(row)
    currency=price.get("price_currency")
    result["basis"]=production_manual.capture_material_basis(Observed(),authority=selected,spool_id=row["id"],marker=entry["marker"],
        currency=currency,currency_revision=_digest([selected,currency]) if currency else None,usage_input_id="channel-"+str(entry["channel"]))
    return result


def refresh(discovery,cfg,writer,allocations=None):
    started=datetime.now(timezone.utc)
    origin=discovery["authority"]
    try:
        if cfg.get("inventory_backend","spoolman") not in {"spoolman","native"} or inventory_identity.authority_id(cfg)!=origin:
            raise ValueError
        port=inventory_provider(configured_client(cfg,timeout=5))
        rows=port.list_spools(archived=True)
        if inventory_identity.authority_id(config.load())!=origin or not isinstance(rows,list):
            raise ValueError
        sealed=storage.current().sealed_location().name
    except (ValueError,InventoryError,OSError,KeyError):
        rows=[]
        sealed=None
    locations=Counter(row.get("location") for row in rows if isinstance(row,dict) and not row.get("archived"))
    by_id={}
    for row in rows:
        if isinstance(row,dict) and type(row.get("id")) is int:
            sid=str(row["id"])
            by_id[sid]=row if sid not in by_id else None
    stocks={}
    channel_by_num={}
    for entry in discovery["channels"]:
        if isinstance(entry,dict) and "channel" in entry:
            channel_by_num[entry["channel"]]=entry
        sid=entry["spool_id"]
        if sid in stocks:
            continue
        stock=_stock(by_id.get(sid),entry,locations,origin,sealed)
        # Prices and effective timestamps are historic cost evidence, not live mass revisions.
        stock_revision=_digest({k:v for k,v in stock.items() if k!="basis"})
        stocks[sid]=(entry["marker"],stock_revision,stock)
    for alloc in allocations or ():
        if not isinstance(alloc,dict) or "spool_id" not in alloc or "marker" not in alloc:
            continue
        sid=str(alloc["spool_id"])
        if sid in stocks:
            continue
        ch_entry=channel_by_num.get(alloc.get("channel")) or {}
        entry={
            "spool_id":sid,
            "marker":str(alloc["marker"]),
            "channel":alloc.get("channel",ch_entry.get("channel",0)),
            "location":alloc.get("location") or ch_entry.get("location"),
            "uncertainty_g":alloc.get("uncertainty_g",ch_entry.get("uncertainty_g","0")),
        }
        stock=_stock(by_id.get(sid),entry,locations,origin,sealed)
        stock_revision=_digest({k:v for k,v in stock.items() if k!="basis"})
        stocks[sid]=(entry["marker"],stock_revision,stock)
    with writer.task("production_cost_capture") as tx:
        for sid,(marker,revision,stock) in sorted(stocks.items()):
            if not repo.sample(tx,origin,discovery["generation"],sid,marker,started,revision,stock):
                return None
    return {sid:value[1] for sid,value in stocks.items()}


def assign(proof,plate_id,*,revision,printer_id,qualification_id,approval_id,attempt_id,allocations=None):
    cfg=service.require_capability("manual_execution")
    args=(plate_id,printer_id,qualification_id,approval_id,attempt_id,revision)
    writer=store.get("service").write
    with writer.user(proof[0],expected_user_id=proof[1]) as (tx,_):
        discovery=repo.plan(tx,*args)
    if discovery["outcome"]!="ok":
        return discovery
    epoch=admission_anchor.read()
    if epoch is None or str(epoch)!=discovery["epoch"]:
        return {"outcome":"held","reason_code":"recovery_hold"}
    sources=refresh(discovery,cfg,writer,allocations=allocations)
    if sources is None:
        return {"outcome":"conflict"}
    cfg=service.require_capability("manual_execution")
    try:
        current=inventory_identity.authority_id(cfg)
    except (ValueError,OSError,KeyError):
        current=None
    if admission_anchor.read()!=epoch:
        return {"outcome":"held","reason_code":"recovery_hold"}
    if current!=discovery["authority"]:
        return {"outcome":"held","reason_code":"material_unavailable"}
    with writer.user(proof[0],expected_user_id=proof[1]) as (tx,_):
        if allocations:
            from ...enterprise.store.repos import production_assignment

            return production_assignment.assign_plate_multi(
                tx,
                plate_id,
                printer_id,
                qualification_id,
                approval_id,
                attempt_id,
                revision,
                discovery["review"],
                discovery["circuit"],
                discovery["circuit_revision"],
                epoch,
                sources,
                allocations,
            )
        return repo.assign(tx,*args,discovery,epoch,sources)


def unassign(proof,plate_id,*,revision,attempt_id,reason):
    cfg=service.require_capability("core",during_drain=True)
    if not service.capability_enabled("manual_execution",cfg,during_drain=True):
        raise modules.ModuleError("manual assignment is unavailable")
    with store.get("service").write.user(proof[0],expected_user_id=proof[1]) as (tx,_):
        return repo.unassign(tx,plate_id,attempt_id,revision,reason)


def review(cur, document):
    """Enroll a site-reviewed machine/artifact combination and stable source identities."""
    required={"qualification_id","artifact_id","source_index","expected_revision","authority","generation","snapshot","channels",
              "requirements","reviewer","evidence","valid_until"}
    if not isinstance(document,dict) or set(document)!=required:
        raise ValueError("A complete material qualification review is required.")
    d=document
    checks={"dialect","build_volume","plate","nozzle","tools","temperatures","chamber","material","site_calendar","operator_constraints"}
    if not isinstance(d["requirements"],dict) or set(d["requirements"])!=checks or not all(
            isinstance(val,str) and 1<=len(val.strip())<=256 for val in d["requirements"].values()):
        raise ValueError("Supply reviewed evidence for each mandatory machine, material and site constraint.")
    if not isinstance(d["snapshot"],dict) or set(d["snapshot"])!={"configuration","tool","slot","mapping","physical_revision"} or not all(
            isinstance(v,str) and 1<=len(v)<=160 for v in d["snapshot"].values()):
        raise ValueError("Use the exact signed station snapshot.")
    if not isinstance(d["channels"],list) or not 1<=len(d["channels"])<=32:
        raise ValueError("A qualified physical mapping is required for every logical channel.")
    channels=set()
    physical={}
    normalized=[]
    for c in d["channels"]:
        if not isinstance(c,dict) or not {"spool_id","marker","slot","location","channel","uncertainty_g"}<=set(c) or set(c)-{
                "spool_id","marker","slot","location","channel","uncertainty_g","color","color_hex"}:
            raise ValueError("Invalid material channel mapping.")
        if type(c["channel"]) is not int or not 0<=c["channel"]<32 or c["channel"] in channels or not isinstance(c["spool_id"],str) or not (
                c["spool_id"].isascii() and c["spool_id"].isdecimal() and 1<=len(c["spool_id"])<=18 and c["spool_id"][0]!="0"):
            raise ValueError("Use unique channels and positive inventory spool IDs.")
        if not all(isinstance(c[k],str) and 1<=len(c[k])<=160 and c[k].isprintable() for k in ("marker","slot","location")):
            raise ValueError("Invalid physical mapping identity.")
        if "color" in c and (not isinstance(c["color"],str) or not 1<=len(c["color"])<=160 or not c["color"].isprintable()):
            raise ValueError("Invalid material color.")
        if "color_hex" in c:
            if not isinstance(c["color_hex"],str) or not c["color_hex"].isprintable():
                raise ValueError("Invalid material color hex.")
            c={**c,"color_hex":c["color_hex"].lstrip("#").upper()}
        channels.add(c["channel"])
        binding=(c["marker"],c["slot"],c["location"],str(_grams(c["uncertainty_g"])))
        if c["spool_id"] in physical and physical[c["spool_id"]]!=binding:
            raise ValueError("A physical spool cannot be mapped to incompatible feeds.")
        if c["spool_id"] not in physical and any(b[1]==binding[1] or b[2]==binding[2] for b in physical.values()):
            raise ValueError("A physical feed or location cannot identify multiple spools.")
        physical[c["spool_id"]]=binding
        normalized.append(c)
    cur.execute("SELECT singleton FROM production.control WHERE singleton FOR UPDATE")
    cur.execute("SELECT 1 FROM production.inventory_authority WHERE verified AND authority_id=%s AND generation=%s",(d["authority"],d["generation"]))
    if not cur.fetchone():
        raise ValueError("Review against the current selected inventory authority.")
    qual,artifact=UUID(d["qualification_id"]),UUID(d["artifact_id"])
    cur.execute("SELECT q.printer_id FROM production.profile_qualification q JOIN production.printer_profile p USING(printer_id) "
                "WHERE q.qualification_id=%s AND p.revision=q.profile_revision AND p.registry_generation=q.registration_generation "
                "AND p.config_digest=q.configuration_digest AND p.config_digest=%s AND q.configuration_revision>=p.configuration_floor",
                (qual,d["snapshot"]["configuration"]))
    row=cur.fetchone()
    if not row:
        raise ValueError("Machine qualification or configuration has changed.")
    printer=row[0]
    cur.execute("SELECT 1 FROM production.printer_guard WHERE printer_id=%s FOR UPDATE",(printer,))
    cur.execute("SELECT coalesce(max(revision),0) FROM production.material_load_review WHERE qualification_id=%s AND artifact_id=%s "
                "AND source_index=%s",(qual,artifact,d["source_index"]))
    if cur.fetchone()[0]!=d["expected_revision"]:
        raise ValueError("Material mapping revision changed.")
    cur.execute("INSERT INTO production.material_load_review(qualification_id,artifact_id,source_index,revision,authority_id,authority_generation,"
                "snapshot,channels,requirements,reviewer,evidence,valid_until) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING review_id",
                (qual,artifact,d["source_index"],d["expected_revision"]+1,d["authority"],d["generation"],store.jsonb(d["snapshot"]),store.jsonb(normalized),
                 store.jsonb(d["requirements"]),d["reviewer"],d["evidence"],d["valid_until"]))
    review_id=cur.fetchone()[0]
    cur.execute("UPDATE production.readiness SET invalidated_at=clock_timestamp() WHERE printer_id=%s AND consumed_at IS NULL "
                "AND invalidated_at IS NULL",(printer,))
    cur.execute(
        "UPDATE production.material_reservation SET state='uncertain' WHERE state='held' AND ("
        "review_id IN (SELECT review_id FROM production.material_load_review WHERE qualification_id=%s AND artifact_id=%s AND source_index=%s AND review_id<>%s) "
        "OR source_review_id IN (SELECT review_id FROM production.material_load_review WHERE qualification_id=%s AND artifact_id=%s AND source_index=%s AND review_id<>%s))",
        (qual, artifact, d["source_index"], review_id, qual, artifact, d["source_index"], review_id),
    )
    return review_id


def review_command(args):
    from ...cli import context
    from ... import output
    from ...enterprise.store import admin_ops
    from .scope_admin import _unique
    if not context._require_root():
        return 1
    service.require_capability("manual_execution")
    try:
        with Path(args.file).open("rb") as stream:
            raw=stream.read(65537)
        if len(raw)>65536:
            raise ValueError("Review exceeds 64 KiB.")
        document=json.loads(raw,object_pairs_hook=_unique)
        with admin_ops.open_owner_connection() as conn,conn.transaction(),conn.cursor() as cur:
            review_id=review(cur,document)
    except (OSError,ValueError,InvalidOperation,store.StoreError) as exc:
        output.error(str(exc) if isinstance(exc,ValueError) else "Cannot record material review.")
        return 1
    print(json.dumps({"review_id":str(review_id)}))
    return 0
