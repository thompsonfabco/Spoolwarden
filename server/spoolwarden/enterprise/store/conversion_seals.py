"""The seals of a conversion (T06-7, TF-22): `<store>.moved-to-postgresql` beside each store that moved, holding the run's
cutover id, so that no program opens the old file again. They are the last step before activation (T07), inside the
freeze. The journal is written first; a partial set is completed, another run's seal stops, and only this run's seals
are ever removed."""
from __future__ import annotations

import hashlib
import io
import os
import xml.etree.ElementTree as ET
from pathlib import Path

from ... import datastore_mode as dm, safe_fs
from ...import_adapters import core
from ...inventory import import_rows
from . import conversion_files as files
from . import conversion_freeze as freezer

JOURNAL = "seals.xml"       # in the run's folder, written before the first seal
_STAGE_REPORT = "report.pending.xml"    # the report in a staging folder of the old importer (I15)


def _forms(*names: str) -> tuple[str, ...]:
    """A state document in both of its forms: the program opens either."""
    return tuple(f"{name}.{suffix}" for name in names for suffix in ("xml", "json"))


# Where the stores lie that the adapters import, below the folders of core.Source. A folder store is sealed as a folder.
PLACES: dict[str, tuple[str, ...]] = {
    "inventory": ("inventory.db", "inventory-meta.db"),
    "etc": ("anthropic_key", "local_intake_token", "github_token", "inventory-api-clients.xml",
            "enterprise/last-drill.xml"),
    "web": (*_forms("push", "oauth"), "vapid.pem", "failed"),
    "backups": freezer.FOLLOW_QUEUES,
    "state": (
        "inventory-observations.sqlite3", "inventory-epochs", "inventory-import-report.xml", "intake-saves",
        "inventory-health.sqlite3", "inventory-preferences.sqlite3", "webhook-delivery.sqlite3",
        "overview-layout.sqlite3", "storage.xml", "events", "failed", "intake-history", "profiles", "library",
        "library-local", "production", "print-management", "work-admission", "reader-seen", "web/reader_tokens",
        "printer-care", "printer-observations", "environment/drying", "environment/policies", "pairing_hub_id.xml",
        "alert-schedule-*.json", "telemetry-history.json.page-*", "telemetry-history.json.projection-*",
        *_forms("reads", "orders", "printers", "devices", "pending", "spent", "station-requests", "pc-sync-bindings",
                "reader-config", "pins", "alerts", "firstrun", "languages", "voice", "inventory-equivalence",
                "inventory-recalls", "shopping-list", "operational-rules", "telemetry-history", "workshop-digests",
                "maintenance-schedule", "operations-assurance", "printer-maintenance-request",
                "printer-maintenance-status", "printer-slot-rename", "environment/sensors", "environment/battery"),
        "printers/*/usage", "printers/*/usage.jsonl",
        *_forms("printers/*/usage", "printers/*/slotmap", "printers/*/mapping", "printers/*/slottest-snapshot"),
        "printers/*/detected.xml", "printers/*/slot-map.xml", "printers/*/manual-map-offered",
        "cost-currency-*.json"),
}


def places(live: core.Source) -> list[tuple[str, Path]]:
    """(name as in the snapshot, live path) of every store to seal. A fixed name is sealed when its folder is there, so
    that the store cannot be made anew; a pattern, only for what it matches."""
    out: dict[str, Path] = {}
    for top, patterns in PLACES.items():
        root = getattr(live, top)
        if root is None or not root.is_dir():
            continue
        for pattern in patterns:
            parent, _, last = pattern.rpartition("/")
            if "*" in last:
                found = sorted(p for p in root.glob(pattern) if not p.name.endswith(dm.SEAL_SUFFIX))
            elif "*" in parent:
                found = sorted(folder / last for folder in root.glob(parent) if folder.is_dir())
            else:
                found = [root / pattern] if (root / pattern).parent.is_dir() else []
            for path in found:
                out[f"{top}/{path.relative_to(root).as_posix()}"] = path
    if live.inventory is not None and live.inventory.parent.is_dir():    # the old importer's reports left in staging
        for stage in sorted(live.inventory.parent.glob(f"{import_rows._STAGE}*")):
            if stage.is_dir():
                out[f"{stage.name}/{_STAGE_REPORT}"] = stage / _STAGE_REPORT
    return list(out.items())


