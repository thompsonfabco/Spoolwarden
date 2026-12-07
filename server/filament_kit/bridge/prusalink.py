"""Local PrusaLink provider for explicitly configured Prusa CORE One L printers."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import os
import threading
import time
from uuid import uuid4

import httpx

from .. import demo
from . import registry
from .onboarding import Candidate

MODEL = "Prusa CORE One L"
MODEL_VERSION = "8.1.0"
_LAN = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_STATES = {"PRINTING": "RUNNING", "PAUSED": "PAUSE", "FINISHED": "FINISH",
           "ERROR": "FAILED", "STOPPED": "FAILED", "READY": "IDLE", "IDLE": "IDLE"}
_CONTROLS = {"PRINTING": ("pause", "stop"), "PAUSED": ("resume", "stop")}


def _connection(entry):
    if not isinstance(entry, dict) or set(entry) - {"host", "user", "password"}:
        raise ValueError("invalid PrusaLink printer entry")
    host = entry.get("host")
    try:
        address = ipaddress.IPv4Address(host) if isinstance(host, str) else None
    except ValueError:
        address = None
    if address is None or not any(address in net for net in _LAN):
        raise ValueError("PrusaLink requires a private LAN IPv4 address")
    user, password = entry.get("user", "maker"), entry.get("password")
    if not all(isinstance(value, str) and value for value in (user, password)):
        raise ValueError("PrusaLink needs its configured login")
    return PrusaLink(str(address), user, password)


def configured(_inventory, _cfg):
    entries = os.environ.get("SPOOLWARDEN_PRUSA_PRINTERS")
    if entries is not None:
        rows = json.loads(entries)
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError("expected a list of up to 100 PrusaLink printers")
        return PrusaFleet([_connection(row) for row in rows]) if rows else None
    host = os.environ.get("SPOOLWARDEN_PRUSA_HOST")
    if host:
        return _connection({"host": host, "user": os.environ.get("SPOOLWARDEN_PRUSA_USER", "maker"),
                            "password": os.environ.get("SPOOLWARDEN_PRUSA_PASSWORD")})
    return None


class PrusaFleet:
    def __init__(self, printers):
        self.by_host = {printer.host: printer for printer in printers}
        if len(self.by_host) != len(printers):
            raise ValueError("duplicate PrusaLink printer address")

    def start(self):
        pass

    def sync(self):
        for printer in self.by_host.values():
            printer.sync()

    stop = sync

    def _candidates(self):
        printers = list(self.by_host.values())
        with ThreadPoolExecutor(max_workers=min(8, len(printers))) as pool:
            found = pool.map(lambda printer: printer.discover(), printers)
            matches = {}
            for printer, rows in zip(printers, found):
                for row in rows:
                    matches.setdefault(row.id, []).append((row, printer))
        return matches

    def discover(self):
        return [matches[0][0] for matches in self._candidates().values() if len(matches) == 1]

    def onboard(self, candidate):
        matches = self._candidates().get(candidate, [])
        if len(matches) != 1:
            raise ValueError("PrusaLink identity missing or ambiguous")
        return matches[0][1].onboard(candidate)

    def _printer(self, pid):
        record = registry.load().get(pid)
        if record and record.family == "prusa":
            return self.by_host.get(record.host)

    def state(self, pid):
        printer = self._printer(pid)
        return printer.state(pid) if printer else "not_configured"

    def wait_settled(self, pid, timeout):
        return self.state(pid)

    def status(self, pid):
        printer = self._printer(pid)
        return printer.status(pid) if printer else None

    summary = status

    def controls(self, pid):
        printer = self._printer(pid)
        return printer.controls(pid) if printer else ()

    def command(self, pid, action):
        printer = self._printer(pid)
        return printer.command(pid, action) if printer else {"ok": False}


class PrusaLink:
    def __init__(self, host, user, password, *, transport=None):
        self.host = host
        self._auth = httpx.DigestAuth(user, password)
        self._transport = transport
        self._session = None  # Current observed endpoint identity interval.
        self._lock = threading.Lock()
        self._cached = None

    def start(self):
        pass  # requests are made on demand

    def stop(self):
        self.sync()

    def sync(self):
        with self._lock:
            self._cached = None

    def _request(self, method, path):
        if demo.is_on():
            raise ValueError("PrusaLink is unavailable in demo mode")
        with httpx.Client(auth=self._auth, trust_env=False, follow_redirects=False, timeout=3,
                          transport=self._transport) as client:
            with client.stream(method, "http://" + self.host + path) as response:
                response.raise_for_status()
                if method != "GET":
                    return response.status_code == 204
                raw = bytearray()
                for chunk in response.iter_bytes(8192):
                    raw.extend(chunk)
                    if len(raw) > 65536:
                        raise ValueError("invalid PrusaLink reply")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("invalid PrusaLink reply")
                return data

    def _identity(self):
        if self._request("GET", "/api/version").get("printer") != MODEL_VERSION:
            raise ValueError("printer is not a CORE One L")
        serial = self._request("GET", "/api/v1/info").get("serial")
        if not isinstance(serial, str) or not registry.SERIAL.fullmatch(serial):
            raise ValueError("invalid PrusaLink printer identity")
        return serial

    def discover(self):
        with self._lock:
            try:
                return [Candidate(self._identity(), MODEL, MODEL)]
            except (httpx.HTTPError, ValueError):
                return []

    def onboard(self, candidate):
        with self._lock:
            if self._identity() != candidate:
                raise ValueError("PrusaLink identity changed")
            return registry.Printer(serial=candidate, name=MODEL, model=MODEL, host=self.host,
                                    port=80, family="prusa", configured=True)

    def _snapshot(self, pid, *, fresh=False):
        if demo.is_on():
            return "not_configured", {}, {}
        if not fresh and self._cached:
            serial, expiry, result, _observed_at = self._cached
            if serial == pid and time.monotonic() < expiry:
                return result
        try:
            if self._identity() != pid:
                result = ("not_configured", {}, {})
            else:
                data = self._request("GET", "/api/v1/status")
                printer, job = data.get("printer"), data.get("job", {})
                if not isinstance(printer, dict) or not isinstance(printer.get("state"), str) or not isinstance(job, dict):
                    raise ValueError("invalid PrusaLink status")
                result = ("connected", printer, job)
        except httpx.HTTPStatusError as exc:
            result = ("unauthorized" if exc.response.status_code in (401, 403) else "offline", {}, {})
        except (ValueError, httpx.HTTPError):
            result = ("offline", {}, {})
        if result[0] != "connected":
            self._session = None
        elif not self._cached or self._cached[0] != pid or self._session is None:
            self._session = uuid4().hex
        self._cached = (pid, time.monotonic() + 2, result, time.time())
        return result

    def state(self, pid):
        with self._lock:
            return self._snapshot(pid)[0]

    def status(self, pid):
        with self._lock:
            state, printer, job = self._snapshot(pid)
            observed_at = self._cached[3] if state == "connected" else None
            session = self._session
        if state != "connected":
            return None
        remaining = job.get("time_remaining")
        def temperature(name):
            return {"current": printer.get("temp_" + name), "target": printer.get("target_" + name)}
        return {"updated": observed_at, "session": session, "gcode_state": _STATES.get(printer["state"], "UNKNOWN"), "percent": job.get("progress"),
                "remaining_min": (remaining + 59) // 60 if type(remaining) is int and remaining >= 0 else None,
                "temps": {"bed": temperature("bed"), "nozzle": [temperature("nozzle")]}}

    summary = status

    def wait_settled(self, pid, timeout):
        return self.state(pid)

    def controls(self, pid):
        with self._lock:
            _, printer, job = self._snapshot(pid)
            return _CONTROLS.get(printer.get("state"), ()) if type(job.get("id")) is int and job["id"] >= 0 else ()

    def command(self, pid, action):
        from ..plugins.print_management import control_gate

        with control_gate.acquire_printer(pid, action):
            with self._lock:
                _, printer, job = self._snapshot(pid, fresh=True)
                job_id = job.get("id")
                if type(job_id) is not int or job_id < 0 or action not in _CONTROLS.get(printer.get("state"), ()):
                    return {"ok": False}
                path = f"/api/v1/job/{job_id}"
                try:
                    ok = self._request("DELETE", path) if action == "stop" else self._request("PUT", path + "/" + action)
                    return {"ok": ok}
                except (ValueError, httpx.HTTPError):
                    return {"ok": False}
                finally:
                    self._cached = None
