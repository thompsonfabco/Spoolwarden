"""Bounded operations observations owned by the core maintenance cadence."""
from __future__ import annotations

import shutil
import socket
import ssl
import stat
import datetime as dt
import threading
import time
from collections import deque
from urllib.parse import urlsplit

from . import config, datastore_mode, demo, modules, moved_store, operational_state, pairing, safe_fs, telemetry_history, telemetry_pages, telemetry_projection_pages
from .backup.policy import native_db, spoolman_db
from .enterprise.store.repos import forms
from .inventory_identity import authority_id

INTERVAL = 6 * 3600  # One observation per six-hour UTC interval.
WINDOW = 30 * 86400  # Raw device and storage observations expire after thirty days.
_LOCK = threading.RLock()  # Serialize manual activation and scheduled snapshots in the Hub.
_PROBE = threading.Lock()  # A stalled resolver may occupy only one background lookup.
_SETTING = forms.Records("ops.assurance_setting", ("singleton",))  # one row: sampling on or off
_SAMPLES = forms.Records("ops.assurance_sample", ("bucket",), json_columns=("document",))  # one row for each interval


def path():
    return config.paths().state / "operations-assurance.json"


def _guarded_path():
    target = path()
    datastore_mode.guard_store("O27", target)
    return target


def _live():
    return not demo.is_on() and "server" in modules.enabled(config.load())


def _read():
    """The setting and the samples, as the file holds them."""
    if not moved_store.in_database("O27"):
        return operational_state.read(_guarded_path(), {})
    with moved_store.read() as tx:
        setting = _SETTING.get(tx, True)
        rows = _SAMPLES.rows(tx, order=("at",))
    data = {} if setting is None else {"enabled": setting["enabled"]}
    if rows:
        data["samples"] = [row["document"] for row in rows]
    return data


