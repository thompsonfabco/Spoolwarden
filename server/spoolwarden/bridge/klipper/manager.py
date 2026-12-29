"""KlipperFamily: every configured Klipper printer's Moonraker connection, its live state and status (spec §4.2, §8).

One `_Conn` per printer in the registry (`family="klipper"`, configured). Its worker thread sets the printer up
(`/printer/info`, object list, database namespaces → `detect`, the active spool, webcams) and then keeps a websocket
`Subscriber` on the common objects plus the filament system's own; Klipper restarting (`notify_klippy_*`) or the
printer going away sends it back to set-up with doubling backoff. Status is kept merged in memory, so a printer that
drops keeps showing its last values (`updated` says when).

States: `connected`, `unknown_model` (connected, no model entry matched: the generic one is in use), `offline`,
`klippy_not_ready` (Klipper's message is `status.notes[0]`), `unauthorized` (Moonraker wants an API key),
`connecting` (first set-up not done yet), `not_configured` (not in the registry).

`status(pid)` has the Bambu `status.summarize` keys; the units/slots come from the filament-system adapter, and a slot
shows the Spoolman spool whose id the printer shows (spool list cached 30 s). Listeners (`add_listener(fn)`) are called
as `fn(pid, event, data)` with event `status` (a delta arrived), `spool` (a slot's spool may have changed) or `klippy`.
Loads, unloads, follow mode and the usage log are in `loads.py` and `usage.py` (KlipperFamily mixes them in).
"""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider

import logging
import math
import threading
import time
from uuid import uuid4
import urllib.parse
from pathlib import Path

from ... import config, datastore_mode, demo, elapsed, hostaddr, moonraker_takeover, moved_store, reused_usage
from ...inventory_backends import NATIVE_URL
from ...inventory_client import InventoryClient
from .. import registry
from ..connection import PrinterOffline, UnknownPrinter
from . import adapters, detect, discovery, lanes
from . import manual as kmanual
from . import usage as kusage
from . import hardware as kh
from .adapters.base import SENSORS, UnitState, sensor_values
from .loads import LoadsMixin
from .moonraker import Moonraker, MoonrakerError, Offline, Subscriber, Unauthorized

log = logging.getLogger(__name__)
COMMON = ("print_stats", "toolhead", "virtual_sdcard", "heater_bed", "webhooks", "display_status")
GCODE_STATE = {"printing": "RUNNING", "paused": "PAUSE", "complete": "FINISH", "cancelled": "FAILED",
               "error": "FAILED", "standby": "IDLE"}
SPOOL_CACHE = 30.0
MJPEG = ("mjpegstreamer", "uv4l-mjpeg")     # Moonraker webcam `service` values whose stream_url is an MJPEG stream
STATUS_TEXT = 200       # longest status text taken from the far side
SPOOL_RETRY = 5.0           # after a failed read, Spoolman is not asked again for this long (its timeout is 15 s)
OFFLINE_AFTER = 10.0    # seconds a websocket may be down before the printer reads as offline
SYNC_EVERY = 15.0       # seconds between registry re-reads (the CLI edits it in another process)
HISTORY_WAIT = 10.0     # seconds to wait for Moonraker to close a finished job's history entry
SCAN_GAP = 30.0         # seconds from the end of one scan to the start of the next
ONLINE = ("connected", "unknown_model")
SYSTEM_WORDS = {"single": "a single-extruder printer", "tool-macros": "a toolchanger", "afc": "an AFC printer",
                "happy-hare": "a Happy Hare printer", "lane-data": "a printer with lane_data"}


def clean_text(text: str) -> str:
    """The far side's text as shown in the printer's state: one line, no markup or control characters, bounded."""
    t = " ".join("".join(" " if ch in "<>" or not ch.isprintable() else ch for ch in str(text)).split())
    return t if len(t) <= STATUS_TEXT else t[:STATUS_TEXT - 1] + "…"


def generic_note(system_key: str) -> str:
    """The status note for a printer no model entry matched: generic is `verified`, so only this says so."""
    return (f"No model entry matched this printer, so the kit uses its generic rules for "
            f"{SYSTEM_WORDS.get(system_key, f'a {system_key} printer')}. It works; the Klipper guide says how to add an "
            f"entry.")


def printer_dir(pid: str) -> Path:
    return config.paths().state / "printers" / pid


def _detected_path(pid: str) -> Path:
    path = printer_dir(pid) / "detected.xml"      # in the database only the folder's name is used
    if not moved_store.in_database("M26"):
        datastore_mode.guard_store("M26", path)
    return path


