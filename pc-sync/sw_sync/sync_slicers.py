"""Declarative slicer adapter registry and path/format helpers for sw_sync."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from . import installer, orca_opc, prusa, superslicer, zips
from .export_install import NativeAdapter
from .store import win_long_path
from .studio import OrcaFolders

BAMBU = installer.BAMBU
ORCA = installer.ORCA
PRUSA = "PrusaSlicer"

ORCA_UNSUPPORTED = (
    "the server does not take Orca Slicer presets (update Spoolwarden on the Hub); "
    "only Bambu Studio is synced"
)
ORCA_NO_TARGET = (
    "the server makes no Orca Slicer presets (no Orca printers are set up there); only Bambu Studio "
    "is synced"
)


@dataclass(frozen=True)
class SlicerAdapter:
    """Declarative specification of a supported slicer's preset layout and server keys."""

    key: str
    app_name: str
    tree_name: str
    live_kind: str
    system_kind: str
    live_subpath: tuple[str, ...]
    preset_format: str
    server_live_hash_key: str
    server_system_hash_key: str
    server_target_key: str | None = None
    supports_secondaries: bool = False
    supports_system_fingerprint: bool = False
    native: NativeAdapter | None = None


_BUILTIN_ADAPTERS: dict[str, SlicerAdapter] = {
    "bambu": SlicerAdapter(
        key="bambu",
        app_name=BAMBU,
        tree_name="base",
        live_kind="live",
        system_kind="system",
        live_subpath=("base",),
        preset_format="json",
        server_live_hash_key="live_hash",
        server_system_hash_key="system_hash",
        server_target_key=None,
        supports_secondaries=True,
        supports_system_fingerprint=False,
    ),
    "orca": SlicerAdapter(
        key="orca",
        app_name=ORCA,
        tree_name="orca",
        live_kind="orca_live",
        system_kind="orca_system",
        live_subpath=(),
        preset_format="json",
        server_live_hash_key="orca_live_hash",
        server_system_hash_key="orca_system_hash",
        server_target_key="orca_target",
        supports_secondaries=False,
        supports_system_fingerprint=True,
    ),
    "prusa": SlicerAdapter(
        key="prusa",
        app_name=PRUSA,
        native=prusa.ADAPTER,
        tree_name="prusa",
        live_kind="prusa_live",
        system_kind="prusa_system",
        live_subpath=("filament",),
        preset_format="ini",
        server_live_hash_key="prusa_live_hash",
        server_system_hash_key="prusa_system_hash",
        server_target_key="prusa_target",
        supports_secondaries=False,
        supports_system_fingerprint=False,
    ),
    "superslicer": SlicerAdapter(
        key="superslicer",
        app_name="SuperSlicer",
        tree_name="superslicer",
        live_kind="superslicer_live",
        system_kind="superslicer_system",
        live_subpath=("filament",),
        preset_format="ini",
        server_live_hash_key="superslicer_live_hash",
        server_system_hash_key="superslicer_system_hash",
        native=superslicer.ADAPTER,
    ),
}

