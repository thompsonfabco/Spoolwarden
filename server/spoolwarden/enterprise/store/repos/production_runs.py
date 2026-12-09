"""Bounded ingest calls. Each transaction already has the sealed production_ingest task."""
from __future__ import annotations

from datetime import datetime, timezone


def targets(tx, after):
    tx.cur.execute("SELECT * FROM api.production_ingest_targets(%s,32)", (after,))
    return tx.cur.fetchall()


def reviewed_stations(tx, printers):
    tx.cur.execute("SELECT * FROM api.production_reviewed_stations(%s::text[])", (printers,))
    return dict(tx.cur.fetchall())


def record(tx, pid, epoch, collector, observation, references, enrollment, *, station=None):
    from psycopg.types.json import Jsonb

    observed = observation.reported_at
    sampled = datetime.fromtimestamp(observation.sampled_at, timezone.utc)
    session = f"{collector}:{observation.session or 'unknown'}"
    # Unsupported source sessions cannot establish a transition across observations.
    state = observation.execution if observation.session and observation.connectivity == "online" else "unknown"
    tx.cur.execute(
        "SELECT api.production_ingest_observation(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (pid, observation.generation, epoch, session, sampled,
         datetime.fromtimestamp(observed, timezone.utc) if observed is not None else None,
         observation.family, state, Jsonb(references), enrollment, observation.connectivity),
    )
    # The readiness writer only accepts the precise checkpoint recorded above.
    from dataclasses import asdict
    from ....plugins.print_management.fleet import PhysicalSnapshot

    snapshot = getattr(observation, "physical_snapshot", None)
    tx.cur.execute("SELECT api.production_readiness_observe(%s,%s,%s,%s,%s,%s,%s,%s)",
                   (pid, observation.generation, epoch, enrollment, session, sampled,
                    Jsonb(asdict(snapshot)) if type(snapshot) is PhysicalSnapshot and state != "unknown" else None,
                    Jsonb(station) if station is not None else None))


def publish_health(tx, *, draining):
    state, reason = ("degraded", "draining") if draining else ("available", "ready")
    tx.cur.execute("SELECT api.production_publish_health(%s,%s)", (state, reason))
    return tx.cur.fetchone()[0]