class _Conn:
    def __init__(self, fam: "KlipperFamily", p: registry.Printer):
        self.fam, self.p = fam, p
        self.client = fam.mr_factory(p.host, p.port, api_key=p.api_key)
        self.target = (p.host, p.port, p.api_key)
        self.lane_mode = p.lane_data             # the publishing setting last acted on (a change is applied by sync)
        self.state, self.message = "connecting", ""
        self.status: dict = {}
        self.spool_id: int | None = None
        self.spool_changes = 0                 # counts spool_id updates, so set-up can tell its own read went stale
        self.lane_db: dict | None = None
        self.objects: list[str] = []
        self.detected: detect.Detected | None = None
        self.webcams: list[dict] = []
        self.spoolman_warning: str | None = None
        self.warning_from: tuple = (None, None)    # (Moonraker's config, the Hub's address) the warning is worked out from
        self.spoolman_connected: bool | None = None    # Moonraker's own word; kept current by its notification
        self.nozzle: float | None = None         # [extruder] nozzle_diameter from Klipper's config
        self.lane_last: dict = {}                # lane_data values the kit last wrote (only changes are sent)
        self.job_state: str | None = None        # print_stats.state as last seen (job-end detection)
        self.updated: float | None = None
        self.heard_at: float | None = None     # `updated` on the clock that no setting moves; ages are taken from it
        self.pm_session = uuid4().hex  # Opaque source identity across status updates in a subscription.
        self.pm_epoch: int | None = None  # Current subscription generation for auxiliary observations.
        self.pm_fields: dict[str, set[str]] = {}  # Fields actually reported within that generation.
        self.job_sample: tuple[int, float] | None = None  # Websocket drop count and time of last explicit state.
        self.job_mark: float | None = None  # That state's time on the clock that no setting moves.
        self.sub: Subscriber | None = None
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self._again = threading.Event()        # set up again (Klipper restarted, a key was added ...)
        self.ask = threading.Event()           # read the job state again: the collector cannot place the last one
        self.ready = threading.Event()         # the first set-up attempt finished (any outcome)
        self._subscribed_before = False        # the subscriber's own thread only
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"klipper-{p.serial}")

    # --- the worker ----------------------------------------------------------------------------------------------
    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._again.set()
        if self.sub is not None:
            self.sub.stop()
        self.thread.join(5)

    def _set(self, state: str, message: str = "") -> None:
        message = clean_text(message)
        with self.lock:
            changed = (state, message) != (self.state, self.message)
            self.state, self.message = state, message
            if state not in ONLINE:
                self.job_sample = None
                self.pm_epoch = None
                self.pm_fields.clear()
        if changed:
            self.fam._emit(self.p.serial, "klippy", {"state": state})

    def _setup(self) -> bool:
        """One set-up attempt; True when the subscription runs."""
        c = self.client
        info = c.info()
        if info.get("state") != "ready":
            self._set("klippy_not_ready", str(info.get("state_message") or info.get("state") or "Klipper is not ready"))
            return False
        hw = self.fam.hw()
        objs = c.objects()
        namespaces = c.db_namespaces()
        if lanes.NAMESPACE in namespaces and lanes.kit_written(c.db_get(lanes.NAMESPACE)):
            namespaces = [n for n in namespaces if n != lanes.NAMESPACE]   # the kit's own publishing
        d = detect.detect(objs, namespaces, str(info.get("hostname") or ""), hw)
        try:
            detect.save(d, _detected_path(self.p.serial))
        except OSError as e:
            log.warning("klipper %s: cannot save detected.xml: %s", self.p.serial, e)
        try:
            cams = c.webcams()
        except MoonrakerError:
            cams = self.webcams   # a failed read is no change: the last list stays, and an open camera view with it
        changes = self.spool_changes
        spool = c.spool_id() if "spoolman" in (c.server_info().get("components") or []) else None
        model, system = hw.model(d.model_key), hw.systems.get(d.system_key)
        adapter = adapters.get(system.adapter) if system else adapters.get("single")
        lane_db = c.db_get("lane_data") if system and system.adapter == "lanedata" else None
        try:
            basis = (c.server_config(), self.fam.reporting_url())
        except MoonrakerError:
            basis = (None, None)
        warn = kusage.spoolman_warning(*basis, self.p.host)
        connected = kusage.spoolman_connected(c, self.spoolman_connected)
        try:
            ext = ((c.query({"configfile": ["settings"]}).get("configfile") or {}).get("settings") or {}).get("extruder")
            nozzle = float((ext or {}).get("nozzle_diameter")) if (ext or {}).get("nozzle_diameter") else None
        except (MoonrakerError, TypeError, ValueError):
            nozzle = None
        wanted = {o: None for o in COMMON if o in objs}
        wanted.update({o: None for o in objs if o.startswith("extruder") or o.startswith("temperature_sensor")})
        wanted.update({o: None for o in objs if o.startswith(SENSORS)})     # a pause with no filament: print.runout
        wanted.update({o: None for o in adapter.objects(model, system) if o in objs or o.startswith("gcode_macro")})
        wanted.update(adapter.objects_from(objs))
        with self.lock:
            spool = self.spool_id if changes != self.spool_changes else spool   # a tap since that read wins
            self.objects, self.detected, self.webcams, self.spool_id, self.lane_db = objs, d, cams, spool, lane_db
            for gone in [o for o in self.status if o.startswith(("gcode_macro ", *SENSORS)) and o not in objs]:
                del self.status[gone]     # a macro (a pack rolled back) or a sensor this Klipper no longer has
            self.spoolman_warning, self.spoolman_connected, self.warning_from = warn, connected, basis
            self.nozzle = nozzle
        # set before the websocket starts: a Klipper event arriving on it afterwards must win over this
        self._set("connected" if d.model_key != "generic" else "unknown_model")
        if self.sub is None:
            self.sub = Subscriber(c, wanted, self._on_status, self._on_event, backoff=self.fam.backoff,
                                  on_connect=self._on_subscribed).start()
            if self._stop.is_set():         # stop() ran while this set-up did and found no subscriber to stop
                self.sub.stop()
        else:
            self.sub.set_objects(wanted)
        # wait briefly for the first snapshot so callers see filled-in status
        end = time.monotonic() + max(self.client.timeout, 2.0)
        while time.monotonic() < end and not self.sub.connected and not self._stop.is_set():
            time.sleep(0.02)
        # The first snapshot's follow check can run before the subscriber marks itself connected (it does so after the
        # snapshot is applied) or before self.sub is assigned: it then did nothing, and nothing would ask again until the
        # printer's next change. The reconcile at connect (a tap while the kit was down) must not wait for that.
        self.fam._follow_q.put(self.p.serial)
        return True

    def _run(self) -> None:
        delay = self.fam.backoff[0]
        while not self._stop.is_set():
            self._again.clear()
            ok = False
            try:
                ok = self._setup()
            except datastore_mode.DatastoreRefused as exc:
                # A late status delta from an earlier subscription cannot undo a refused setup.
                with self.lock:
                    self.detected = None
                self._set("offline", f"{exc.reason}: {exc.action}")
            except Unauthorized:
                self._set("unauthorized", "Moonraker wants an API key: add it with `spoolwarden klipper api-key`")
            except Offline as e:
                self._set("offline", str(e))
            except MoonrakerError as e:
                self._set("offline", str(e))
            except Exception:  # noqa: BLE001 - never let one printer's oddity kill its worker
                log.exception("klipper %s: set-up failed", self.p.serial)
                self._set("offline", "set-up failed (see the server log)")
            self.ready.set()
            if ok:
                delay = self.fam.backoff[0]
                from ... import work_admission
                handled = 0
                refused = None
                while not self._again.wait(2) and not self._stop.is_set():
                    if self.ask.is_set():
                        self.ask.clear()
                        self._read_job_state()
                    try:
                        requested = work_admission.request_time()
                    except datastore_mode.DatastoreRefused as exc:
                        if refused != exc.reason:
                            log.warning("klipper %s: maintenance polling paused: %s %s",
                                        self.p.serial, exc.reason, exc.action)
                            refused = exc.reason
                        continue
                    if refused is not None:
                        log.warning("klipper %s: maintenance polling resumed", self.p.serial)
                        refused = None
                    if requested > handled:
                        handled = requested
                        try:
                            report = self.client.query({"print_stats": ["state"]})
                            work_admission.observe(self.p.serial, "klipper", (report.get("print_stats") or {}).get("state"))
                        except (MoonrakerError, OSError, ValueError):
                            work_admission.observe(self.p.serial, "klipper", None)
                continue
            self._again.wait(delay)
            delay = min(delay * 2, self.fam.backoff[1])

    def _read_job_state(self) -> None:
        """Klipper sends print_stats.state only when it changes: read it over HTTP and take it as a report of this
        subscription, unless the subscription changed during the read."""
        with self.lock:
            drops = self.sub.drops if self.sub is not None else None
        try:
            report = self.client.query({"print_stats": ["state"]})
        except (MoonrakerError, OSError, ValueError):
            return
        state = (report.get("print_stats") or {}).get("state") if isinstance(report, dict) else None
        with self.lock:
            same = self.sub is not None and self.sub.connected and self.sub.drops == drops
        if same and isinstance(state, str):
            self._on_status({"print_stats": {"state": state}})

    def effective_state(self) -> str:
        """The state, with a websocket that has been down for `offline_after` seconds counting as offline (the
        subscriber keeps reconnecting by itself; a powered-off printer must not keep showing its last job)."""
        with self.lock:
            state = self.state
        sub = self.sub
        if state in ONLINE and sub is not None and not sub.connected and \
                time.monotonic() - sub.down_since > self.fam.offline_after:
            return "offline"
        return state

    # --- subscriber callbacks ------------------------------------------------------------------------------------
    def _on_subscribed(self) -> None:
        """A reconnect may mean Moonraker restarted with new settings, which only set-up reads: the worker does it
        again. Not on the first connect, which set-up itself has just started."""
        if self._subscribed_before:
            self._again.set()
        self._subscribed_before = True
        self._on_connect()

    def _on_connect(self) -> None:
        """Every (re)subscribe: what may have changed while the socket was down, read again over HTTP."""
        connected = kusage.spoolman_connected(self.client, self.spoolman_connected)
        with self.lock:
            self.spoolman_connected = connected
        try:
            spool = self.client.spool_id()
        except MoonrakerError:
            return
        with self.lock:
            changed, self.spool_id = spool != self.spool_id, spool
            self.spool_changes += 1
        if changed:
            self.fam._emit(self.p.serial, "spool", {"spool_id": spool})

    def _on_status(self, delta: dict) -> None:
        reported = delta.get("print_stats")
        if isinstance(reported, dict) and "state" in reported:
            from ... import work_admission
            work_admission.observe(self.p.serial, "klipper", reported["state"])
        ended = False
        klippy = (delta.get("webhooks") or {}) if isinstance(delta.get("webhooks"), dict) else {}
        with self.lock:
            epoch = self.sub.drops if self.sub is not None else 0
            if epoch != self.pm_epoch:
                self.pm_fields.clear()
                self.pm_session = uuid4().hex
                self.pm_epoch = epoch
            if (isinstance(reported, dict) and reported.get("state") == "printing" and
                    self.job_state not in ("printing", "paused")):
                self.pm_fields.get("virtual_sdcard", set()).discard("progress")
            for obj, fields in delta.items():
                if isinstance(fields, dict):
                    self.pm_fields.setdefault(obj, set()).update(fields)
                    self.status.setdefault(obj, {}).update(fields)
            now = (self.status.get("print_stats") or {}).get("state")
            # a change INTO an end state ends a job; a short print can go standby -> complete between two updates
            # (the first snapshot after connecting is never one: job_state is None then)
            ended = self.job_state is not None and self.job_state != now and now in ("complete", "cancelled", "error")
            if now != self.job_state:
                log.info("klipper %s: print %s -> %s", self.p.serial, self.job_state, now)
            self.job_state = now
            self.updated, self.heard_at = time.time(), elapsed.seconds()
            if isinstance(reported, dict) and "state" in reported:
                self.job_sample, self.job_mark = (epoch, self.updated), self.heard_at
            if self.state not in ONLINE and self.detected is not None and self.state != "klippy_not_ready":
                self.state = "connected" if self.detected.model_key != "generic" else "unknown_model"
        if klippy.get("state") in ("shutdown", "error", "startup"):
            self._set("klippy_not_ready", str(klippy.get("state_message") or f"Klipper {klippy['state']}"))
        elif klippy.get("state") == "ready" and self.state == "klippy_not_ready":
            self._again.set()                    # set up again: objects and model may have changed
        self.fam._emit(self.p.serial, "status", delta)
        if ended:
            self.fam._emit(self.p.serial, "job_ended", {})

    def _on_event(self, name: str, params: list) -> None:
        if name in ("notify_klippy_shutdown", "notify_klippy_disconnected"):
            with self.lock:
                was_job, self.job_state = self.job_state in ("printing", "paused"), None
            self._set("klippy_not_ready", "Klipper " + name.rsplit("_", 1)[-1])
            self._again.set()                    # set-up reads Klipper's own message (and waits for ready)
            if was_job:
                self.fam._emit(self.p.serial, "job_ended", {})
        elif name == "notify_klippy_ready":
            self._again.set()
        elif name == "notify_active_spool_set":
            v = (params[0] or {}).get("spool_id") if params and isinstance(params[0], dict) else None
            with self.lock:
                self.spool_id = v if isinstance(v, int) and not isinstance(v, bool) else None
                self.spool_changes += 1
            self.fam._emit(self.p.serial, "spool", {"spool_id": self.spool_id})
        elif name == "notify_spoolman_status_changed":
            v = (params[0] or {}).get("spoolman_connected") if params and isinstance(params[0], dict) else None
            with self.lock:
                self.spoolman_connected = v if isinstance(v, bool) else None


