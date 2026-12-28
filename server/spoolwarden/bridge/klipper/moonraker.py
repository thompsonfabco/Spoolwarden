"""Moonraker client: the HTTP API calls the Klipper bridge makes, and a websocket subscriber for live status.

`Moonraker(host, port=7125, api_key="", timeout=5.0)`: one printer's Moonraker. Every method raises `Offline`
(connection refused, timeout, DNS), `Unauthorized` (401/403: Moonraker wants an API key) or `MoonrakerError` (any
other error answer); `gcode` raises `GcodeError` with Klipper's own message when Klipper refuses a script. The API key
goes in the `X-Api-Key` header and is never logged. Redirects are never followed, on HTTP or the websocket, to the same
host or another: real Moonraker doesn't send them, and the key must not go wherever one points.

`Subscriber(client, objects, on_status, on_event, backoff=(2, 60))`: a thread that keeps one websocket open to
`/websocket`, subscribes to `objects` (`printer.objects.subscribe`), calls `on_status(status)` with the full snapshot
after each (re)subscribe and with each `notify_status_update` delta, and `on_event(name, params)` for
`notify_klippy_ready|shutdown|disconnected`, `notify_active_spool_set` and `notify_spoolman_status_changed`. It
re-subscribes after
`notify_klippy_ready` (Klipper restarted: subscriptions are gone) and reconnects with doubling backoff. Callbacks
run on the subscriber's thread and must not block for long.
"""
from __future__ import annotations

import copy
import http.client
import itertools
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Callable

from ... import demo

log = logging.getLogger(__name__)
ACTIONS = ("pause", "resume", "cancel")
EVENTS = ("notify_klippy_ready", "notify_klippy_shutdown", "notify_klippy_disconnected", "notify_active_spool_set",
          "notify_spoolman_status_changed")
MAX_BODY = 8_000_000


class MoonrakerError(Exception):
    pass


class Offline(MoonrakerError):
    pass


class Unauthorized(MoonrakerError):
    pass


class GcodeError(MoonrakerError):
    pass


class NotFound(MoonrakerError):
    pass


