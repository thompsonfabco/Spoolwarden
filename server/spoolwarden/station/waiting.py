"""The station's saves that have no final answer yet: each is kept as it was sent, until the Hub says how it ended.

Responsibility: one file per pairing and tag in `<state>/station-saves/`, written before the request leaves and read again
after a restart, so that the next press sends exactly the same. When a save is over, the Hub says (`save_state`); which
step the panel shows is `flow`'s.

How to extend in 2 steps:
1. A new field of the save request needs nothing here: the whole request is kept.
2. A new answer of the Hub that ends a save goes into `is_over`, with a test in tests/test_station_waiting.py."""
from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from pathlib import Path

from .. import config, pairing, tags
from ..profiles import statexml

log = logging.getLogger("intake-station")  # the station's one log

TAG = "station-save"  # the root element of a file
KEEP = 30 * 24 * 3600  # seconds an unanswered save is kept: the Hub keeps its own record as long (save_records)


def _path(api, uid: str) -> Path:
    """The file of this pairing's save for the tag `uid`: another Hub or a new pairing does not find it."""
    owner = [getattr(api, "fp", ""), getattr(api, "token", ""), tags.normalize_uid(uid)]
    return config.paths().state / "station-saves" / (hashlib.sha256(json.dumps(owner).encode()).hexdigest() + ".xml")


def load(api, uid: str) -> dict | None:
    """The request that waits for an answer, or None. A file that cannot be read counts as none: the tag itself still
    keeps a second spool out (the Hub links it once)."""
    try:
        body = statexml.loads(_path(api, uid).read_bytes(), TAG)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("a waiting save cannot be read: %s", e)
        return None
    sound = isinstance(body, dict) and body.get("save_id") and body.get("filament") and body.get("gross_g")
    return body if sound else None


def keep(api, body: dict) -> dict:
    """Give a new save its id and store it before it is sent. OSError when the disk refuses: then nothing may be sent."""
    body = {**body, "save_id": str(uuid.uuid4())}
    path = _path(api, body["uid"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for old in path.parent.glob("*.xml"):
        if time.time() - old.stat().st_mtime > KEEP:
            old.unlink(missing_ok=True)
    pairing._write_atomic(path, statexml.dumps(TAG, body), 0o600)
    return body


def drop(api, body: dict) -> None:
    """This save is over. A newer one of the same tag stays."""
    kept = load(api, body["uid"])
    if kept is None or kept["save_id"] != body["save_id"]:
        return
    try:
        _path(api, body["uid"]).unlink(missing_ok=True)
    except OSError as e:            # sending it again is harmless: the Hub answers with the same spool
        log.warning("a finished save cannot be removed: %s", e)


def is_over(status: int, reply: dict) -> bool:
    """The Hub said how the save ended. No answer, and any answer that does not name the save (an older Hub's), is not that."""
    return (status == 200 and bool(reply.get("spool_id"))) or reply.get("save_state") in ("none", "over")
