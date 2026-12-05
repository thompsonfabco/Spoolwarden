"""Validate negotiated export archives; never write or install extracted files."""
from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import zipfile

from . import zips

MAX_FILES = 5000
MAX_FILE = 4 << 20
MAX_TOTAL = 32 << 20
MAX_MANIFEST = 2 << 20


class VerifiedFiles(dict):
    """File bytes linked to the exact manifest whose digest and members were verified."""

    def __init__(self, lineage):
        super().__init__()
        self.lineage = lineage
        self.digests = {}


def read_archive(data: bytes, *, target: str, format: str, schema_version: int,
                 manifest_sha256: str, expected_build: str | None = None) -> dict[str, bytes]:
    if (format not in ("json", "ini") or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", target)
            or type(schema_version) is not int or not 1 <= schema_version <= 1000
            or not re.fullmatch(r"[0-9a-f]{64}", manifest_sha256)
            or len(data) > MAX_TOTAL + MAX_MANIFEST + (2 << 20)):
        raise ValueError("invalid export negotiation")
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = zf.infolist()
        if not 2 <= len(infos) <= MAX_FILES + 1:
            raise ValueError("invalid export entry count")
        entries = {}
        folded = set()
        total = 0
        for info in infos:
            name = info.filename
            if (name.casefold() in folded or info.is_dir() or info.flag_bits & 1
                    or info.orig_filename != name or "\\" in info.orig_filename
                    or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)):
                raise ValueError("invalid export entry")
            folded.add(name.casefold())
            if name == "EXPORT.json":
                if not 0 < info.file_size <= MAX_MANIFEST:
                    raise ValueError("invalid export manifest size")
            else:
                stem, dot, suffix = name.rpartition(".")
                if (not dot or suffix != format or not zips._safe_name(stem + ".json")
                        or not 0 < info.file_size <= MAX_FILE):
                    raise ValueError("invalid export filename or size")
                total += info.file_size
            entries[name] = info
        if total > MAX_TOTAL or "EXPORT.json" not in entries:
            raise ValueError("invalid export archive size")
        raw = zf.read(entries.pop("EXPORT.json"))
        if hashlib.sha256(raw).hexdigest() != manifest_sha256:
            raise ValueError("export manifest integrity mismatch")
        obj = json.loads(raw)
        if (not isinstance(obj, dict) or obj.get("version") != 1 or obj.get("target") != target
                or obj.get("format") != format or obj.get("schema_version") != schema_version
                or not isinstance(obj.get("files"), list) or len(obj["files"]) != len(entries)):
            raise ValueError("incompatible export manifest")
        lineage = obj.get("lineage")
        if lineage is not None:
            if (not isinstance(lineage, dict) or type(lineage.get("version")) is not int or lineage["version"] != 1
                    or not isinstance(lineage.get("build_id"), str)
                    or not re.fullmatch(r"[0-9]{8}-[0-9]{6}(?:-[1-9][0-9]{0,5})?", lineage["build_id"])
                    or (expected_build is not None and lineage["build_id"] != expected_build)):
                raise ValueError("invalid export build lineage")
            lineage = {"version": 1, "build_id": lineage["build_id"], "target": target,
                       "manifest_sha256": manifest_sha256}
        out = VerifiedFiles(lineage)
        for item in obj["files"]:
            if not isinstance(item, dict):
                raise ValueError("invalid export file record")
            name = item.get("name")
            if not isinstance(name, str) or name not in entries or name in out:
                raise ValueError("unlisted or duplicate export file")
            info = entries[name]
            if item.get("size") != info.file_size:
                raise ValueError("export file size mismatch")
            payload = zf.read(info)
            if hashlib.sha256(payload).hexdigest() != item.get("sha256"):
                raise ValueError("export file integrity mismatch")
            text = payload.decode("utf-8")
            if "\x00" in text or (format == "json" and not isinstance(json.loads(text), dict)):
                raise ValueError("invalid export preset")
            out[name] = payload
            out.digests[name] = item["sha256"]
        return out
