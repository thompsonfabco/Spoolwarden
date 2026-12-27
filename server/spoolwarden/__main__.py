"""Run the app API: `python -m spoolwarden` (HTTPS on 0.0.0.0:<port>, one worker)."""
import logging
import ssl
import sys
import threading
import time
from contextlib import asynccontextmanager

import anyio.to_thread
import uvicorn
from uvicorn.main import STARTUP_FAILURE

from . import __version__, config, database_ask, datastore_mode, demo, event_sink, hub_jobs, logging_cfg, modules, moved_store, procguard, watch
from .api import create_app
from .inventory import outbox
from .bridge import camera, discovery, family, mapping, registry, usage
from .bridge.connection import Manager
from .bridge.klipper import discovery as klipper_discovery
from .bridge.klipper.manager import KlipperFamily
from .demo import printers as demo_printers
from .inventory import save_replay
from .inventory_client import InventoryClient
from .inventory_backends import configured_client

log = logging.getLogger(__name__)


CONNECTED = {"connected", "needs_developer_mode"}  # Manager states with a live MQTT session
REGISTRY_ERROR_EVERY = 60.0  # seconds between log lines about an unreadable printer registry


def recover_mapping(mapper) -> None:
    """Check for pending slot snapshots at Hub start. A database mode refusal is logged with its reason and action
    and the Hub still starts (diagnostics stay reachable); any other failure is logged as before."""
    try:
        mapper.recover_pending()
    except datastore_mode.DatastoreRefused as e:
        log.warning("mapping: pending slot snapshots not checked: %s; %s", e, e.action)
    except Exception:
        log.exception("mapping: cannot check for pending slot snapshots")


def discovery_callback(manager):
    """The SSDP listener's `on_found`. A configured printer the manager is connected to keeps its IP whatever an
    announcement says (an announce from elsewhere cannot steer the Access Code to another host); the registry
    logs every IP change of a configured printer. An unreadable registry, or a database that does not give it, is
    logged at most once a minute."""
    last_error = [float("-inf")]

    def found(info: dict) -> None:
        if demo.is_on():          # the demo's registry is the demo's: an announcement is not recorded
            return
        serial = info["serial"]
        if not registry.SERIAL.fullmatch(serial):   # an entry the owner could not remove again
            return
        keep = manager.state(serial) in CONNECTED
        try:
            registry.detected(serial, info["ip"], info.get("model", ""), info.get("name", ""), keep_ip=keep)
        except (registry.RegistryError, datastore_mode.DatastoreRefused, moved_store.StoreError) as e:
            now = time.monotonic()
            if now - last_error[0] >= REGISTRY_ERROR_EVERY:
                last_error[0] = now
                if isinstance(e, registry.RegistryError):
                    log.error("printer discovery: %s", e)
                else:
                    log.warning("printer discovery paused (%s): %s", *datastore_mode.pause_note(e))
    return found


def printer_lifespan(manager, listener_factory=discovery.Listener, camera_hub=None, tracker=None, mapper=None,
                     klipper=None, watcher=None, loop=None, enterprise_scheduler=None, extra_providers=(),
                     gateway_camera=None, saves=None):
    """Starlette lifespan: the printer connection manager and the SSDP listener live as long as the app.
    A listener that cannot bind (port in use) is logged and skipped; printers already set up still work.
    The slot mapper (if given) restores, once its printer is connected and idle, any slot snapshot a killed job
    left; on the way out it stops a running mapping job and waits for its restore BEFORE the printer connections
    close (a restore needs them). Then the usage tracker (if given) stops taking new jobs, and the camera hub (if
    given) stops every camera source, so no ffmpeg outlives the app. The event watcher and the 5-minute loop (if
    given) start with the printers and stop first. The gateway camera source (if given) is registered on the app
    once every printer provider has started, and withdrawn before they stop. The keeper of unfinished saves (if given)
    starts before the printers and stops after them."""
    @asynccontextmanager
    async def lifespan(app):
        from . import webhooks
        from .enterprise.store.datastore_epoch import EpochWorker
        epoch_worker = EpochWorker()
        webhook_stop = webhooks.start()
        listener = None
        started = []
        try:
            epoch_worker.start()
            _make_push_key()
            _wake_pending_build()
            if saves is not None:
                saves.start()
            if tracker is not None:
                tracker.recover()             # what a stop left open, before this start sees a print end
            if manager is not None:
                if not demo.is_on():          # no listening on the network in the demo
                    try:
                        listener = listener_factory(discovery_callback(manager)).start()
                    except OSError as e:
                        log.warning("printer discovery is off: %s", e)
                manager.start()
            if klipper is not None:
                klipper.start()
            for provider in extra_providers:
                started.append(provider)
                provider.start()
            if watcher is not None:
                watcher.start()
            if loop is not None:
                loop.start()
            if enterprise_scheduler is not None:
                enterprise_scheduler.start()
            if mapper is not None:
                recover_mapping(mapper)
            if gateway_camera is not None:
                app.state.gateway_camera_source = gateway_camera
            yield
        finally:
            if gateway_camera is not None:
                app.state.gateway_camera_source = None
            webhook_stop.set()
            try:
                for events_part in (epoch_worker, enterprise_scheduler, loop, watcher):
                    if events_part is not None:
                        await anyio.to_thread.run_sync(events_part.stop)
                if mapper is not None:
                    try:
                        await anyio.to_thread.run_sync(mapper.shutdown)
                    except Exception:
                        log.exception("mapping: shutdown failed")
                for provider in reversed(started):
                    try:
                        await anyio.to_thread.run_sync(provider.stop)
                    except Exception:
                        log.exception("printer provider shutdown failed")
                if klipper is not None:
                    await anyio.to_thread.run_sync(klipper.stop)
                if manager is not None:
                    await anyio.to_thread.run_sync(manager.stop)
                if listener is not None:
                    await anyio.to_thread.run_sync(listener.stop)
                if tracker is not None:
                    tracker.stop()
                if saves is not None:
                    saves.stop()
            finally:
                if camera_hub is not None:
                    await anyio.to_thread.run_sync(camera_hub.shutdown)
    return lifespan


