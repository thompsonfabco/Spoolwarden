"""Compact UTC-day projection evidence referenced by the shared telemetry snapshot."""
from __future__ import annotations

import hashlib
import logging
import re

from . import datastore_mode, operational_state, safe_fs

DAY_LIMIT = 1024  # Keep more than three measurements per five-minute interval for one source.
READ_LIMIT = 64000  # Bound memory used for a multi-device projection request.
FIELDS = ("receiver", "epoch", "sequence", "binding_revision", "location", "observed_at_estimate", "received_at",
          "quality", "humidity_pct", "temperature_c", "transition", "reference", "policy_revision", "policy_authority")  # Projection inputs only.


def _path(index, day, source, copy):
    digest = hashlib.sha256(source.encode()).hexdigest()
    return index.with_name(f"{index.name}.projection-{int(day)}-{digest}-{copy}")


def _guarded_path(index, day, source, copy):
    datastore_mode.guard_store("O07", index)
    page = _path(index, day, source, copy)
    datastore_mode.guard_store("O09", page)
    return page


def retained_paths(index):
    datastore_mode.guard_store("O07", index)
    names = re.compile(re.escape(index.name) + r"\.projection-[0-9]+-[a-f0-9]{64}-[01]")
    for name in safe_fs.listdir(index.parent):
        if names.fullmatch(name):
            page = index.with_name(name)
            datastore_mode.guard_store("O09", page)
            yield page


def read(index, day, source, ref):
    if type(ref) is not int or ref not in (0, 1):
        raise ValueError("Invalid environmental projection page reference")
    rows = operational_state.read(_guarded_path(index, day, source, ref), None)
    if not isinstance(rows, list) or not 1 <= len(rows) <= DAY_LIMIT:
        raise ValueError("Environmental projection page is unavailable")
    return rows


def append(index, day, source, bucket, observation):
    prepare_append(index, day, source, bucket, observation)()


def prepare_append(index, day, source, bucket, observation):
    """Check projection access now and defer publication until history pages have been written."""
    old = bucket.get("projection_copy")
    rows = [] if old is None else read(index, day, source, old)
    row = {k: observation[k] for k in FIELDS if k in observation}
    rows.append(row)
    if len(rows) > DAY_LIMIT:
        rows = rows[-DAY_LIMIT:]
        # Preserve a discontinuity before the retained suffix even for a policy with a very long maximum gap.
        if "quality" in rows[0]:
            rows[0] = {**rows[0], "quality": "retention_gap", "temperature_c": None, "humidity_pct": None}
    copy = 0 if old is None else 1 - old
    _guarded_path(index, day, source, copy)

    def write_projection():
        operational_state.write(_guarded_path(index, day, source, copy), rows)
        safe_fs.fsync_dir(index.parent)
        bucket["projection_copy"] = copy
        bucket["projection_from"] = rows[0]["received_at"]

    return write_projection


def _expired(old_days, current):
    for day in old_days.keys() - current.keys():
        for source, bucket in old_days[day].items():
            if "projection_copy" in bucket:
                for copy in (0, 1):
                    yield day, source, copy


def check_retirement(index, old_days, current):
    for day, source, copy in _expired(old_days, current):
        _guarded_path(index, day, source, copy)


def retire(index, old_days, current, *, committed=False):
    for day, source, copy in _expired(old_days, current):
        try:
            safe_fs.unlink(_guarded_path(index, day, source, copy), missing_ok=True)
        except datastore_mode.DatastoreRefused as exc:
            if not committed:
                raise
            # A new seal after publication must not turn an accepted observation into a retry.
            logging.getLogger(__name__).warning("Projection cleanup deferred: %s. %s", exc, exc.action)
            continue
        except OSError:
            logging.getLogger(__name__).warning("Could not retire an expired projection page")
