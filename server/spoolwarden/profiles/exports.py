"""Download-only slicer exports, isolated from the legacy automatic sync protocol.

Trusted module descriptors contribute ExportTarget records. Generators return bytes;
the owning build validates and publishes the output. Native installation is a
separate contract and must never be inferred from this export format.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import io
import json
import logging
from pathlib import Path
import re
import shutil
import zipfile

from .. import safe_fs
from ..core.registry import ContributionRegistry
from .generate import safe_name
from .errors import ProfileError

log = logging.getLogger(__name__)
VERSION = 1
MAX_FILES = 5000
MAX_FILE = 4 << 20
MAX_TOTAL = 32 << 20
MAX_MANIFEST = 2 << 20
_KEY = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_RESERVED = frozenset(("bambu", "bambu_studio", "base", "orca", "exports"))
_MANIFEST = "EXPORT.json"


@dataclass(frozen=True)
class ExportTarget:
    key: str  # stable format identifier
    format: str  # json or ini
    schema_version: int  # native format version
    generate: Callable[[list[dict], tuple[str, ...]], Mapping[str, bytes]]


def build_registry(targets: tuple[ExportTarget, ...] = ()) -> ContributionRegistry[ExportTarget]:
    registry: ContributionRegistry[ExportTarget] = ContributionRegistry()
    for target in targets:
        if (type(target) is not ExportTarget or not _KEY.fullmatch(target.key)
                or target.key in _RESERVED or not safe_name(target.key)
                or target.format not in ("json", "ini")
                or type(target.schema_version) is not int or not 1 <= target.schema_version <= 1000
                or not callable(target.generate)):
            raise ValueError("invalid slicer export target")
        registry.register(target.key, target)
    registry.seal()
    return registry


def configured_registry() -> ContributionRegistry[ExportTarget]:
    from ..core.plugins import enabled_trusted_plugins

    return build_registry(tuple(target for plugin in enabled_trusted_plugins()
                                for target in plugin.slicer_exports))


def _name(name: str, format: str) -> bool:
    if not isinstance(name, str) or len(name) > 200:
        return False
    stem, dot, suffix = name.rpartition(".")
    return bool(dot and suffix == format and safe_name(stem)
                and name.casefold() != _MANIFEST.casefold())


def _payload(data: bytes, format: str) -> None:
    if type(data) is not bytes or not 0 < len(data) <= MAX_FILE:
        raise ValueError("invalid export payload")
    text = data.decode("utf-8")
    if "\x00" in text or (format == "json" and not isinstance(json.loads(text), dict)):
        raise ValueError("invalid export preset")


def _encode(target: ExportTarget, files: Mapping[str, bytes], stamp=None) -> tuple[bytes, dict[str, bytes]]:
    if not isinstance(files, Mapping) or not 0 < len(files) <= MAX_FILES:
        raise ValueError("invalid export file collection")
    result = {}
    seen = set()
    total = 0
    for name, data in files.items():
        if not _name(name, target.format) or name.casefold() in seen:
            raise ValueError("invalid or duplicate export file name")
        seen.add(name.casefold())
        _payload(data, target.format)
        total += len(data)
        if total > MAX_TOTAL:
            raise ValueError("export exceeds size limit")
        result[name] = data
    manifest = {"version": VERSION, "target": target.key, "format": target.format,
                "schema_version": target.schema_version, "files": [
                    {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                    for name, data in sorted(result.items())]}
    if stamp is not None:
        manifest["lineage"] = {"version": 1, "build_id": stamp}
        from .prusa import InventoryPresets
        if isinstance(files, InventoryPresets):
            for item in manifest["files"]:
                item["lineage"] = files.sources[item["name"]]
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_MANIFEST:
        raise ValueError("export manifest too large")
    return raw, result


def generate_all(folder: Path, filaments: list[dict], models: list[str],
                 registry: ContributionRegistry[ExportTarget], *, stamp=None) -> list[str]:
    """Write only within the unpublished build; isolate generator failures."""
    problems = []
    for target in registry.values():
        dest = folder / "exports" / target.key
        created = False
        try:
            raw, files = _encode(target, target.generate(deepcopy(filaments), tuple(models)), stamp)
            dest.mkdir(parents=True, exist_ok=False)
            created = True
            for name, data in files.items():
                (dest / name).write_bytes(data)
            (dest / _MANIFEST).write_bytes(raw)
        except Exception as exc:
            if created:
                shutil.rmtree(dest, ignore_errors=True)
            # Errors from a generator could include private inventory details.
            problems.append(f"{target.key}: export unavailable ({type(exc).__name__})")
            log.warning("slicer export failed: %s", target.key)
            from .. import event_sink
            event_sink.emit("extension.presets.export_failed", {"type": "hub"}, {"target": target.key})
    return problems


def _read(folder: Path, target: ExportTarget) -> tuple[bytes, dict[str, bytes]]:
    dest = folder / "exports" / target.key
    mp = dest / _MANIFEST
    if (folder.is_symlink() or dest.parent.is_symlink() or dest.is_symlink()
            or mp.is_symlink() or not mp.is_file() or mp.stat().st_size > MAX_MANIFEST):
        raise ValueError("export unavailable")
    raw = safe_fs.read_bytes(mp, max_bytes=MAX_MANIFEST + 1)
    if len(raw) > MAX_MANIFEST:
        raise ValueError("export manifest too large")
    obj = json.loads(raw)
    if (not isinstance(obj, dict) or obj.get("version") != VERSION or obj.get("target") != target.key
            or obj.get("format") != target.format or obj.get("schema_version") != target.schema_version
            or not isinstance(obj.get("files"), list) or not 0 < len(obj["files"]) <= MAX_FILES):
        raise ValueError("incompatible export manifest")
    files = {}
    seen = set()
    total = 0
    for item in obj["files"]:
        if not isinstance(item, dict):
            raise ValueError("invalid export file record")
        name = item["name"]
        if not _name(name, target.format) or name.casefold() in seen:
            raise ValueError("unsafe export name")
        seen.add(name.casefold())
        path = dest / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid export file")
        size = path.stat().st_size
        total += size
        if size != item["size"] or not 0 < size <= MAX_FILE or total > MAX_TOTAL:
            raise ValueError("export size limit")
        data = safe_fs.read_bytes(path, max_bytes=MAX_FILE + 1)
        if len(data) != size or hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError("export integrity mismatch")
        _payload(data, target.format)
        files[name] = data
    return raw, files


def available(folder: Path | None, registry: ContributionRegistry[ExportTarget]) -> list[dict]:
    if folder is None:
        return []
    out = []
    for target in registry.values():
        try:
            raw, files = _read(folder, target)
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            continue
        out.append({"target": target.key, "format": target.format, "version": VERSION,
                    "schema_version": target.schema_version, "files": len(files),
                    "manifest_sha256": hashlib.sha256(raw).hexdigest()})
    return out


def archive(folder: Path, target_key: str, registry: ContributionRegistry[ExportTarget]) -> bytes:
    try:
        target = registry.get(target_key)
        raw, files = _read(folder, target)
    except (OSError, ValueError, TypeError, KeyError):
        raise ProfileError(404, "not_found", "slicer export unavailable") from None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in [(_MANIFEST, raw), *sorted(files.items())]:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 0
            zf.writestr(info, data)
    return buf.getvalue()