def gateway_camera(enabled, hub):
    """The print management gateway's source for the printers' cameras, or None while that module is off."""
    if "print_management" not in enabled:
        return None
    from .plugins.print_management.gateway.media_relay import GatewayCameraSource
    return GatewayCameraSource(hub)


class _NoHub:
    """Stands in for the camera hub when `printers` is off: nothing to end on a signal."""

    def begin_stop(self) -> None:
        pass


GRACEFUL_SHUTDOWN = 5  # seconds uvicorn waits for open connections (camera streams) before the lifespan exit


class _Server(uvicorn.Server):
    """uvicorn waits for open connections before running the lifespan shutdown, so an open MJPEG stream would
    hold `systemctl stop`. The signal handler first tells the camera hub to end its streams."""

    def __init__(self, config: uvicorn.Config, on_exit):
        super().__init__(config)
        self._on_exit = on_exit
        self._jobs = None       # the socket on which the catalog job asks for what needs the master key

    async def startup(self, sockets=None) -> None:
        """The job socket opens only once the port is bound: a second Hub, which cannot bind it, never touches the
        running Hub's socket."""
        await super().startup(sockets=sockets)
        database_ask.started()
        if self.started and not config.START_SHORT.is_set():    # a short start is ended and made again
            _report_start()
        if self.started:
            self._jobs = hub_jobs.start()

    async def shutdown(self, sockets=None) -> None:
        if self._jobs is not None:
            await anyio.to_thread.run_sync(self._jobs.stop)
        await super().shutdown(sockets=sockets)

    def handle_exit(self, sig, frame) -> None:
        try:
            self._on_exit()
        finally:
            super().handle_exit(sig, frame)


def _report_start() -> None:
    """Records that the Hub started, on its own thread: the start neither waits for it nor fails with it."""
    def send() -> None:
        try:
            event_sink.emit_stored("hub.started", "hub", {"version": __version__})
        except Exception as e:  # noqa: BLE001 - an event that cannot be written must not touch the Hub
            log.warning("the start of the Hub could not be recorded: %s", type(e).__name__)
    threading.Thread(target=send, daemon=True, name="hub-started").start()


def serve(app, hub, **kw) -> None:
    """Run uvicorn. A server that never started (port in use, bad certificate ...) exits with uvicorn's
    STARTUP_FAILURE code 3 so systemd's `Restart=on-failure` retries; Ctrl-C ends quietly, as `uvicorn.run`."""
    server = _Server(uvicorn.Config(app, **kw), hub.begin_stop)
    again = None
    if config.START_SHORT.is_set():     # started without the database: restart once the settings read
        def end() -> None:
            hub.begin_stop()
            server.should_exit = True
        again = config.when_settings_return(end)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(STARTUP_FAILURE)
    if again is not None and again.is_set():
        sys.exit(1)     # not a clean end: systemd's `Restart=on-failure` starts it with all of its settings


def _browser(on_found):
    """The Klipper mDNS browser; in the demo (it is decided when the family starts) nothing listens on the network."""
    if demo.is_on():
        return _NoBrowser()
    return klipper_discovery.Browser(on_found)


class _NoBrowser:
    def start(self):
        return self

    def stop(self) -> None:
        pass