def _write(data):
    """Replace the setting and the samples in one step; the caller holds _LOCK."""
    if not moved_store.in_database("O27"):
        operational_state.write(_guarded_path(), data)
        return
    with moved_store.write() as tx:
        _SETTING.put(tx, {"singleton": True, "enabled": data.get("enabled") is True})
        stored = {row["bucket"] for row in _SAMPLES.rows(tx)}
        for row in data.get("samples", []):
            bucket = int(row["at"] // INTERVAL)
            if bucket in stored:
                stored.remove(bucket)  # a stored sample is not changed
            else:
                _SAMPLES.add(tx, {"bucket": bucket, "at": dt.datetime.fromtimestamp(row["at"], dt.timezone.utc),
                                  "authority": row["authority"], "document": row})
        for bucket in stored:
            _SAMPLES.delete(tx, {"bucket": bucket})


def enabled():
    if not _live() or not (moved_store.in_database("O27") or _guarded_path().exists()):
        return False
    return _read().get("enabled") is True


def activate(on):
    if type(on) is not bool or not _live():
        raise ValueError("Operational tracking unavailable")
    with _LOCK:
        data = _read()
        data["enabled"] = on
        _write(data)


def _size(path):
    meta = safe_fs.lstat(path)
    if meta is None:
        return 0
    if not stat.S_ISREG(meta.st_mode):
        raise ValueError("Storage evidence unavailable")
    return meta.st_size


def storage_snapshot(cfg):
    root = config.paths().state
    index = root / telemetry_history.FILE
    try:
        telemetry = None  # in the database there are no history files to size; PostgreSQL's own size covers it
        if not moved_store.in_database("O07"):
            with telemetry_history.snapshot_lock(index):
                telemetry = (_size(index) + sum(_size(telemetry_pages.guarded_page(index, slot)) for slot in range(telemetry_pages.SLOTS))
                             + sum(_size(p) for p in telemetry_projection_pages.retained_paths(index)))
        used = shutil.disk_usage(root)
        result = {"telemetry_bytes": telemetry, "state_free": used.free, "inventory_bytes": None, "inventory_free": None}
        native = cfg.get("inventory_backend", "spoolman") == "native"
        if native or (cfg.get("inventory_backend", "spoolman") == "spoolman" and modules._not_a_remote_url(cfg.get("spoolman_url") or "")):
            db = native_db() if native else spoolman_db()
            if safe_fs.lstat(db) is not None:
                result["inventory_bytes"] = sum(_size(p) for p in [db, db.with_name(db.name+"-wal"), db.with_name(db.name+"-shm")])
                result["inventory_free"] = shutil.disk_usage(db.parent).free
        return result
    except (OSError, ValueError):
        return {}


def sample():
    with _LOCK:
        if not enabled():
            return
        cfg = config.load()
        now = time.time()
        data = _read()
        rows = [r for r in data.get("samples", []) if now-WINDOW < r["at"] <= now]
        if rows and int(rows[-1]["at"] // INTERVAL) == int(now // INTERVAL):
            return
        devices = []
        for d in pairing.devices()[:128]:
            seen = d.get("last_seen")
            if type(seen) not in (int, float) or not now-WINDOW < seen <= now:
                continue
            devices.append({"id": d["id"], "version": d.get("version"), "last_seen": seen,
                            "age_at_sample_s": int(now-seen)})
        pg = {}
        if datastore_mode.postgres_bound() or "enterprise" in modules.enabled(cfg):
            from .enterprise.store import StoreError
            from .enterprise.store.repos import capacity
            try:
                pg = capacity.snapshot()
            except (OSError, ValueError, StoreError):
                pass
        rows.append({"postgres": pg, "at": now, "authority": authority_id(cfg), "disk": storage_snapshot(cfg), "devices": devices})
        data["samples"] = rows[-(WINDOW // INTERVAL):]
        if _live():
            _write(data)


def forecast(rows, size_key, free_key):
    # Only count consecutive measurement intervals, and restart the run when storage shrinks or evidence is missing.
    rates = deque(maxlen=28)
    duration = 0
    for left, right in zip(rows, rows[1:]):
        lsize, rsize = left["disk"].get(size_key), right["disk"].get(size_key)
        span = right["at"] - left["at"]
        if lsize is None or rsize is None or not 0 < span <= 2*INTERVAL or rsize < lsize:
            rates.clear()
            duration = 0
            continue
        rates.append((rsize-lsize) * 86400 / span)
        duration += span
    free = rows[-1]["disk"].get(free_key) if rows else None
    if len(rates) < 5 or duration < 86400 or not free or min(rates) <= 0:
        return None
    return {"earliest_days": round(free / max(rates), 2), "latest_days": round(free / min(rates), 2),
            "intervals": len(rates)}


def report(devices=False, *, now=None):
    now = time.time() if now is None else now
    if not _live():
        return {"enabled": False, "samples": []}
    data = _read()
    authority = authority_id(config.load())
    rows = [r for r in data.get("samples", []) if now-WINDOW < r["at"] <= now]
    if devices:
        paired = {d["id"] for d in pairing.devices() if type(d.get("last_seen")) in (int, float) and d["last_seen"] > now-WINDOW}
        return {"enabled": data.get("enabled", False), "samples": [{"at": r["at"], "devices": [d for d in r["devices"] if d["id"] in paired]} for r in rows]}
    # Never interpolate across a change of inventory authority, including a change away and back.
    begin = max((i+1 for i, row in enumerate(rows) if row["authority"] != authority), default=0)
    rows = rows[begin:]
    fresh = rows and now-rows[-1]["at"] <= 2*INTERVAL and data.get("enabled")
    return {"enabled": data.get("enabled", False), "samples": [{"at": r["at"], **r["disk"]} for r in rows],
            "inventory_forecast": forecast(rows, "inventory_bytes", "inventory_free") if fresh else None,
            "telemetry_forecast": forecast(rows, "telemetry_bytes", "state_free") if fresh else None}


def probe():
    """Only the actual configured HTTP inventory transport may be probed; no application credentials are sent."""
    cfg = config.load()
    if not _live() or cfg.get("inventory_backend", "spoolman") not in ("native", "spoolman"):
        return "unavailable"
    try:
        url = urlsplit(cfg.get("spoolman_url", ""))
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None or url.password is not None:
            return "unavailable"
        port = url.port or (443 if url.scheme == "https" else 80)
    except ValueError:
        return "unavailable"
    if not _PROBE.acquire(blocking=False):
        return "busy"
    ready = threading.Event()
    result = ["timeout"]
    def run():
        try:
            if not _live():
                result[0] = "unavailable"
                return
            with socket.create_connection((url.hostname, port), timeout=3) as sock:
                if url.scheme == "https":
                    with ssl.create_default_context().wrap_socket(sock, server_hostname=url.hostname):
                        pass
                result[0] = "reachable"
        except ssl.SSLCertVerificationError:
            result[0] = "invalid_tls"
        except ssl.SSLError:
            result[0] = "tls_error"
        except socket.gaierror:
            result[0] = "dns_failed"
        except TimeoutError:
            result[0] = "timeout"
        except OSError:
            result[0] = "unreachable"
        finally:
            _PROBE.release()
            ready.set()
    threading.Thread(target=run, daemon=True, name="inventory-diagnostic").start()
    return result[0] if ready.wait(5) else "timeout"



def enterprise_capacity():
    if not _live() or not (datastore_mode.postgres_bound() or "enterprise" in modules.enabled(config.load())):
        return {"samples": [], "forecast": None}
    now = time.time()
    data = _read()
    rows = [r for r in data.get("samples", []) if now-WINDOW < r["at"] <= now]
    source = (rows[-1].get("postgres") or {}).get("source") if rows else None
    if not source:
        return {"samples": [], "forecast": None}
    start = max((i+1 for i, row in enumerate(rows) if (row.get("postgres") or {}).get("source") != source), default=0)
    points = [{"at": r["at"], "disk": r["postgres"]} for r in rows[start:]]
    bounds = (forecast(points, "pg_bytes", "pg_free") if data.get("enabled") and now-points[-1]["at"] <= 2*INTERVAL
              else None)
    return {"samples": [{"at": r["at"], "pg_bytes": r["disk"]["pg_bytes"], "pg_free": r["disk"]["pg_free"]}
                        for r in points], "forecast": bounds}