def _digest(name: str, entries: dict[str, str]) -> str:
    """The source digest of a store from the snapshot's manifest: a file's own, a folder's over its files, "" when the
    store was not there."""
    if name in entries:
        return entries[name]
    below = sorted((n, d) for n, d in entries.items() if n.startswith(name + "/"))
    if not below:
        return ""
    return hashlib.sha256("".join(f"{n}\0{d}\n" for n, d in below).encode("utf-8", "surrogatepass")).hexdigest()


def _write(path: Path, data: bytes, mode: int) -> None:
    pending = path.with_name(path.name + ".tmp")
    with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(pending, mode)         # the umask does not decide who may read a seal
    os.replace(pending, path)
    if os.name != "nt":
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


def _put(live: core.Source, seal_file: Path, data: bytes) -> None:
    """Write one seal into a folder a service user owns: through the checked folder, never through a link."""
    try:
        with files.folder(live, seal_file.parent) as dfd:
            files.write(dfd, seal_file.name, io.BytesIO(data), seal_file, mode=0o644)
    except safe_fs.Refused as exc:
        raise freezer.FreezeRefused("link", str(exc)) from exc


def seal(live: core.Source, run: freezer.Conversion) -> list[dict[str, str]]:
    """Seal every store with the run's cutover id and answer the journal: path, run, cutover id, source digest. Nothing
    is written when any store carries another seal, or when a source is not what the snapshot holds."""
    if not run.hashes_complete:
        raise freezer.FreezeRefused("snapshot", "the snapshot is not complete: nothing is sealed")
    folder = run.source.state.parent
    try:
        moved = freezer.changed(folder, live)
    except safe_fs.Refused as exc:
        raise freezer.FreezeRefused("link", str(exc)) from exc
    if moved:
        raise freezer.FreezeRefused("changed", "these changed after the snapshot, abandon this run: " + ", ".join(moved))
    manifest = ET.parse(folder / freezer.MANIFEST).getroot()
    digests = {e.get("name"): e.get("sha256") for e in manifest.findall("entry") if e.get("sha256")}
    stores = places(live)
    foreign = [str(path) for _name, path in stores if dm.is_sealed(path) and dm.read_seal(path) != run.cutover_id]
    if foreign:
        raise freezer.FreezeRefused("foreign_seal", "another run's seal is beside: " + ", ".join(foreign))
    journal = [{"path": str(path), "run_id": run.run_id, "cutover_id": run.cutover_id,
                "sha256": _digest(name, digests)} for name, path in stores]
    root = ET.Element("seals", version="1")
    for item in journal:
        ET.SubElement(root, "seal", item)
    _write(folder / JOURNAL, ET.tostring(root, encoding="utf-8", xml_declaration=True), 0o600)
    for _name, path in stores:
        if not dm.is_sealed(path):
            _put(live, dm.seal_path(path), (run.cutover_id + "\n").encode("ascii"))
    return journal


def remove(cutover_id: str, live: core.Source) -> None:
    """Remove the seals that hold `cutover_id`, and no other: those of the known places (the follow queues lie outside
    what the seal scan reads) and any the scan finds; with them the pending files of a stopped write."""
    stores = [path for _name, path in places(live)]
    stores += [s.with_name(s.name.removesuffix(dm.SEAL_SUFFIX)) for s in dm.find_seals()]
    for store in stores:
        seal_file = dm.seal_path(store)
        safe_fs.unlink(seal_file.with_name(files.pending_name(seal_file.name)), missing_ok=True)
        if dm.is_sealed(store) and dm.read_seal(store) == cutover_id:
            safe_fs.unlink(seal_file, missing_ok=True)