def build_adapter_registry(extra: tuple[SlicerAdapter, ...] = ()) -> Mapping[str, SlicerAdapter]:
    """Assemble trusted adapters without permitting replacement or path traversal."""
    adapters = {}
    for adapter in (*_BUILTIN_ADAPTERS.values(), *extra):
        if not isinstance(adapter, SlicerAdapter):
            raise TypeError("expected SlicerAdapter")
        if adapter.key in adapters:
            raise ValueError("duplicate slicer key")
        parts = (adapter.key, adapter.tree_name, *adapter.live_subpath)
        if any(not isinstance(p, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", p)
               or not zips._safe_name(p + ".json") for p in parts):
            raise ValueError("invalid slicer path component")
        if adapter.preset_format not in ("json", "ini"):
            raise ValueError("unsupported preset format")
        native = adapter.native
        if native is not None and (type(native) is not NativeAdapter or native.key != adapter.key
                                   or native.format != adapter.preset_format
                                   or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", native.key)
                                   or type(native.schema_version) is not int or not 1 <= native.schema_version <= 1000
                                   or not all(callable(fn) for fn in (native.destination, native.running, native.validate))):
            raise ValueError("incompatible native slicer adapter")
        identifiers = (adapter.live_kind, adapter.system_kind, adapter.server_live_hash_key,
                       adapter.server_system_hash_key, *([adapter.server_target_key] if adapter.server_target_key else []))
        if len(set(identifiers)) != len(identifiers) or any(
                not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key)
                for key in identifiers):
            raise ValueError("invalid or conflicting slicer identifiers")
        for existing in adapters.values():
            used = (existing.live_kind, existing.system_kind, existing.server_live_hash_key,
                    existing.server_system_hash_key, existing.server_target_key)
            if (adapter.tree_name.casefold() == existing.tree_name.casefold()
                    or adapter.key.casefold() == existing.key.casefold()
                    or set(identifiers) & set(used)):
                raise ValueError("conflicting slicer storage or archive kind")
        adapters[adapter.key] = adapter
    return MappingProxyType(adapters)


SLICER_ADAPTERS = build_adapter_registry()


def native_adapters() -> dict[str, NativeAdapter]:
    return {key: spec.native for key, spec in SLICER_ADAPTERS.items() if spec.native is not None}


LABELS: dict[str, str] = {
    "live": "live presets",
    "system": "Bambu Studio system presets",
    "orca_live": "Orca Slicer live presets",
    "orca_system": "Orca Slicer system presets",
    "prusa_live": "PrusaSlicer live presets",
    "prusa_system": "PrusaSlicer system presets",
}


def get_adapter(key: str, *, adapters: Mapping[str, SlicerAdapter] = SLICER_ADAPTERS) -> SlicerAdapter:
    """Return the registered SlicerAdapter for `key`."""
    return adapters[key]


def live_preset_dir(adapter: SlicerAdapter, user_filament: Path) -> Path:
    """Return the live preset directory for `adapter` under `user_filament`."""
    return user_filament.joinpath(*adapter.live_subpath) if adapter.live_subpath else user_filament


def backup_preset_dir(adapter: SlicerAdapter, backup_root: Path) -> Path:
    """Return the backup preset directory for `adapter` under `backup_root`."""
    return backup_root.joinpath(*adapter.live_subpath) if adapter.live_subpath else backup_root


def snapshot_preset_dir(adapter: SlicerAdapter, installed_root: Path) -> Path:
    """Return the installed snapshot directory for `adapter`."""
    return installed_root / adapter.tree_name


def orca_system_fingerprint(orca: OrcaFolders) -> str:
    """Stat fingerprint of every file `zips.orca_system(orca)` reads: `(rel_path, mtime_ns, size)`, and the
    pack reader's number, so that a PC Sync that reads more packs again."""
    h = hashlib.sha256(f"reader {orca_opc.READER}\n".encode("ascii"))
    entries: list[tuple[str, Path]] = [
        (f"BBL/filament/{rel}", p)
        for rel, p in zips.preset_files(orca.system_bbl)
        if rel.casefold().endswith(".json")
    ]
    if orca.library_opc is not None:
        entries.append((f"{zips.LIBRARY_INDEX}:{orca.library_opc.name}", orca.library_opc))
    if orca.system_opc is not None:
        for path in (orca.system_opc, orca.system_opc.with_suffix(".json")):  # the .json says which form wins
            if win_long_path(path).is_file():
                entries.append((f"BBL{path.suffix}", path))
    for rel, path in sorted(entries, key=lambda t: t[0]):
        st = win_long_path(path).stat()
        h.update(f"{rel}\0{st.st_mtime_ns}\0{st.st_size}\n".encode("utf-8"))
    return h.hexdigest()


def format_apps(has_bambu: bool, orca_on: bool) -> str:
    """Format the active slicer app names for log and status messages."""
    if not has_bambu:
        return ORCA
    return f"{BAMBU} / {ORCA}" if orca_on else BAMBU
