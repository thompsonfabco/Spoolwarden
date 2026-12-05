"""Direct paired, enrolled switch transitions and their precedence over environmental inference."""
from __future__ import annotations

import time
from bisect import bisect_left, bisect_right
from collections import defaultdict

from ... import config, demo, modules
from ...iso_time import parse_utc
from ...telemetry_ingress import IngressDenied
from . import observations
from .metrics import CONTACT


def ingest(device, payload, history):
    with observations._LOCK:
        if demo.is_on() or "environment_monitoring" not in modules.enabled(config.load()):
            raise IngressDenied()
        versions = observations._bindings().get(device, [])
        binding = versions[-1] if versions else {}
        if not binding.get("contact"):
            raise IngressDenied()
        if not isinstance(payload, dict) or set(payload) != {"epoch", "firmware", "sequence", "sample_age_s", "transition"}:
            raise ValueError("Invalid switch transition")
        if payload["epoch"] != binding["epoch"] or payload["firmware"] != binding["firmware"]:
            raise ValueError("Switch enrollment changed")
        seq, transition = payload["sequence"], payload["transition"]
        age = observations._number(payload["sample_age_s"])
        observed = time.time()-age
        if type(seq) is not int or not 0 <= seq < 2**63 or transition not in ("opened", "closed"):
            raise ValueError("Invalid switch event or sequence")
        if not 0 <= age <= 60 or observed < parse_utc(binding["effective_at"]).timestamp():
            raise ValueError("Switch report expired or predates enrollment")
        metadata = {"observed_at_estimate": observed, "receiver": device, "location": binding["location"],
                    "binding_revision": binding["revision"], "reference": binding["contact"], "transition": transition}
        return history.record_observation(CONTACT, "contact:"+device, int(transition == "opened"), metadata,
                                          epoch=binding["epoch"], sequence=seq, retain_projection=True)


def merge(inferred, contacts, start, end, belongs, iso):
    positions = defaultdict(list)
    result = []
    for row in contacts:
        at, place = row["observed_at_estimate"], row["location"]
        if not start <= at <= end or not belongs(place, at):
            continue
        positions[place].append(at)
        result.append({"at": iso(at), "location": place, "status": "reported_"+row["transition"],
                       "confidence": "contact", "reference": row["reference"]})
    for stamps in positions.values():
        stamps.sort()
    for door in inferred:
        lo, hi = door.pop("interval")
        stamps = positions[door["location"]]
        if belongs(door["location"], hi) and bisect_left(stamps, lo) == bisect_right(stamps, hi):
            result.append(door)
    return sorted(result, key=lambda row: row["at"])