class KlipperFamily(LoadsMixin):
    def __init__(self, spoolman, hw_loader=kh.load, mr_factory=Moonraker, backoff: tuple[float, float] = (2.0, 60.0),
                 browser_factory=None, offline_after: float = OFFLINE_AFTER, sync_every: float = SYNC_EVERY):
        self.sm, self.hw, self.mr_factory, self.backoff = spoolman, hw_loader, mr_factory, backoff
        self.offline_after, self.sync_every = offline_after, sync_every
        self._reuse_seen: dict = {}      # (spool number, `registered`) -> the number was used before (`reused_usage`)
        self._stop_sync = threading.Event()
        self._sync_refusal = None  # last registry refusal reported by the periodic sync
        self._sync_thread: threading.Thread | None = None
        self._conns: dict[str, _Conn] = {}
        self._lock = threading.Lock()
        self._listeners: list = []
        self._spools: tuple[float, list] = (float("-inf"), [])  # Cached list and read time, always expired initially.
        self._started = False
        self._scan_lock = threading.Lock()
        self._scan_ended = float("-inf")
        self._twins_seen: tuple[set, set] = (set(), set())
        self._browser_factory = browser_factory      # discovery.Browser in the server; None in tests
        self._browser = None
        self._maps: dict[str, tuple] = {}            # pid -> (slot-map.xml mtime, entries)
        self.manual = kmanual.KlipperManualMaps(self)    # map by loading filament
        self._loads_init()

    # --- lifecycle -----------------------------------------------------------------------------------------------
    def start(self) -> None:
        self._started = True
        self._follow_start()
        if self._browser_factory is not None:
            self._browser = self._browser_factory(self._mdns_found).start()
        self._try_sync(starting=True)
        self._stop_sync.clear()
        self._sync_thread = threading.Thread(target=self._sync_loop, daemon=True, name="klipper-sync")
        self._sync_thread.start()

    def _try_sync(self, *, starting: bool = False) -> None:
        try:
            self.sync()
            if not starting:
                self._forget_twins()
        except (datastore_mode.DatastoreRefused, moved_store.StoreError) as exc:
            refusal = datastore_mode.pause_note(exc)      # a database away at the start too: tried again each round
            if self._sync_refusal != refusal:
                log.warning("klipper: registry sync paused: %s %s", *refusal)
                self._sync_refusal = refusal
        else:
            if self._sync_refusal is not None:
                log.info("klipper: registry sync resumed")
                self._sync_refusal = None

    def _publish_reuse(self) -> None:
        """Tell the printers' port which spool numbers were used before (`reused_usage`)."""
        try:
            if demo.is_on() or not self._conns or config.load().get("inventory_backend") != "native":
                return
            reused_usage.publish(InventoryClient(NATIVE_URL), self._reuse_seen, kusage._local_addrs())
        except Exception as exc:  # noqa: BLE001 - the inventory or the settings are away: told again the next round
            log.debug("klipper: the printers' port cannot be told of reused spool numbers (%s)", type(exc).__name__)

    def _sync_loop(self) -> None:
        """Pick up registry changes made by another process (the CLI): add, remove, a new host or API key."""
        while not self._stop_sync.wait(self.sync_every):
            try:
                self._try_sync()
                self._publish_reuse()
            except Exception:  # noqa: BLE001 - an unreadable registry: try again next round
                log.exception("klipper: registry sync failed")

    def _forget_twins(self) -> None:
        """Discovery reports addresses, so a printer added by name gets an unconfigured twin. No lookups unless the
        entries changed since the last look and there's an unconfigured one to compare: a name that won't resolve can
        take seconds, and this runs every round. A printer that moves shows up as a new entry, so it's looked at again.
        Not in the demo: its registry is the demo's and is never written."""
        if demo.is_on():
            return
        klipper = [p for p in registry.load().values() if p.family == "klipper"]
        now = ({p.serial for p in klipper if not p.configured}, {(p.host, p.port) for p in klipper if p.configured})
        if now[0] and now != self._twins_seen:
            registry.forget_found_at(set(discovery.added_at()))
        self._twins_seen = now

    def stop(self) -> None:
        self._started = False
        self._stop_sync.set()
        if self._sync_thread is not None:
            self._sync_thread.join(5)
            self._sync_thread = None
        if self._browser is not None:
            self._browser.stop()
            self._browser = None
        with self._lock:
            conns, self._conns = list(self._conns.values()), {}
        for c in conns:
            c.stop()
        self._follow_stop()

    def sync(self) -> None:
        """Match the connections to the registry: new printers connect, removed ones stop, a changed host, port or
        API key reconnects. In the demo no connection is made, and one made before it was switched on is closed."""
        if not self._started:
            return
        if demo.is_on():
            with self._lock:
                conns, self._conns = list(self._conns.values()), {}
            for c in conns:
                c.stop()
            return
        want = {p.serial: p for p in registry.load().values() if p.family == "klipper" and p.configured and p.host}
        kusage.publish_addresses_soon(want)
        start, stop, republish = [], [], []
        with self._lock:
            for pid, c in list(self._conns.items()):
                p = want.get(pid)
                if p is None or (p.host, p.port, p.api_key) != c.target:
                    stop.append(self._conns.pop(pid))
                elif p.lane_data != c.lane_mode:        # the CLI changed lane_data: apply it now, not at the next load
                    c.lane_mode = p.lane_data
                    republish.append(pid)
            for pid, p in want.items():
                if pid not in self._conns:
                    self._conns[pid] = _Conn(self, p)
                    start.append(self._conns[pid])
        for c in stop:
            c.stop()
        for c in start:
            c.start()
        for pid in republish:
            self._publish(pid)

    def _mdns_found(self, host: str, port: int, name: str) -> None:
        if demo.is_on():                  # a found printer is not recorded in the demo's registry
            return
        registry.detected_klipper(host, port, name, lookups=False)      # the browser's thread: _forget_twins does them

    def scan(self, subnet: str | None = None) -> list[dict]:
        """The owner's Scan: probe a /24 (this machine's by default) for Moonraker; found printers are recorded
        unconfigured. Raises ValueError for a bad or too large subnet, one the server can't reach (discovery.check_range),
        and while a scan runs or within SCAN_GAP of the last: one at a time across the server."""
        import ipaddress
        net = ipaddress.ip_network(subnet, strict=False) if subnet else discovery.own_subnet()
        if net is None:
            raise ValueError("cannot tell this machine's network; give a subnet")
        discovery.check_range(net)
        if not self._scan_lock.acquire(blocking=False):
            raise ValueError("a scan is already running; try again when it ends")
        try:
            wait = self._scan_ended + SCAN_GAP - time.monotonic()
            if wait > 0:
                raise ValueError(f"a scan just ended; try again in {math.ceil(wait)} s")
            try:
                found = discovery.scan(net)
            finally:
                self._scan_ended = time.monotonic()
        finally:
            self._scan_lock.release()
        added = discovery.added_at() if found else {}
        out = []
        for host, port in found:
            p = added.get((host, port)) or registry.detected_klipper(host, port, lookups=False)
            out.append({"id": p.serial, "host": host, "port": port, "name": registry.display_name(p),
                        "configured": p.configured})
        return out

    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def _emit(self, pid: str, event: str, data) -> None:
        for fn in list(self._listeners):
            try:
                fn(pid, event, data)
            except Exception:  # noqa: BLE001 - one bad listener must not stop the others
                log.exception("klipper listener failed on %s %s", pid, event)

    def _conn(self, pid: str) -> _Conn | None:
        with self._lock:
            return self._conns.get(pid)

    def ask_job_state(self, pid: str) -> None:
        """Have the printer's worker read its job state again within its next round (about 2 s)."""
        c = self._conn(pid)
        if c is not None:
            c.ask.set()

    def _need(self, pid: str) -> _Conn:
        c = self._conn(pid)
        if c is None:
            if registry.load().get(pid) is None:
                raise UnknownPrinter(pid)
            raise PrinterOffline(pid)
        return c

    # --- reads ---------------------------------------------------------------------------------------------------
    def state(self, pid: str) -> str:
        c = self._conn(pid)
        return "not_configured" if c is None else c.effective_state()

    def wait_settled(self, pid: str, timeout: float) -> str:
        c = self._conn(pid)
        if c is not None:
            c.ready.wait(timeout)
        return self.state(pid)

    def verified(self, pid: str) -> bool | None:
        c = self._conn(pid)
        path = _detected_path(pid)
        d = c.detected if c is not None else detect.read(path)
        return d.verified if d is not None else None

    def model(self, pid: str):
        """(Model, System, adapter) for the printer, from its last detection (generic single when unknown)."""
        hw = self.hw()
        c = self._conn(pid)
        path = _detected_path(pid)
        d = c.detected if c is not None and c.detected else detect.read(path)
        model = hw.model(d.model_key if d else "generic")
        system = hw.systems.get(d.system_key if d else "single") or hw.systems.get("single")
        return model, system, adapters.get(system.adapter if system else "single")

    def slots(self, pid: str) -> list[UnitState]:
        """The printer's units and slots, each slot under the owner's label (kmanual: map by loading filament)."""
        return kmanual.relabel(self.raw_slots(pid)[0], self.slot_map(pid))

    def raw_slots(self, pid: str) -> tuple[list[UnitState], str, str | None]:
        """(units under the printer's own labels, the adapter's name, print_stats state)."""
        c = self._need(pid)
        model, system, adapter = self.model(pid)
        with c.lock:
            st, sid, db = dict(c.status), c.spool_id, c.lane_db
        return adapter.read(st, sid, db, model, system, self.hw()), adapter.name, (st.get("print_stats") or {}).get("state")

    def slot_map(self, pid: str) -> dict:
        """The owner's slot map (kmanual.load_map), read again only when the file changed (from the database:
        every time)."""
        if moved_store.in_database("M27"):
            return kmanual.load_map(pid)
        path = kmanual._path(pid)
        datastore_mode.guard_store("M27", path)
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            mtime = None
        with self._lock:
            hit = self._maps.get(pid)
        if hit is not None and hit[0] == mtime:
            return hit[1]
        entries = kmanual.load_map(pid) if mtime is not None else {}
        with self._lock:
            self._maps[pid] = (mtime, entries)
        return entries

    def forget_slot_map(self, pid: str) -> None:
        with self._lock:
            self._maps.pop(pid, None)

    def printer_label(self, pid: str, label: str, st, sid, db, model, system, adapter) -> str:
        """The printer's label for the slot the owner calls `label`."""
        entries = self.slot_map(pid)
        if not entries:
            return label
        labels = [s.label for u in adapter.read(st, sid, db, model, system, self.hw()) for s in u.slots]
        return kmanual.printer_label(entries, label, labels)

    def _spool_list(self) -> list[dict]:
        t, spools = self._spools
        if time.monotonic() - t < SPOOL_CACHE:
            return spools
        try:
            spools = inventory_provider(self.sm).list_spools() or []
        except Exception as e:  # noqa: BLE001 - Spoolman down: slots show no spool, status still answers
            refused = datastore_mode.refusal_from(e)
            if refused is not None:
                raise refused from None
            log.info("klipper status: Spoolman unavailable (%s)", type(e).__name__)
            self._spools = (time.monotonic() - SPOOL_CACHE + SPOOL_RETRY, spools)    # the old list stands in meanwhile
            return spools
        self._spools = (time.monotonic(), spools)
        return spools

    def forget_spools(self) -> None:
        self._spools = (float("-inf"), self._spools[1])

    def summary(self, pid: str) -> dict | None:
        c = self._conn(pid)
        if c is None:
            return None
        with c.lock:
            st = dict(c.status)
        ps = st.get("print_stats") or {}
        return {"gcode_state": GCODE_STATE.get(ps.get("state"), "UNKNOWN") if c.effective_state() in ONLINE
                else "UNKNOWN",
                "percent": _percent(st), "remaining_min": _remaining(st), "job": ps.get("filename") or None}

    def live(self, pid: str, slot: bool = True) -> dict | None:
        """What the event watcher reads (None for a printer with no connection): `state` (the connection's), `print`
        (print_stats.state), `job`, `percent`, `message` (print_stats.message, Klipper's own error text), `sensors`
        ({object: filament_detected} for the runout sensors that are switched on) and `slot` ({label, present} of the
        filament system's active slot, None when it has none or does not say (always for one extruder, whose sensors
        are in `sensors`); left out when `slot` is False, which
        saves reading the filament system on every temperature update)."""
        c = self._conn(pid)
        if c is None:
            return None
        with c.lock:
            st = dict(c.status)
        ps = st.get("print_stats") or {}
        sensors = sensor_values(st)
        active = None
        try:
            units = self.slots(pid) if slot and self.model(pid)[2].name != "single" else []
        except datastore_mode.DatastoreRefused:
            raise
        except Exception:  # noqa: BLE001 - an odd status must not stop the watcher
            units = []
        for u in units:
            for sl in u.slots:
                if sl.active and sl.present is not None:
                    active = {"label": sl.label, "present": sl.present}
        return {"state": c.effective_state(), "print": ps.get("state"), "job": ps.get("filename") or "",
                "percent": _percent(st), "message": clean_text(ps.get("message") or ""), "sensors": sensors,
                "slot": active}

    def _spoolman_warning(self, c) -> str | None:
        """The warning of `c`, worked out again when the listener was switched since Moonraker was asked."""
        with c.lock:
            (configuration, at), warning = c.warning_from, c.spoolman_warning
        try:
            url = self.reporting_url()
        except Exception as e:                  # settings in a file or database that does not answer: status still does
            log.debug("klipper %s: cannot read the settings (%s); the last warning stays", c.p.serial, type(e).__name__)
            return warning
        if configuration is not None and url != at:
            warning = kusage.spoolman_warning(configuration, url, c.p.host)
            with c.lock:
                c.spoolman_warning, c.warning_from = warning, (configuration, url)
        return warning

    def reporting_url(self, url=None):
        if url is None:
            url = getattr(self.sm, "base_url", None)
        return moonraker_takeover.reporting_url(config.load(), url)

    def readiness_slots(self, pid, url):
        url = self.reporting_url(url)
        c = self._conn(pid)
        if c is None or c.effective_state() not in ("connected", "unknown_model") or not (c.sub and c.sub.connected):
            return None
        configuration = c.client.server_config()
        endpoint = (configuration.get("spoolman") or {}).get("server")
        if not isinstance(endpoint, str) or not isinstance(url, str):
            return None
        remote = urllib.parse.urlsplit(endpoint if "://" in endpoint else "http://" + endpoint)
        selected = urllib.parse.urlsplit(url)
        if (remote.scheme, remote.path.rstrip("/"), remote.query, remote.fragment) != (
                selected.scheme, selected.path.rstrip("/"), selected.query, selected.fragment):
            return None
        if kusage.spoolman_report(configuration, url, c.p.host)["match"] != "same":
            return None
        if kusage.spoolman_connected(c.client) is not True:
            return None
        model, system, adapter = self.model(pid)
        wanted = dict(c.sub.objects)
        if not wanted or len(wanted) > 128:
            return None
        observed = elapsed.seconds()
        spool_id = c.client.spool_id()
        values = c.client.query(wanted)
        db = c.client.db_get("lane_data") if system and system.adapter == "lanedata" else None
        units = adapter.read(values, spool_id, db, model, system, self.hw())
        if not c.sub.connected or c.client.spool_id() != spool_id:
            return None
        return [{"label": slot.label, "spool_id": slot.spool_id, "observed": observed}
                for unit in kmanual.relabel(units, self.slot_map(pid)) for slot in unit.slots
                if slot.spool_id is not None and (slot.present is True or
                    (slot.present is None and (adapter.name == "single" or slot.active) and slot.spool_id == spool_id))]

    def production_dispatch_port(self, pid: str):
        from ...plugins.print_management.dispatch_ports import KlipperDispatchPort

        return KlipperDispatchPort(self, pid)

    def production_station_report(self, pid: str, challenge: dict):
        """Read the enrolled site's optional signed station extension on the existing transport."""
        c = self._conn(pid)
        if c is None:
            return None
        with c.lock:
            sub = c.sub
            seq = c.job_sample
            if (c.state != "connected" or sub is None or not sub.connected or seq != (sub.drops, challenge["reported_at"])
                    or c.pm_session != challenge["session"]):
                return None
        try:
            frame = c.client._call("GET", "/server/spoolwarden/readiness", query=challenge)
        except (OSError, MoonrakerError):
            return None
        if self._conn(pid) is not c:
            return None
        with c.lock:
            if c.sub is not sub or not sub.connected or c.job_sample != seq or sub.drops != seq[0]:
                return None
        return frame

    def production_status(self, pid: str) -> dict | None:
        """Read job-state evidence from this subscription epoch only."""
        c = self._conn(pid)
        if c is None:
            return None
        with c.lock:
            sub = c.sub
            if (c.state not in ONLINE or sub is None or not sub.connected or
                    c.job_sample is None or c.job_sample[0] != sub.drops):
                return None
            state = GCODE_STATE.get(c.job_state, "UNKNOWN")
            session = c.pm_session
            drops, observed = c.job_sample
            status_at = c.updated                # any status of this session; job_sample above is the state's own age
            marks = {"updated_mark": c.job_mark, "status_mark": c.heard_at}
            fresh = {obj: {key: c.status[obj][key] for key in keys} for obj, keys in c.pm_fields.items()}
            progress = fresh.get("virtual_sdcard", {}).get("progress")
        model, system, adapter = self.model(pid)
        units = adapter.read(fresh, None, None, model, system, self.hw())
        if not sub.connected or sub.drops != drops:
            return None
        if adapter.name == "single" or not any(slot.present is not None for unit in units for slot in unit.slots):
            units = ()    # one extruder's sensor is for its slot's words only: no job decision rests on it
        return {"gcode_state": state, "updated": observed, "status_at": status_at, **marks,
                "session": session, "temps": _temps(fresh),
                "percent": progress * 100 if type(progress) in (int, float) and 0 <= progress <= 1 else None,
                "ams": [{"slots": [{"present": slot.present} for slot in unit.slots]} for unit in units]}

    def status(self, pid: str) -> dict | None:
        c = self._conn(pid)
        if c is None:
            return None
        from ..status import _spool_view
        with c.lock:
            st, updated, message = dict(c.status), c.updated, c.message
        state = c.effective_state()
        try:
            units = self.slots(pid)
        except datastore_mode.DatastoreRefused:
            raise
        except Exception:  # noqa: BLE001 - an odd status must not fail the whole answer
            log.exception("klipper %s: cannot read slots", pid)
            units = []
        by_id = {s.get("id"): s for s in self._spool_list()}
        single = bool(units) and self.model(pid)[2].name == "single"
        ams = []
        for u in units:
            ams.append({"unit": u.unit, "label": u.label, "kind": u.kind, "type_name": u.kind.title(),
                        "say": [], "slots": [
                            {"slot": i, "label": s.label, "say": list(s.say), "type": s.material or "",
                             "color_hex": (s.color or "").lstrip("#"), "preset_id": "", "active": s.active,
                             "present": s.present, "reading": None,
                             "spool": _spool_view(by_id[s.spool_id]) if s.spool_id in by_id else None,
                             "spool_id": s.spool_id}
                            for i, s in enumerate(u.slots)]})
            if single:    # a sensor that reads empty must not hide the active spool: 0.8.2 said null here
                for slot in ams[-1]["slots"]:
                    if slot["present"] is False and slot["spool_id"] is not None:
                        slot.update(present=None, sensor_empty=True)
        ps = st.get("print_stats") or {}
        info = ps.get("info") or {}
        notes = [message] if state == "klippy_not_ready" and message else []
        if state == "unknown_model":
            with c.lock:
                detected = c.detected
            notes.append(generic_note(detected.system_key if detected else "Klipper"))
        out = {
            "gcode_state": GCODE_STATE.get(ps.get("state"), "UNKNOWN") if state in ONLINE else "UNKNOWN",
            "stage": "", "job": ps.get("filename") or "", "percent": _percent(st),
            "layer": info.get("current_layer"), "total_layers": info.get("total_layer"),
            "remaining_min": _remaining(st), "eta": None, "temps": _temps(st), "ams": ams, "presence": "printer",
            "notes": notes, "hms": [], "print_error": "", "light": None,
            "print_fault": state in ONLINE and ps.get("state") == "error",
            "updated": int(updated) if updated else None, "family": "klipper", "state": state,
        }
        with c.lock:
            out["spoolman_warning"] = kusage.with_connection(self._spoolman_warning(c), c.spoolman_connected)
        asked = self.reused_notes(pid)
        if asked:
            out["notes"] = notes + asked        # the web app and the setup page show the notes
            out["reused"] = asked               # the command line and the app show these
        from .. import auto_slot
        try:
            adapter_name = self.model(pid)[2].name
        except datastore_mode.DatastoreRefused:
            raise
        except Exception:  # noqa: BLE001
            adapter_name = None
        return auto_slot.annotate(pid, out, adapter=adapter_name)

    # --- usage ---------------------------------------------------------------------------------------------------
    def usage(self, pid: str, days: float, *, evidence=False) -> list[dict]:
        rows = kusage.entries(pid, days, evidence=evidence)
        p = registry.load().get(pid)
        if p is None or demo.is_on() or config.load().get("inventory_backend") != "native":
            return rows
        try:
            refused = reused_usage.read(InventoryClient(NATIVE_URL), reused_usage.REFUSED, [])
        except Exception as exc:  # noqa: BLE001 - the inventory is away: the log still lists
            log.warning("klipper usage %s: refused reports cannot be read (%s)", pid, type(exc).__name__)
            return rows
        return reused_usage.merge(rows, refused, p.host, kusage._local_addrs(), registry.display_name(p),
                                  time.time() - days * 86400)

    def catch_up_waiting(self) -> None:
        """The 5-minute round: each connected printer whose jobs wait for a catch-up takes them up now, not only at its
        next job end. A printer removed by the command line loses its Checks counts here."""
        if demo.is_on():
            return
        gone = {pid for pid in kusage.kept_printers() if self._conn(pid) is None}
        if gone:
            for pid in gone - set(registry.peek()):
                kusage.forget(pid)
        kusage.keep_waiting()
        for pid in sorted(kusage.waiting_printers() | set(self._conns.copy())):     # each is looked at once after a start
            c = self._conn(pid)
            if c is not None and c.state in ONLINE:
                kusage.catch_up_if_waiting(pid, c.client, known=self._job_spool(c))

    def _record_job(self, pid: str) -> None:
        c = self._conn(pid)
        if c is None:
            return
        job, end = None, time.monotonic() + HISTORY_WAIT
        while True:      # Moonraker closes the job's history entry just after print_stats changes
            try:
                job = c.client.history_last()
            except MoonrakerError as e:
                log.warning("klipper %s: job ended but its history is unavailable (%s); no usage entry", pid, e)
                return
            if not job or job.get("status") != "in_progress":
                break
            if time.monotonic() >= end:
                log.warning("klipper %s: Moonraker still shows job %s in progress; no usage entry", pid,
                            job.get("job_id"))
                return
            time.sleep(0.5)
        if not job:
            log.warning("klipper %s: a job ended but Moonraker's history has no job (is [history] on?)", pid)
            return
        with c.lock:
            spool_id = kusage.job_spool_id(job, c.spool_id)
        known = self._job_spool(c)
        spool, origin = known(spool_id)
        kusage.record(pid, job, spool_id, spool=spool, origin=origin, client=c.client, known=known)

    def _job_spool(self, c):
        """What the Hub knows of a job's spool number on printer `c`: a function giving (spool, origin). The origin,
        and with it the price, is taken only when the printer reports to this inventory (asked once)."""
        from ...inventory_identity import observation

        same: list[bool] = []       # the answer about the printer's inventory, once asked

        def known(spool_id):
            spool = next((row for row in self._spool_list() if row.get("id") == spool_id), None) if spool_id else None
            origin = observation(spool)
            if origin and not same:
                try:
                    report = kusage.spoolman_report(c.client.server_config(), self.reporting_url(), c.p.host)
                except (MoonrakerError, OSError):     # OSError: the settings are in a database that does not answer
                    report = {}
                same.append(report.get("match") == "same")
            return spool, origin if origin and same[0] else {}
        return known

    # --- camera --------------------------------------------------------------------------------------------------
    def camera_url(self, pid: str) -> str | None:
        c = self._conn(pid)
        if c is None:
            return None
        for cam in c.webcams:
            url = cam.get("stream_url") if cam.get("enabled", True) else None
            service = str(cam.get("service") or "").lower()
            if service and not service.startswith(MJPEG):
                continue            # the camera hub reads MJPEG only; WebRTC, HLS, jmuxer or an iframe show nothing
            if isinstance(url, str) and url:
                full = urllib.parse.urljoin(f"http://{hostaddr.url_host(c.p.host)}/", url)     # an IPv6 host in brackets
                u = urllib.parse.urlsplit(full)
                # the URL comes from the printer: only http(s) on the printer itself (never file:, another host)
                if u.scheme in ("http", "https") and (u.hostname or "").lower() == c.p.host.lower():
                    return full
                log.warning("klipper %s: webcam %r ignored: not an http(s) stream on the printer", pid,
                            cam.get("name"))
        return None

    def camera_kind(self, pid: str) -> str | None:
        return "mjpeg" if self.camera_url(pid) else None

    # --- commands ------------------------------------------------------------------------------------------------
    def command(self, pid: str, action: str) -> dict:
        from ...plugins.print_management import control_gate

        with control_gate.acquire_printer(pid, action):
            c = self._need(pid)
            if c.state not in ONLINE:
                raise PrinterOffline(pid)
            model, _system, _adapter = self.model(pid)
            try:
                if action in ("pause", "resume"):
                    c.client.print_action(action)
                elif action == "stop":
                    c.client.print_action("cancel")
                elif action in ("light_on", "light_off"):
                    g = model.light_on if action == "light_on" else model.light_off
                    if not g:
                        return {"ok": False, "reply": {"reason": "not_supported",
                                                       "message": "no light gcode in klipper_hardware.xml for this printer"}}
                    c.client.gcode(kh.fill(g))
                else:
                    raise ValueError(f"unknown action {action}")
            except Offline:
                raise PrinterOffline(pid) from None
            except MoonrakerError as e:
                return {"ok": False, "reply": {"reason": "refused", "message": str(e)}}
            return {"ok": True, "reply": {"result": "success"}}


def _percent(st: dict) -> int:
    try:
        return int(round(float((st.get("virtual_sdcard") or {}).get("progress") or 0) * 100))
    except (TypeError, ValueError):
        return 0


def _remaining(st: dict) -> int:
    ps = st.get("print_stats") or {}
    try:
        done = float((st.get("virtual_sdcard") or {}).get("progress") or 0)
        spent = float(ps.get("print_duration") or 0)
    except (TypeError, ValueError):
        return 0
    if ps.get("state") not in ("printing", "paused") or done <= 0 or spent <= 0:
        return 0
    return int(round(spent / done - spent) / 60)


def _temps(st: dict) -> dict:
    def t(obj):
        o = st.get(obj) or {}
        return {"current": o.get("temperature"), "target": o.get("target")}
    exts = sorted((k for k in st if k == "extruder" or (k.startswith("extruder") and k[8:].isdigit())),
                  key=lambda k: int(k[8:] or 0))
    chamber = next((k for k in st if k.startswith("temperature_sensor") and "chamber" in k.lower()), None)
    return {"nozzle": [t(k) for k in exts], "bed": t("heater_bed"),
            "chamber": {"current": (st.get(chamber) or {}).get("temperature"), "target": None} if chamber else None}