def event_parts(sm, manager=None, klipper=None, mapper=None, *, ctx=None):
    """The event store as the sink in force, the printer watcher (listening to both families) and the 5-minute loop.
    A spool's weight changed by the Hub is checked for running low at once."""
    event_sink.set_sink(event_sink.StoreSink())
    event_sink.set_weight_hook(lambda inventory: watch.check_low(inventory))
    busy = (lambda pid: bool(mapper.running(pid))) if hasattr(mapper, "running") else None
    dispatcher = ctx.printers if ctx is not None and isinstance(ctx.printers, family.Printers) else None
    watcher = watch.Watcher(mapping_busy=busy).attach(bambu=manager, klipper=klipper, providers=dispatcher)

    def check_rows():
        from . import status
        return status.collect()
    loop = watch.Loop(inventory=sm, watcher=watcher, rows=check_rows)
    from .profiles import builds
    loop.build_wake = builds.wake_pending
    if klipper is not None:      # the demo's pretend family has no catch-up
        loop.klipper_catch_up = lambda: getattr(klipper, "catch_up_waiting", lambda: None)()
    if ctx is not None:
        from .core.maintenance import MaintenanceLoop

        loop.telemetry = ctx.telemetry
        loop.hardware_readers = ctx.hardware_readers
        loop.rule_journal = ctx.rule_journal
        loop.maintenance = MaintenanceLoop()
    return watcher, loop


def extra_printer_providers(sm, cfg):
    """Construct trusted enabled printer providers once, before starting any connections."""
    from copy import deepcopy
    from .core.plugins import enabled_trusted_plugins
    from .core.registry import ContributionRegistry

    factories = ContributionRegistry()
    if demo.is_on():
        return {}
    for plugin in enabled_trusted_plugins(cfg):
        for name, factory in plugin.printer_factories:
            if name in ("bambu", "klipper") or not callable(factory):
                raise ValueError("invalid contributed printer factory")
            factories.register(name, factory)
    factories.seal()
    # Factories must not connect until lifespan.start; network policy still applies.
    providers = {}
    for name in factories.keys():
        provider = factories.get(name)(sm, deepcopy(cfg))
        if provider is not None:
            providers[name] = provider
    return providers


def _make_push_key() -> None:
    """ENTERPRISE_PG: the web unit cannot write, so the Hub makes the push key at its start. A failure is logged and
    the start goes on; the sender asks for the key again when it needs it."""
    try:
        if moved_store.in_database("O17"):
            from .web import push
            push.vapid()
    except Exception as e:  # noqa: BLE001 - no push key must not stop the Hub
        log.warning("the push key could not be made at start: %s", type(e).__name__)


def _wake_pending_build() -> None:
    """A profile build asked for in the database whose wake was lost. A failure is logged and the start goes on."""
    try:
        from .profiles import builds
        builds.wake_pending()
    except Exception as e:  # noqa: BLE001 - a lost wake must not stop the Hub
        log.warning("the pending profile build could not be checked at start: %s", type(e).__name__)


def main() -> None:
    with database_ask.starting():     # a database that is away is waited for once, not step by step
        _run()


