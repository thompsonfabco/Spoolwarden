"""A printer that still remembers a reused spool number: the printers' port refuses its usage unless the spool is placed on that
printer, and the Hub's usage log shows the report as not booked. Files mode and PostgreSQL."""
import json
import time
from types import SimpleNamespace

import pytest
from fakes.local_inventory import Local
from starlette.testclient import TestClient
from test_w01_t03_4 import pg  # noqa: F401  (fixture: the PostgreSQL inventory provider)

from spoolwarden import intake_history, inventory_api_clients as clients_mod, inventory_meta, moonraker_takeover as takeover
from spoolwarden import native_inventory_service as nis
from spoolwarden import inventory_client, reused_usage
from spoolwarden.bridge import registry
from spoolwarden.bridge.klipper import manager
from spoolwarden.bridge.klipper import usage as klipper_usage
from spoolwarden.inventory_database import NativeInventory, create_empty

PRINTER = "192.168.50.18"       # the printer the reused spool is placed on, or not
OTHER = "192.168.50.19"         # a second printer on the port
SPOOL = "/api/v1/spool/1"       # the reused spool, as Moonraker names it
ENDED_2020 = 1577836800.0       # end of a print of the earlier spool 1


@pytest.fixture(params=["files", "postgresql"])
def hub(request, tmp_path, monkeypatch):
    """The Hub's inventory service and the printers' port on one store; spool 1's number is in an older usage log."""
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    db, extra = tmp_path / "inventory.db", {}
    if request.param == "postgresql":
        provider = request.getfixturevalue("pg")
        extra = {"provider": provider, "api_clients": lambda: clients_mod.EMPTY}
        monkeypatch.setattr(nis, "_installation", lambda: "reuse-test")
        with provider.open() as repo:
            _spool(NativeInventory(repo))
    else:
        create_empty(db)
        inventory_meta.create(tmp_path / inventory_meta.PATH.name)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(db)) as conn:
            _spool(NativeInventory(conn))
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: [])
    monkeypatch.setattr(takeover, "_looks", {})       # no name look-up kept from another test
    printer = registry.add_klipper("Voron", PRINTER, 7125).serial
    klipper_usage._write(printer, [{"id": "k-1", "job": "1", "file": "old.gcode", "status": "completed",
                                    "source": "moonraker", "ended": ENDED_2020, "spool_id": 1}])
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"bind": "0.0.0.0", "clients": [PRINTER, OTHER], "armed": True}), encoding="utf-8")
    port = nis.create_app(db, legacy_policy=policy, **extra)
    base = f"http://print-hub.home.arpa:{takeover.PORT}"
    with TestClient(nis.create_app(db, **extra), base_url="http://localhost") as service:
        client = Local(service)
        monkeypatch.setattr(manager, "InventoryClient", lambda url: client)
        monkeypatch.setattr(inventory_client, "InventoryClient", lambda url: client)
        monkeypatch.setattr(manager.config, "load", lambda: {"inventory_backend": "native"})
        with TestClient(port, base_url=base, client=(PRINTER, 4000)) as own, \
                TestClient(port, base_url=base, client=(OTHER, 4000)) as other:
            def listed():       # the port again, with a "Read and write" tool entry for the printer's own address
                entry = clients_mod.Client(PRINTER, "Moonraker", clients_mod.READ_WRITE)
                app = nis.create_app(db, legacy_policy=policy, **{
                    **extra, "api_clients": lambda: clients_mod.ClientList("192.168.50.2", (entry,))})
                return TestClient(app, base_url=base, client=(PRINTER, 4000))

            yield SimpleNamespace(client=client, own=own, other=other, pid=printer, listed=listed)


def _spool(inventory):
    inventory.create_filament({"name": "PLA", "weight": 1000, "density": 1.24, "diameter": 1.75})
    inventory.create_spool({"filament_id": 1, "remaining_weight": 500})


def tell_port():
    """One round of the Hub's main service."""
    manager.KlipperFamily._publish_reuse(SimpleNamespace(_conns={"x": None}, _reuse_seen={}))


def use(printer):
    return printer.put(f"{SPOOL}/use", json={"use_length": 1000})


def left(hub):
    return hub.client.get("spool/1")["remaining_weight"]


def rows(hub):
    return manager.KlipperFamily.usage(None, hub.pid, 36500)


def test_a_printer_that_remembers_a_reused_number_is_refused_and_the_log_says_so(hub):
    tell_port()
    assert use(hub.own).status_code == 404 and left(hub) == 500
    new = rows(hub)[0]
    assert (new["spool_id"], new["error"]) == (1, "number_reused") and 2.9 < new["grams"] < 3.1
    assert [r.get("error") for r in rows(hub)[1:]] == [None]      # the earlier spool's print is as it was