def _host_part(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None     # the 3xx then reaches the caller as an HTTPError


_OPENER = urllib.request.build_opener(_NoRedirect)


class Moonraker:
    def __init__(self, host: str, port: int = 7125, api_key: str = "", timeout: float = 5.0):
        self.host, self.port, self.timeout = host, int(port), timeout
        self._key = api_key or ""
        self.base = f"http://{_host_part(host)}:{self.port}"

    def __repr__(self) -> str:   # never shows the key
        return f"Moonraker({self.host}:{self.port})"

    def _headers(self) -> dict:
        h = {"Accept": "application/json", "User-Agent": "spoolwarden"}
        if self._key:
            h["X-Api-Key"] = self._key
        return h

    def production_transport(self):
        """Reuse the enrolled identity with one direct, nonredirecting opener for every production request."""
        transport = getattr(self, "_production_link", None)
        if transport is None:
            transport = copy.copy(self)
            transport._direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
            self._production_link = transport
        return transport

    def open_enrolled(self, req):
        return getattr(self, "_direct_opener", _OPENER).open(req, timeout=self.timeout)

    def _call(self, method: str, path: str, *, query: dict | None = None, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        raw = self._send(method, path, query=query, data=data,
                         content_type="application/json" if data is not None else None)
        try:
            return json.loads(raw)["result"]
        except (ValueError, KeyError, TypeError) as e:
            log.debug("moonraker %s:%s %s %s -> invalid JSON (%s)",
                      self.host, self.port, method, path, type(e).__name__)
            raise MoonrakerError(f"{method} {path}: not a Moonraker answer ({type(e).__name__})") from None

    def _send(self, method: str, path: str, *, query: dict | None = None, data: bytes | None = None,
              content_type: str | None = None) -> bytes:
        """One request; the answer's bytes (`_call` reads them as JSON, a file download keeps them as they are)."""
        demo.stop()                  # no call to a printer in the demo
        url = self.base + path + (("?" + urllib.parse.urlencode(query, safe=",")) if query else "")
        headers = self._headers()
        if content_type is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        log.debug("moonraker %s:%s %s %s", self.host, self.port, method, path)
        try:
            with self.open_enrolled(req) as r:
                raw = r.read(MAX_BODY + 1)
                log.debug("moonraker %s:%s %s %s -> HTTP %s (%d bytes)",
                          self.host, self.port, method, path, getattr(r, "status", 200), len(raw))
        except urllib.error.HTTPError as e:
            log.debug("moonraker %s:%s %s %s -> HTTP %s", self.host, self.port, method, path, e.code)
            if 300 <= e.code < 400:     # Location is left out: it is the far side's text
                raise MoonrakerError(f"Moonraker at {self.host}:{self.port} answered with a redirect ({e.code}), which "
                                     "the kit does not follow: give the printer's direct address") from None
            msg, is_moonraker = _parse_error(e)
            if e.code in (401, 403) and is_moonraker:
                raise Unauthorized(f"Moonraker at {self.host} wants an API key ({e.code})") from None
            if e.code == 404:
                raise NotFound(msg) from None
            if path == "/printer/gcode/script" and e.code == 400:
                raise GcodeError(msg) from None
            raise MoonrakerError(f"{method} {path}: {e.code} {msg}") from None
        except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as e:     # the last: a reply cut off
            log.debug("moonraker %s:%s %s %s offline (%s)", self.host, self.port, method, path, type(e).__name__)
            raise Offline(f"Moonraker at {self.host}:{self.port} is not answering ({_reason(e)})") from None
        if len(raw) > MAX_BODY:
            log.debug("moonraker %s:%s %s %s -> answer larger than %d bytes",
                      self.host, self.port, method, path, MAX_BODY)
            raise MoonrakerError(f"{method} {path}: answer larger than {MAX_BODY} bytes")
        return raw

    # --- reads ---------------------------------------------------------------------------------------------------
    def info(self) -> dict:
        return self._call("GET", "/printer/info")

    def server_info(self) -> dict:
        return self._call("GET", "/server/info")

    def objects(self) -> list[str]:
        return list(self._call("GET", "/printer/objects/list").get("objects") or [])

    def query(self, objs: dict[str, list[str] | None]) -> dict:
        return dict(self._call("POST", "/printer/objects/query", body={"objects": objs}).get("status") or {})

    def history_last(self) -> dict | None:
        jobs = self._call("GET", "/server/history/list", query={"limit": 1, "order": "desc"}).get("jobs") or []
        return jobs[0] if jobs else None

    def history_since(self, since: float, limit: int = 100) -> list[dict]:
        """The jobs that started at `since` (unix seconds) or later, oldest first, at most `limit`."""
        query = {"since": since, "limit": limit, "order": "asc"}
        return list(self._call("GET", "/server/history/list", query=query).get("jobs") or [])

    def spool_id(self) -> int | None:
        v = self._call("GET", "/server/spoolman/spool_id").get("spool_id")
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    def spoolman_status(self) -> dict:
        return self._call("GET", "/server/spoolman/status")

    def server_config(self) -> dict:
        return dict(self._call("GET", "/server/config").get("config") or {})

    def db_namespaces(self) -> list[str]:
        return list(self._call("GET", "/server/database/list").get("namespaces") or [])

    def db_get(self, ns: str) -> dict | None:
        try:
            v = self._call("GET", "/server/database/item", query={"namespace": ns}).get("value")
        except NotFound:
            return None
        return v if isinstance(v, dict) else None

    def webcams(self) -> list[dict]:
        return list(self._call("GET", "/server/webcams/list").get("webcams") or [])

    # --- writes --------------------------------------------------------------------------------------------------
    def gcode(self, script: str) -> None:
        self._call("POST", "/printer/gcode/script", body={"script": script})

    def print_action(self, action: str) -> None:
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
        self._call("POST", f"/printer/print/{action}")

    def db_post(self, ns: str, key: str, value) -> None:
        self._call("POST", "/server/database/item", body={"namespace": ns, "key": key, "value": value})

    def db_delete(self, ns: str, key: str) -> None:
        try:
            self._call("DELETE", "/server/database/item", query={"namespace": ns, "key": key})
        except NotFound:
            pass        # already gone

    def read_config_file(self, name: str) -> str:
        """A file of Moonraker's `config` root as text (Moonraker's file API)."""
        raw = self._send("GET", "/server/files/config/" + urllib.parse.quote(name))
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise MoonrakerError(f"{name}: not text") from None

    def write_config_file(self, name: str, text: str) -> None:
        """Replace a file of Moonraker's `config` root (an upload); the caller reads it back to check it."""
        boundary, crlf = "spoolwarden" + uuid.uuid4().hex, bytes((13, 10))
        lines = [b"--" + boundary.encode()]
        for key, value in (("root", "config"), ("path", "")):
            lines += [f'Content-Disposition: form-data; name="{key}"'.encode(), b"", value.encode(), b"--" + boundary.encode()]
        lines += [f'Content-Disposition: form-data; name="file"; filename="{name}"'.encode(),
                  b"Content-Type: application/octet-stream", b"", text.encode("utf-8"), b"--" + boundary.encode() + b"--", b""]
        self._send("POST", "/server/files/upload", data=crlf.join(lines),
                   content_type=f"multipart/form-data; boundary={boundary}")

    def restart_klipper(self) -> None:
        self._call("POST", "/printer/restart")

    def restart_server(self) -> None:
        """This Moonraker itself: a service name would reach the first instance on a computer with several."""
        self._call("POST", "/server/restart")

    # --- websocket -----------------------------------------------------------------------------------------------
    def ws_url(self) -> str:
        return f"ws://{_host_part(self.host)}:{self.port}/websocket"


def _parse_error(e: urllib.error.HTTPError) -> tuple[str, bool]:
    """Return (message, is_moonraker_json) from an HTTP error body."""
    try:
        body = json.loads(e.read(65536))
    except Exception:  # noqa: BLE001 - not JSON
        return str(e.reason), False
    if not isinstance(body, dict) or not isinstance(body.get("error"), dict):
        return str(e.reason), False
    msg = body["error"].get("message")
    return (msg if isinstance(msg, str) and msg else str(e.reason)), True


def _reason(e: Exception) -> str:
    r = getattr(e, "reason", None)
    return str(r or e or type(e).__name__)


class Subscriber:
    def __init__(self, client: Moonraker, objects: dict, on_status: Callable[[dict], None],
                 on_event: Callable[[str, list], None], backoff: tuple[float, float] = (2.0, 60.0),
                 on_connect: Callable[[], None] | None = None):
        self.client, self.objects = client, dict(objects)
        self.on_status, self.on_event, self.on_connect = on_status, on_event, on_connect
        self.backoff = backoff
        self.connected = False
        self.down_since = time.monotonic()     # when `connected` last went False (or the subscriber started)
        self.drops = 0                         # times `connected` went False: a reconnect can undo it between two looks
        self._stop = threading.Event()
        self._ws = None
        self._thread: threading.Thread | None = None
        self._ids = itertools.count(1)
        self._later: set[int] = set()          # subscribes from set_objects whose snapshot is still to come

    def start(self) -> "Subscriber":
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"moonraker-{self.client.host}")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(5)
        self.connected = False

    def set_objects(self, objects: dict) -> None:
        """Subscribe to another object set (takes effect now if connected, else on the next connect)."""
        self.objects = dict(objects)
        ws = self._ws
        if ws is not None:
            try:
                self._subscribe(ws, later=True)
            except Exception:  # noqa: BLE001 - the reader loop notices a dead socket
                pass

    def _subscribe(self, ws, later: bool = False) -> int:
        rid = next(self._ids)
        if later:
            self._later.add(rid)
        log.debug("moonraker %s: ws subscribe id=%d later=%s objects=%d",
                  self.client.host, rid, later, len(self.objects))
        ws.send(json.dumps({"jsonrpc": "2.0", "method": "printer.objects.subscribe",
                            "params": {"objects": self.objects}, "id": rid}))
        return rid

    def _run(self) -> None:
        from websockets.sync.client import connect
        delay = self.backoff[0]
        while not self._stop.is_set():
            try:
                demo.stop()          # no socket to a printer in the demo
                headers = {"X-Api-Key": self.client._key} if self.client._key else None
                # Our own socket because websockets then refuses every redirect; left to itself it follows them,
                # and on another host it would strip only its own credential headers, not X-Api-Key.
                log.debug("moonraker %s: ws connecting to %s", self.client.host, self.client.ws_url())
                sock = socket.create_connection((self.client.host.strip("[]"), self.client.port),
                                                timeout=self.client.timeout)
                sock.settimeout(None)
                with connect(self.client.ws_url(), sock=sock, additional_headers=headers,
                             open_timeout=self.client.timeout, close_timeout=1, max_size=MAX_BODY) as ws:
                    self._ws = ws
                    if self._stop.is_set():
                        break
                    sub_id = self._subscribe(ws)
                    for raw in ws:
                        if self._stop.is_set():
                            break
                        msg = json.loads(raw)
                        if msg.get("id") in self._later:     # its snapshot is news, but no new connect
                            self._later.discard(msg["id"])
                            if isinstance(msg.get("result"), dict):
                                self.on_status(dict(msg["result"].get("status") or {}))
                            continue
                        if msg.get("id") == sub_id and (msg.get("error") or {}).get("code") == 503:
                            # Klipper's host is away, and the event saying so may have gone before this socket came up.
                            # Only for this subscribe: set-up answers the event with set_objects, so that one must not.
                            log.debug("moonraker %s: ws subscribe id=%d -> 503 (klippy disconnected)",
                                      self.client.host, sub_id)
                            self.on_event("notify_klippy_disconnected", [])
                            continue
                        if msg.get("id") == sub_id and isinstance(msg.get("result"), dict):
                            delay = self.backoff[0]
                            self.on_status(dict(msg["result"].get("status") or {}))
                            self.connected = True          # after the snapshot is applied
                            log.debug("moonraker %s: ws connected and subscribed (id=%d)", self.client.host, sub_id)
                            if self.on_connect is not None:
                                try:
                                    self.on_connect()
                                except Exception:  # noqa: BLE001 - a callback bug must not drop the socket
                                    log.exception("moonraker %s: on_connect failed", self.client.host)
                            continue
                        method = msg.get("method")
                        params = msg.get("params") or []
                        if method == "notify_status_update" and params and isinstance(params[0], dict):
                            self.on_status(params[0])
                        elif method in EVENTS:
                            self.on_event(method, params)
                            if method == "notify_klippy_ready":
                                log.debug("moonraker %s: notify_klippy_ready; re-subscribing", self.client.host)
                                sub_id = self._subscribe(ws)
            except Exception as e:  # noqa: BLE001 - any failure: reconnect after a pause
                if not self._stop.is_set():
                    log.info("moonraker %s: websocket %s; retry in %.0f s", self.client.host,
                             type(e).__name__, delay)
                    log.debug("moonraker %s: ws error detail: %s", self.client.host, e)
            finally:
                self._ws = None
                self._later.clear()
                if self.connected:
                    self.down_since = time.monotonic()
                    self.drops += 1
                    log.debug("moonraker %s: ws disconnected (drops=%d)", self.client.host, self.drops)
                self.connected = False
            if self._stop.wait(delay):
                break
            delay = min(delay * 2, self.backoff[1])