def _run() -> None:
    cfg = config.load_for_start()
    logging_cfg.configure(cfg)
    procguard.close_to_account()      # before any secret is read: the catalog update shares this account
    etc = config.paths().etc
    on = modules.enabled(cfg)
    sm = configured_client(cfg, default=InventoryClient)
    klipper = KlipperFamily(sm, browser_factory=_browser) if "klipper" in on else None
    if klipper is not None:           # the real family while the demo is off, the pretend one while it is on
        klipper = demo_printers.Switch(klipper, demo_printers.Family("klipper", sm))
    providers = extra_printer_providers(sm, cfg)
    ent_kw: dict = {"extra_providers": tuple(providers.values())} if providers else {}
    ent_kw["saves"] = save_replay.Keeper(sm)
    if "enterprise" in on or datastore_mode.postgres_bound():
        from . import enterprise
        ent_sched = getattr(enterprise, "scheduler", None)
        if ent_sched is not None:
            ent_kw["enterprise_scheduler"] = ent_sched
    if "printers" in on:
        manager = demo_printers.Switch(Manager(spoolman=sm), demo_printers.Family("bambu", sm))
        tracker = usage.Tracker(manager, sm)   # listens before the manager connects: sees every first report
        printers = family.Printers(bambu=manager, klipper=klipper, providers=providers)
        hub = camera.Hub(printer_state=printers.state,  # route camera trust checks to the owning provider
                         klipper_url=(lambda pid: klipper.camera_url(pid)) if klipper else None,
                         extension_provider=providers.get)
        mapper = mapping.Mapper(manager)               # one per process: the app's routes and the lifespan share it
        manager.add_listener(mapping.LayoutWatch(manager, mapper))   # stale map on a layout change, idle re-map
        app = create_app(sm, printers=printers, camera_hub=hub, mapper=mapper,
                         enabled_modules=on)
        watcher, loop = event_parts(sm, manager, klipper, mapper, ctx=app.state.ctx)
        app.router.lifespan_context = printer_lifespan(manager, camera_hub=hub, tracker=tracker, mapper=mapper,
                                                       klipper=klipper, watcher=watcher, loop=loop,
                                                       gateway_camera=gateway_camera(on, hub), **ent_kw)
    elif klipper is not None or providers:
        # Klipper or contributed printers only: no Bambu Manager, SSDP listener, usage tracker or slot mapper
        printers = family.Printers(bambu=None, klipper=klipper, providers=providers)
        hub = camera.Hub(printer_state=printers.state, klipper_url=(lambda pid: klipper.camera_url(pid)) if klipper else None,
                         extension_provider=providers.get)
        app = create_app(sm, printers=printers, camera_hub=hub, mapper=object(), enabled_modules=on)
        watcher, loop = event_parts(sm, None, klipper, ctx=app.state.ctx)
        app.router.lifespan_context = printer_lifespan(None, camera_hub=hub, klipper=klipper, watcher=watcher,
                                                       loop=loop, gateway_camera=gateway_camera(on, hub), **ent_kw)
    else:
        # no bridge at all: the printer routes answer 409 module_off and never reach these stand-ins
        hub = _NoHub()
        app = create_app(sm, printers=object(), camera_hub=hub, mapper=object(), enabled_modules=on)
        _, loop = event_parts(sm, ctx=app.state.ctx)
        if "print_management" in on:
            from .plugins.print_management.external_runs import ExternalRuns
            loop.production_health = ExternalRuns(None).tick
        app.router.lifespan_context = printer_lifespan(None, loop=loop, **ent_kw)
    threading.Thread(target=outbox.at_start, args=(cfg,), name="inventory-outbox", daemon=True).start()
    serve(app, hub, **serve_options(cfg, etc))


def serve_options(cfg: dict, etc) -> dict:
    """uvicorn's options for the kit server. One worker only: the pairing and inventory locks are per process.
    No proxy headers: nothing proxies this port, so X-Forwarded-For from a local process (uvicorn trusts loopback
    by default) must not become the client address the setup page's LAN check, lockout and audit lines use.
    No access log: request lines go to the journal, and a query string or path can hold what must stay out of it (the
    PC sync's Bambu Studio user id, printer serials); the kit's own log lines say what happened."""
    opts: dict = {
        "host": "0.0.0.0",
        "port": cfg["port"],
        "ssl_certfile": str(etc / "cert.pem"),
        "ssl_keyfile": str(etc / "key.pem"),
        "workers": 1,
        "timeout_graceful_shutdown": GRACEFUL_SHUTDOWN,
        "proxy_headers": False,
        "forwarded_allow_ips": "",
        "access_log": False,
    }
    if datastore_mode.enterprise_auth_forced() or "enterprise" in modules.enabled(cfg):
        from . import enterprise
        from .enterprise.store.errors import StoreUnavailable
        ca_path = etc / "enterprise" / "mtls_ca.pem"
        try:
            mtls = enterprise.policy.get_toggles().get("mtls_enabled")
        except (StoreUnavailable, datastore_mode.DatastoreRefused) as exc:
            # the base functions run with the database down (design 10.1): the server starts with the last known
            # network policy's client-certificate setting (network-lkg.xml); with none, it asks for client
            # certificates wherever they could be on (mTLS cannot be turned on without the Enterprise CA)
            from .enterprise.store import network_lkg
            mtls = bool(network_lkg.fallback()["mtls_enabled"])
            log.warning("The Enterprise database is unavailable (%s); starting with client certificates %s", exc,
                        "required (the last known network policy, or the Enterprise CA with none)" if mtls
                        else "off (the last known network policy, or no Enterprise CA)")
            from .enterprise.auth import signin
            signin._note_store_state(True, str(getattr(exc, "reason", "") or ""))
        if mtls:
            if not ca_path.is_file():
                raise RuntimeError("mtls_enabled is True but etc/enterprise/mtls_ca.pem is missing")
            # mTLS requires client certs on the HTTPS port; internal loopback health checks use etc/enterprise/mtls_client.pem when present
            opts["ssl_cert_reqs"] = ssl.CERT_REQUIRED
            opts["ssl_ca_certs"] = str(ca_path)
    return opts


if __name__ == "__main__":
    main()