def test_a_reused_spool_placed_on_the_printer_is_charged(hub):
    hub.client.patch("spool/1", {"location": "Voron – T0"})
    tell_port()
    assert use(hub.own).status_code == 200 and left(hub) < 500
    charged = left(hub)
    assert use(hub.other).status_code == 404 and left(hub) == charged      # placed there, not on the other printer
    assert [r.get("error") for r in rows(hub)] == [None]          # the other address is not this printer


def test_the_jobs_own_row_says_it_was_not_booked(hub):
    tell_port()
    use(hub.own)
    at = rows(hub)[0]["ended"]
    klipper_usage._write(hub.pid, [{"id": "k-2", "job": "2", "file": "new.gcode", "status": "completed",
                                    "source": "moonraker", "started": at - 60, "ended": at + 60, "spool_id": 1,
                                    "grams": 3.0}])
    assert [(r["id"], r.get("error")) for r in rows(hub)] == [("k-2", "number_reused")]


def test_a_number_used_once_is_charged(hub):
    klipper_usage._write(hub.pid, [])
    tell_port()
    assert use(hub.own).status_code == 200 and left(hub) < 500


def test_a_renamed_printer_keeps_its_spools_at_once_and_after_the_next_round(hub):
    hub.client.patch("spool/1", {"location": "Voron – T0"})
    tell_port()
    assert registry.rename(hub.pid, "Trident")
    assert use(hub.own).status_code == 200
    tell_port()
    assert use(hub.own).status_code == 200
    hub.client.patch("spool/1", {"location": "Trident – T0"})      # loaded under the new name before the next round
    assert use(hub.own).status_code == 200


def test_a_failed_name_lookup_keeps_the_printers_last_address(hub, monkeypatch):
    registry.set_address(hub.pid, "voron.local")
    hub.client.patch("spool/1", {"location": "Voron – T0"})
    monkeypatch.setattr(reused_usage.socket, "getaddrinfo", lambda *a: [(2, 1, 6, "", (PRINTER, 0))])
    tell_port()

    def fail(*a):
        raise OSError("no such name")

    monkeypatch.setattr(reused_usage.socket, "getaddrinfo", fail)
    monkeypatch.setattr(takeover, "LOOKUP_KEEP_S", 0.0)       # the name is looked up anew
    tell_port()
    assert use(hub.own).status_code == 200


def test_a_printer_with_a_read_and_write_entry_is_refused_too(hub):
    tell_port()
    with hub.listed() as tool:
        assert use(tool).status_code == 404 and left(hub) == 500
        hub.client.patch("spool/1", {"location": "Voron – T0"})
        assert use(tool).status_code == 200 and left(hub) < 500


def test_the_refused_job_is_marked_not_the_print_started_after_it(hub):
    tell_port()
    use(hub.own)
    at = rows(hub)[0]["ended"]
    job = {"file": "new.gcode", "status": "completed", "source": "moonraker", "spool_id": 1, "grams": 3.0}
    klipper_usage._write(hub.pid, [{**job, "id": "k-2", "job": "2", "started": at - 60, "ended": at + 30},
                                    {**job, "id": "k-3", "job": "3", "started": at + 120, "ended": at + 900}])
    assert {r["id"]: r.get("error") for r in rows(hub)} == {"k-2": "number_reused", "k-3": None}


def test_the_job_without_a_spool_number_is_marked_not_the_booked_print_before_it(hub):
    tell_port()
    use(hub.own)
    at = rows(hub)[0]["ended"]
    booked = {"id": "k-3", "job": "3", "file": "old.gcode", "status": "completed", "source": "moonraker",
              "started": at - 400, "ended": at - 300, "spool_id": 1, "grams": 3.0}
    klipper_usage._write(hub.pid, [booked])
    listed = rows(hub)      # the running job is not recorded yet
    assert [(r["job"], r.get("error")) for r in listed] == [("", "number_reused"), ("3", None)]
    # Moonraker's record of a job whose number it cleared at the start names no spool
    klipper_usage.record(hub.pid, {"job_id": "000004", "filename": "new.gcode", "status": "completed",
                                   "start_time": at - 2, "end_time": at + 130, "filament_used": 27.0, "metadata": {},
                                   "auxiliary_data": [{"name": "spool_ids", "value": []}]}, None)
    assert [(r["job"], r["spool_id"], r.get("error")) for r in rows(hub)] == [
        ("000004", 1, "number_reused"), ("3", 1, None)]


