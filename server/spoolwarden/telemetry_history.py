"""Bounded durable history for operational measurements.

Only the Hub process writes these snapshots. Trusted callers must authenticate
and authorize sources before recording; the existing printer/station pollers
supply their own registered identities. Completed pages stay immutable across
appends. Retention and capacity apply across all sources.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from itertools import chain
from datetime import datetime, timezone
import math
import logging
import os
from pathlib import Path
import re
import threading
import time

from . import config, datastore_mode, demo, moved_store, operational_state, safe_fs, telemetry_pages, telemetry_projection_pages
from .enterprise.store.repos import operations_b
from .telemetry import checked_sample

FILE = "telemetry-history.json"
CAPACITY = 10000
RETENTION = 30 * 86400
log = logging.getLogger(__name__)
_SNAPSHOT_LOCK = threading.RLock()  # Coordination across Hub API and setup views of the same paged store.


@contextmanager
def snapshot_lock(index_path, *, code="O07"):
    """Hold across backup capture or writer publication of this index and its immutable pages."""
    if moved_store.in_database(code):
        yield  # the rows are the store: a transaction does this, and there are no files to hold still
        return
    from .events.sqlite_backend import _FileLock
    from . import pairing

    path = Path(index_path)
    datastore_mode.guard_store(code, path)
    pairing.make_state_dir(path.parent)
    def give(fd):
        if getattr(os, "geteuid", lambda: -1)() == 0:
            owner = path.parent.stat()
            os.fchown(fd, owner.st_uid, owner.st_gid)
    lock = path.with_name("." + path.name + ".snapshot-lock")
    with _SNAPSHOT_LOCK, _FileLock(lock, needed=True, give=give):
        datastore_mode.guard_store(code, path)
        yield


def remove_left_files(path: Path | None = None) -> None:
    """At the Hub's start: remove the temp files that a stop in the middle of a write left. Every writer of the index
    and its pages holds the snapshot lock, so a temp file seen while it is held is in use by no process."""
    path = path if path is not None else config.paths().state / FILE
    names = re.compile(re.escape(path.name) + r"\..+\.tmp")  # temp names of the index, its pages and projections
    try:
        # look first: a start with nothing left takes no lock and makes no folder
        if moved_store.in_database("O07") or not any(map(names.fullmatch, safe_fs.listdir(path.parent))):
            return
        with snapshot_lock(path):
            for name in safe_fs.listdir(path.parent):
                if names.fullmatch(name):
                    safe_fs.unlink(path.with_name(name), missing_ok=True)
    except FileNotFoundError:
        return
    except (OSError, ValueError, datastore_mode.DatastoreRefused) as e:
        log.warning("telemetry history: unfinished writes were not removed: %s", e)


class TelemetryHistory:
    def __init__(self, registry, *, path: Path | None = None, capacity: int = CAPACITY,
                 retention_seconds: int = RETENTION):
        if not registry.is_sealed or type(capacity) is not int or not 1 <= capacity <= 20000:
            raise ValueError("invalid telemetry history configuration")
        if type(retention_seconds) is not int or not 1 <= retention_seconds <= 90 * 86400:
            raise ValueError("invalid telemetry retention")
        self.registry = registry
        self.path = path
        self.capacity = capacity
        self.retention = retention_seconds
        self._lock = _SNAPSHOT_LOCK

    def _path(self) -> Path:
        return self.path if self.path is not None else demo.where(config.paths().state / FILE, FILE)

    def _snapshot(self, path):
        datastore_mode.guard_store("O07", path)
        return operational_state.read(path, {"version": 1, "samples": []})

    def _index(self, path):
        return telemetry_pages.unpack(self._snapshot(path))

    def _recent(self, rows, now):
        out = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("invalid telemetry row")
            # Keep disabled definitions out of active reads, but retain valid recent rows.
            # A reading may be dated later than this clock, which ran ahead and was set back. It was accepted under
            # the Hub's own time, so it is kept and shown; it must not stop the history.
            at = row.get("at")
            if type(at) not in (int, float) or not 0 <= at < math.inf:
                raise ValueError("invalid sample timestamp")
            if at > now - self.retention:
                out.append(row)
        return out[-self.capacity:]

    def _load(self, path, now):
        if moved_store.in_database("O07"):
            with moved_store.read() as tx:
                rows = operations_b.samples(tx, now - self.retention, self.capacity)
            return self._recent(rows, now)
        pages, tail = self._index(path)
        rows = [row for ref in pages for row in telemetry_pages.read_page(path, ref)]
        return self._recent(rows + tail, now)

    def record_many(self, measurements, *, real_only=False):
        now = time.time()
        if len(measurements) > 1000:
            raise ValueError("too many telemetry samples")
        rows = [asdict(checked_sample(self.registry, key, source, value, now))
                for key, source, value in measurements]
        if not rows:
            return 0
        with self._lock:
            if real_only and demo.is_on():
                raise ValueError("real measurements unavailable during demo")
            path = self._path()
            if real_only and demo.is_on():
                raise ValueError("real measurements unavailable during demo")
            if moved_store.in_database("O07"):
                with moved_store.write() as tx:
                    operations_b.lock_history(tx)
                    for row in rows:
                        operations_b.add_sample(tx, row)
                    self._trim(tx, now)
                return len(rows)
            with snapshot_lock(path):
                snapshot = self._snapshot(path)
                pages, tail = telemetry_pages.unpack(snapshot)
                days = self._days(snapshot, now)
                telemetry_projection_pages.check_retirement(path, snapshot.get("observation_days", {}), days)
                telemetry_pages.publish(path, pages, self._recent(tail, now) + rows, self.capacity,
                                        cursors=snapshot.get("observation_cursors"), rollups=days)
                telemetry_projection_pages.retire(path, snapshot.get("observation_days", {}), days, committed=True)
        return len(rows)

    def _days(self, snapshot, now):
        # Include the current incomplete UTC day; each source has at most one bucket per day.
        cutoff = int((now - self.retention) // 86400)
        return {day: rows for day, rows in snapshot.get("observation_days", {}).items() if int(day) >= cutoff}

    def _first_day(self, now):
        return int((now - self.retention) // 86400)

    def _trim(self, tx, now):
        operations_b.trim_history(tx, expired=now - self.retention, capacity=self.capacity, first_day=self._first_day(now))

    def daily_observations(self, metric, source):
        self.registry.get(metric)
        if not source:
            raise ValueError("scoped observation source required")
        with self._lock:
            if moved_store.in_database("O07"):
                with moved_store.read() as tx:
                    stored = operations_b.day_buckets(tx, source, self._first_day(time.time()))
                days = {str(day): {source: bucket} for day, bucket in stored}
            else:
                days = self._days(self._snapshot(self._path()), time.time())
        return [{"utc_day": int(day), **rows[source]} for day, rows in sorted(days.items(), key=lambda r: int(r[0]))
                if source in rows and rows[source]["metric"] == metric]

    def record_observation(self, metric, source, value, metadata, *, epoch, sequence, aggregate_value=None, retain_projection=False):
        """Commit one trusted, normalized pair and its delivery cursor in the same snapshot."""
        if type(sequence) is not int or not 0 <= sequence < 2**63 or not isinstance(epoch, str) or len(epoch) != 36:
            raise ValueError("invalid observation cursor")
        now = time.time()
        row = asdict(checked_sample(self.registry, metric, source, value, now))
        row["observation"] = {**metadata, "received_at": now, "epoch": epoch, "sequence": sequence}
        with self._lock:
            if demo.is_on():
                raise ValueError("real measurements unavailable during demo")
            path = self._path()
            if moved_store.in_database("O07"):
                return self._record_row(row, source, epoch, sequence, now, aggregate_value, retain_projection)
            with snapshot_lock(path):
                snapshot = self._snapshot(path)
                cursors = snapshot.get("observation_cursors", {})
                # Registration bounds enrollment. Retired identities still protect against stale retries.
                if source not in cursors and len(cursors) >= 512:
                    raise ValueError("observation enrollment capacity reached")
                previous = cursors.get(source)
                if previous and previous[0] == epoch and sequence <= previous[1]:
                    return 0
                cursors[source] = [epoch, sequence]
                pages, tail = telemetry_pages.unpack(snapshot)
                days = self._days(snapshot, now)
                telemetry_projection_pages.check_retirement(path, snapshot.get("observation_days", {}), days)
                bucket = days.setdefault(str(int(now // 86400)), {}).setdefault(source, {
                    "metric": metric, "samples": 0, "valid": 0, "minimum": None, "maximum": None,
                    "first_received": now, "last_received": now})
                write_projection = None
                if retain_projection:
                    write_projection = telemetry_projection_pages.prepare_append(
                        path, str(int(now // 86400)), source, bucket, row["observation"])
                self._count(bucket, now, aggregate_value)
                telemetry_pages.publish(path, pages, self._recent(tail, now) + [row], self.capacity,
                                        cursors=cursors, rollups=days, write_projection=write_projection)
                telemetry_projection_pages.retire(path, snapshot.get("observation_days", {}), days, committed=True)
        return 1

    @staticmethod
    def _count(bucket, now, corrected):
        bucket["samples"] += 1
        bucket["last_received"] = now
        if type(corrected) in (int, float) and math.isfinite(corrected):
            bucket["minimum"] = corrected if not bucket["valid"] else min(corrected, bucket["minimum"])
            bucket["maximum"] = corrected if not bucket["valid"] else max(corrected, bucket["maximum"])
            bucket["valid"] += 1

    def _record_row(self, row, source, epoch, sequence, now, aggregate_value, retain_projection):
        """`record_observation` in the database: cursor, sample, day and evidence in one transaction."""
        day = int(now // 86400)
        with moved_store.write() as tx:
            operations_b.lock_history(tx)
            previous = operations_b.CURSORS.get(tx, source)
            if previous is None and len(operations_b.CURSORS.rows(tx)) >= 512:
                raise ValueError("observation enrollment capacity reached")
            if previous and previous["epoch"] == epoch and sequence <= previous["sequence"]:
                return 0
            operations_b.CURSORS.put(tx, {"source": source, "epoch": epoch, "sequence": sequence})
            bucket = operations_b.day_bucket(tx, day, source) or {
                "metric": row["metric"], "samples": 0, "valid": 0, "minimum": None, "maximum": None,
                "first_received": now, "last_received": now}
            if retain_projection:
                observation = row["observation"]
                kept = {k: observation[k] for k in telemetry_projection_pages.FIELDS if k in observation}
                bucket["projection_from"] = operations_b.add_evidence(
                    tx, day, source, kept, telemetry_projection_pages.DAY_LIMIT)
                bucket["projection_copy"] = 1 - bucket.get("projection_copy", 1)
            self._count(bucket, now, aggregate_value)
            operations_b.put_day(tx, day, source, bucket)
            operations_b.add_sample(tx, row)
            self._trim(tx, now)
        return 1

    def record(self, metric, source, value):
        return self.record_many([(metric, source, value)])

    def _rows(self, metric, source, limit, observations):
        self.registry.get(metric)
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError("invalid telemetry limit")
        with self._lock:
            path, now = self._path(), time.time()
            if moved_store.in_database("O07"):
                matches = [row for row in self._load(path, now)
                           if row.get("metric") == metric and (source is None or source == row.get("source"))
                           and (not observations or isinstance(row.get("observation"), dict))]
                return tuple(matches[-limit:])
            pages, tail = self._index(path)
            older = (telemetry_pages.read_page(path, ref) for ref in reversed(pages))
            remaining = self.capacity
            matches = []
            for block in chain((tail,), older):
                recent = self._recent(block, now)[-remaining:]
                for row in reversed(recent):
                    if row.get("metric") == metric and (source is None or source == row.get("source")):
                        if observations and not isinstance(row.get("observation"), dict):
                            continue
                        matches.append(row)
                        if len(matches) == limit:
                            break
                remaining -= len(recent)
                if len(matches) == limit or not remaining:
                    break
            return tuple(reversed(matches))

    def read(self, metric, *, source=None, limit=1000):
        return tuple(checked_sample(self.registry, metric, row["source"], row["value"], row["at"])
                     for row in self._rows(metric, source, limit, False))

    def observations(self, metric, source, *, limit=1000):
        if not source:
            raise ValueError("scoped observation source required")
        return tuple(row["observation"] for row in self._rows(metric, source, limit, True))

    def scoped_observations(self, metric, sources):
        """Scan the one bounded store once for observations from the authorized source set."""
        self.registry.get(metric)
        sources = frozenset(sources)
        if len(sources) > 256:
            raise ValueError("too many observation sources")
        if not sources:
            return ()
        with self._lock:
            rows = self._load(self._path(), time.time())
        return tuple(row["observation"] for row in rows if row["metric"] == metric and row["source"] in sources
                     and isinstance(row.get("observation"), dict))

    def projection_evidence(self, metric, sources, start, end):
        """Read scoped durable evidence and merge any retained rows from before the projection upgrade."""
        self.registry.get(metric)
        sources = frozenset(sources)
        if len(sources) > 256 or not start < end <= start + 30 * 86400 + 1:
            raise ValueError("Invalid environmental evidence window")
        if not sources:
            return ()
        path = self._path()
        now = time.time()
        with self._lock, snapshot_lock(path):
            database = moved_store.in_database("O07")
            days = {} if database else self._days(self._snapshot(path), now)
            unique = {}
            def include(row):
                when = row.get("observed_at_estimate")
                if when is None or not start - 86400 <= when <= end or row["received_at"] <= now - self.retention:
                    return
                unique[(row["receiver"], row["epoch"], row["sequence"])] = row
                if len(unique) > telemetry_projection_pages.READ_LIMIT:
                    raise ValueError("Narrow the device or time window for environmental history")
            if database:
                first = max(int((start - 86400) // 86400), self._first_day(now))
                with moved_store.read() as tx:
                    stored = operations_b.evidence(tx, metric, sources, first, int((end + 86400) // 86400),
                                                   telemetry_projection_pages.READ_LIMIT + 1,
                                                   observed=(start - 86400, end), received_after=now - self.retention)
                for row in stored:
                    include(row)
            for day, series in days.items():
                if int(day) < int((start - 86400) // 86400) or int(day) > int((end + 86400) // 86400):
                    continue
                for source in sources.intersection(series):
                    bucket = series[source]
                    if bucket["metric"] == metric and "projection_copy" in bucket:
                        for row in telemetry_projection_pages.read(path, day, source, bucket["projection_copy"]):
                            include(row)
            for row in self.scoped_observations(metric, sources):
                include(row)
        return tuple(unique.values())

    def monthly(self, months, *, printer=None):
        """Expose only approved, global sample summaries, never source IDs.

        Printer-scoped requests cannot safely attribute mixed hardware sources.
        Missing or inapplicable values stay null; means are sample-weighted,
        not time-weighted. A failed history read does not break usage analytics.
        """
        if not 1 <= len(months) <= 13 or len(set(months)) != len(months):
            raise ValueError("invalid telemetry month selection")
        specs = {spec.key: spec for spec in self.registry.values() if spec.analytics}
        if not specs:
            return {}
        buckets = {key: {month: [] for month in months} for key in specs}
        available = True
        if printer is None:
            try:
                with self._lock:
                    rows = self._load(self._path(), time.time())
                for row in rows:
                    key = row.get("metric")
                    if key not in specs:
                        continue
                    sample = checked_sample(self.registry, key, row["source"], row["value"], row["at"])
                    month = datetime.fromtimestamp(sample.at, tz=timezone.utc).strftime("%Y-%m")
                    if month in buckets[key]:
                        buckets[key][month].append(sample.value)
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                log.warning("operational telemetry history unavailable")
                available = False
                buckets = {key: {month: [] for month in months} for key in specs}
        else:
            available = False
        return {
            key: {"unit": spec.unit, "available": available, "aggregation": "sample_mean",
                  "series": [
                      {"month": month, "value": math.fsum(values) / len(values) if values else None,
                       "minimum": min(values) if values else None,
                       "maximum": max(values) if values else None, "samples": len(values)}
                      for month, values in buckets[key].items()]}
            for key, spec in specs.items()
        }

    def prune(self):
        with self._lock:
            path = self._path()
            if moved_store.in_database("O07"):
                with moved_store.write() as tx:
                    operations_b.lock_history(tx)
                    self._trim(tx, time.time())
                return
            datastore_mode.guard_store("O07", path)
            if not path.exists():
                return
            with snapshot_lock(path):
                now = time.time()
                snapshot = self._snapshot(path)
                pages, tail = telemetry_pages.unpack(snapshot)
                days = self._days(snapshot, now)
                telemetry_projection_pages.check_retirement(path, snapshot.get("observation_days", {}), days)
                for slot in range(telemetry_pages.SLOTS):
                    telemetry_pages.guarded_page(path, slot)
                kept = []
                # Any page can have expired, not only the first: a reading dated later than the clock keeps its page only.
                for slot, skip in pages:
                    for at, row in enumerate(telemetry_pages.read_page(path, (slot, skip)), skip):
                        if self._recent([row], now):
                            kept.append([slot, at])
                            break
                # The rows stay in their pages: all of them in one index could exceed its size limit. A version 1 index
                # is split into free slots. A version 2 tail is shorter than a page, so no page is written for it, and
                # no slot of a dropped page is reused before the new index is on the disk.
                named = telemetry_pages.publish(path, kept, self._recent(tail, now), self.capacity,
                                                cursors=snapshot.get("observation_cursors"), rollups=days)
                # Also collect orphan pages left by an interrupted publication.
                unnamed = set(range(telemetry_pages.SLOTS)).difference(slot for slot, _ in named)
                telemetry_pages.discard(path, unnamed, committed=True)
                telemetry_projection_pages.retire(path, snapshot.get("observation_days", {}), days, committed=True)
