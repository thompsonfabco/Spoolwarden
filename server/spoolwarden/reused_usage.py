"""Usage that a printer reports for a spool number used by another spool before (`spool_reuse`). The printers' port takes such a
report only from a printer the spool is placed on. That port runs without the Hub's main service and cannot read the
Hub's files, so the Hub keeps in the inventory's settings what the port needs (`publish`), and the port keeps there
what it refused, for the Hub's usage log to show (`merge`)."""
from __future__ import annotations

import json
import logging
import math
import socket
import time

from . import config, demo, spool_reuse
from .bridge import registry, status as bstatus

log = logging.getLogger(__name__)      # this module's logger
# setting: {"spools": {number: `registered`}, "places": {printer address: [location prefix]},
#           "printers": {printer id: {"host": as typed, "addresses": last found, "names": former and present}}}
KNOWN = "number_reuse"
REFUSED = "refused_usage"   # setting: the reports the printers' port refused, newest last
KEEP = 200                  # most refused reports kept
ERROR = "number_reused"     # `error` of a usage row that was not booked


def refuses(known: dict | None, spool: dict, peer: str) -> bool:
    """The printers' port refuses `peer`'s usage of `spool`: its number was used before and it is not placed on that printer."""
    if not known or known.get("spools", {}).get(str(spool.get("id"))) != str(spool.get("registered")):
        return False
    return not str(spool.get("location") or "").startswith(tuple(known.get("places", {}).get(peer, ())))


def refusal(spool: dict, peer: str, body: dict) -> dict:
    """What is kept of one refused report; grams from the length where the filament says enough."""
    grams, mm = body.get("use_weight"), body.get("use_length")
    fil = spool.get("filament") or {}
    if grams is None and type(mm) in (int, float) and fil.get("density") and fil.get("diameter"):
        grams = round(math.pi * (fil["diameter"] / 2) ** 2 * mm * fil["density"] / 1000, 2)
    return {"spool": spool.get("id"), "peer": peer, "at": time.time(), "mm": mm, "grams": grams}


def _addresses(host: str, local: set[str]) -> set[str]:
    try:
        found = {a[4][0] for a in socket.getaddrinfo(host, None, socket.AF_INET)}
    except (OSError, UnicodeError):
        return set()
    if found & local or any(a.startswith("127.") for a in found):      # a printer on the Hub reports from 127.0.0.1
        found.add("127.0.0.1")
    return found


def publish(client, seen: dict, local: set[str], former: dict[str, str] | None = None) -> None:
    """The Hub's side: write which spool numbers were used before and where each Klipper printer reports from. `seen`
    holds the answer per (number, `registered`): the logs are read only for a spool not looked at yet. A printer keeps
    its former names (`former`: the one it had just before a rename), as a rename leaves its spools' locations, and
    its last found addresses while its name cannot be looked up."""
    spools = client.get("spool") or []
    new = [s for s in spools if (s.get("id"), s.get("registered")) not in seen]
    if new:
        reused = spool_reuse.reused_among(new)
        seen.update({(s.get("id"), s.get("registered")): s.get("id") in reused for s in new})
    before = read(client, KNOWN, {"spools": {}, "places": {}})
    all_printers = registry.load()
    places: dict[str, list[str]] = {}
    printers: dict[str, dict] = {}
    for pid, p in all_printers.items():
        if p.family != "klipper" or not p.host:
            continue
        name, was = registry.display_name(p), before.get("printers", {}).get(pid, {})
        addresses = _addresses(p.host, local) or set(was.get("addresses", ()) if was.get("host") == p.host else ())
        taken = {registry.display_name(o).casefold() for other, o in all_printers.items() if other != pid}
        names = [*was.get("names", ()), *([former[pid]] if former and pid in former else ()), name]
        names = [n for n in dict.fromkeys(names) if n == name or n.casefold() not in taken]
        printers[pid] = {"host": p.host, "addresses": sorted(addresses), "names": names}
        for address in sorted(addresses):
            places.setdefault(address, []).extend(bstatus.location(n, "", family="klipper") for n in names)
    value = {"spools": {str(s["id"]): str(s.get("registered")) for s in spools
                        if seen.get((s.get("id"), s.get("registered")))}, "places": places, "printers": printers}
    if value != before:
        client.post(f"setting/{KNOWN}", value)


def publish_rename(pid: str, previous: str) -> None:
    """Tell the printers' port of a Klipper printer's new name at once; the Hub's main service may be stopped."""
    from .bridge.klipper import usage as kusage
    from .inventory_backends import NATIVE_URL
    from .inventory_client import InventoryClient
    try:
        if demo.is_on() or config.load().get("inventory_backend") != "native":
            return
        publish(InventoryClient(NATIVE_URL), {}, kusage._local_addrs(), {pid: previous})
    except Exception as exc:  # noqa: BLE001 - the rename stands; the Hub's next round tells the port
        log.warning("the printers' port cannot be told of a printer's new name (%s)", type(exc).__name__)


def read(client, key: str, default):
    """A setting's value through the inventory client; `default` when it was never written."""
    from .inventory_client import InventoryError
    try:
        return json.loads(client.get(f"setting/{key}")["value"])
    except InventoryError as e:
        if e.status == 404:
            return default
        raise


def merge(rows: list[dict], refused: list[dict], host: str, local: set[str], name: str, since: float) -> list[dict]:
    """A printer's usage rows (newest first) with its refused reports: the job's row says it was not booked, and a report
    without a job's row yet (or whose job was never recorded) gets a row of its own."""
    mine = [r for r in refused if r.get("at", 0) >= since]
    if not mine:
        return rows
    addresses = _addresses(host, local)
    out, skew = [dict(row) for row in rows], spool_reuse.PRINTER_SKEW_S
    for r in mine:
        if r.get("peer") not in addresses:
            continue
        # how far outside each job's span the report came: the job that holds it, else the nearest
        near = [(max((row.get("started") or row["ended"]) - r["at"], r["at"] - row["ended"], 0), i, row)
                for i, row in enumerate(out) if row.get("spool_id") == r["spool"] and row.get("ended") is not None]
        distance, _, job = min(near, default=(math.inf, 0, None))
        if distance <= skew:
            job["error"] = ERROR
            continue
        out.append({"id": f"k-refused-{int(r['at'] * 1000)}", "job": "", "file": "", "started": None, "ended": r["at"],
                    "status": "", "outcome": "unknown", "spool_id": r["spool"], "filament_mm": r.get("mm"),
                    "grams": r.get("grams"), "source": "moonraker", "material": None, "vendor": None, "name": None,
                    "color_hex": None, "printer_name": name, "error": ERROR, "undone": False, "can_undo": False})
    return sorted(out, key=lambda row: row.get("ended") or 0, reverse=True)