def test_reports_that_no_job_holds_mark_none_and_make_one_row(hub):
    tell_port()
    use(hub.own)
    use(hub.own)
    at = rows(hub)[0]["ended"]
    klipper_usage._write(hub.pid, [{"id": "k-3", "job": "3", "file": "old.gcode", "status": "completed",
                                    "source": "moonraker", "started": at - 400, "ended": at - 300, "spool_id": 1}])
    assert [(r["job"], r.get("error")) for r in rows(hub)] == [("", "number_reused"), ("3", None)]


def _job_row(job, started, ended, spool):
    """A recorded Klipper job as the usage log keeps it."""
    return {"id": f"k-{job}", "job": job, "file": "new.gcode", "status": "completed", "source": "moonraker",
            "started": started, "ended": ended, "spool_id": spool}


def test_the_job_is_marked_when_the_printers_clock_is_a_few_seconds_ahead(hub):
    tell_port()
    use(hub.own)
    at = rows(hub)[0]["ended"]
    # the number was booked, then given again and printed within 10 minutes; the refused job starts "after" its report
    klipper_usage._write(hub.pid, [_job_row("3", at - 120, at - 60, 1), _job_row("4", at + 3, at + 40, None),
                                    _job_row("5", at + 8, at + 90, None)])
    assert [(r["job"], r.get("error")) for r in rows(hub)] == [("5", None), ("4", "number_reused"), ("3", None)]


def test_a_late_report_marks_the_job_that_names_the_number(hub):
    tell_port()
    use(hub.own)
    at = rows(hub)[0]["ended"]
    klipper_usage._write(hub.pid, [_job_row("3", at - 12, at - 2, 1), _job_row("4", at - 1, at + 40, None)])
    assert [(r["job"], r.get("error")) for r in rows(hub)] == [("4", None), ("3", "number_reused")]


def test_between_two_prints_the_job_that_names_the_number_is_marked(hub):
    tell_port()
    use(hub.own)
    at = rows(hub)[0]["ended"]
    for later, marked in ((None, "3"), (1, "4")):      # named alike, the job starting soon wins
        klipper_usage._write(hub.pid, [_job_row("3", at - 12, at - 2, 1), _job_row("4", at + 3, at + 40, later)])
        assert [r["job"] for r in rows(hub) if r.get("error")] == [marked]


def test_two_refused_prints_in_a_row_are_both_marked_with_the_printers_clock_ahead(hub, monkeypatch):
    tell_port()
    at = time.time()
    for when in (at, at + 16):
        monkeypatch.setattr(reused_usage, "time", SimpleNamespace(time=lambda: when, monotonic=time.monotonic))
        use(hub.own)
    # the second report falls into the first job's span, as the second job "starts" after it
    klipper_usage._write(hub.pid, [_job_row("3", at + 3, at + 18, None), _job_row("4", at + 19, at + 40, None)])
    assert [(r["job"], r.get("error")) for r in rows(hub)] == [("4", "number_reused"), ("3", "number_reused")]


def test_two_refused_prints_in_a_row_are_both_marked(hub, monkeypatch):
    tell_port()
    at = time.time()
    for when in (at, at + 16):
        monkeypatch.setattr(reused_usage, "time", SimpleNamespace(time=lambda: when, monotonic=time.monotonic))
        use(hub.own)
    klipper_usage._write(hub.pid, [_job_row("3", at - 1, at + 10, 1), _job_row("4", at + 15, at + 40, None)])
    assert [(r["job"], r.get("error")) for r in rows(hub)] == [("4", "number_reused"), ("3", "number_reused")]


def _silent_names(monkeypatch, seconds):
    """A look-up of a name ending in .local takes `seconds` and finds nothing."""
    real = reused_usage.socket.getaddrinfo

    def silent(host, *a):
        if not str(host).endswith(".local"):
            return real(host, *a)
        time.sleep(seconds)
        raise OSError("no such name")

    monkeypatch.setattr(reused_usage.socket, "getaddrinfo", silent)


def test_a_rename_waits_for_no_silent_name(hub, monkeypatch):
    registry.set_address(hub.pid, "dead-one.local")
    registry.add_klipper("Two", "dead-two.local", 7125)
    registry.add_klipper("Three", "dead-three.local", 7125)
    _silent_names(monkeypatch, 3)
    started = time.monotonic()
    assert registry.rename(hub.pid, "Trident")
    assert time.monotonic() - started < 1


def test_a_spool_on_a_printer_whose_name_is_not_yet_known_is_not_refused(hub, monkeypatch):
    registry.set_address(hub.pid, "slow-one.local")
    other = registry.add_klipper("Two", OTHER, 7125).serial
    hub.client.patch("spool/1", {"location": "Voron – T0"})
    _silent_names(monkeypatch, 3)
    tell_port()
    assert other and use(hub.other).status_code == 404 and left(hub) == 500     # a printer that is known
    assert use(hub.own).status_code == 200 and left(hub) < 500
