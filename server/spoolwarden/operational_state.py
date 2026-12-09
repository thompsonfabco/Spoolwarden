"""Bounded state snapshots for the Hub process's operational frameworks.

Use the existing safe atomic writer and bounded reader. These stores are owned
by the single Hub worker; do not write from a CLI, station or Web process.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import pairing, safe_fs

MAX_BYTES = 8 << 20


def read(path: Path, default):
    try:
        raw = safe_fs.read_bytes(path, max_bytes=MAX_BYTES + 1)
    except FileNotFoundError:
        return default
    if len(raw) > MAX_BYTES:
        raise ValueError("operational state exceeds size limit")
    return json.loads(raw)


def write(path: Path, data) -> None:
    raw = json.dumps(data, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise ValueError("operational state exceeds size limit")
    pairing.make_state_dir(path.parent)
    pairing._write_atomic(path, raw, 0o600, state_owned=True)
