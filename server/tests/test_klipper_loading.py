"""Klipper loads, unloads and follow mode: Spoolman locations follow what the printer shows (spec §6)."""
import json
import threading
import time
from pathlib import Path

import pytest

from spoolwarden import intake_history, inventory
from spoolwarden.bridge import loading, registry, status
from spoolwarden.bridge.klipper import hardware as kh
from spoolwarden.bridge.klipper import loads
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.spoolman import Spoolman

DATA = Path(__file__).parent / "data" / "klipper"
LOC = "SV08 MAX – T0"


def wait_for(pred, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.03)
    return False


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(loads, "CONFIRM_TIMEOUT", 2.0)
    kh._reset_cache()
    yield
    kh._reset_cache()


@pytest.fixture
def sm(spoolman_url):
    s = Spoolman(spoolman_url)
    s.ensure_fields()
    return s


@pytest.fixture
def fil(sm):
    v = sm.post("vendor", {"name": "SUNLU"})
    return sm.post("filament", {"name": "PLA+ Grey", "vendor_id": v["id"], "material": "PLA", "color_hex": "8a8c8e"})


def spool(sm, fil, location, prev=None):
    extra = {} if prev is None else {"prev_location": json.dumps(prev)}
    return sm.post("spool", {"filament_id": fil["id"], "location": location, "extra": extra})


def loc_of(sm, sid):
    return sm.get(f"spool/{sid}")["location"]


def prev_of(sm, sid):
    return inventory.prev_entry(sm.get(f"spool/{sid}"))[0]


@pytest.fixture
def printer(moonraker, sm):
    moonraker.objects = json.loads((DATA / "SV08-MAX" / "objects.json").read_text())["objects"]
    moonraker.status = json.loads((DATA / "SV08-MAX" / "status.json").read_text())
    moonraker.hostname = "SV08MAX"
    pid = registry.add_klipper("SV08 MAX", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    fam.start()
    assert fam.wait_settled(pid, 8) == "connected"
    yield fam, pid, moonraker
    fam.stop()


def test_location_formats():
    assert status.location("SV08 MAX", "T0", family="klipper") == LOC
    assert status.location("H2D", "A1") == "H2D – AMS A1"           # Bambu unchanged


def test_dry_run_changes_nothing(printer, sm, fil):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 2")
    r = fam.load(sm, pid, "T0", s["id"], True, sealed_location="Sealed stock")
    assert r["dry_run"] is True and r["confirmed"] is None
    assert r["command"] == {"gcode": f"SET_ACTIVE_SPOOL ID={s['id']}"}
    assert r["slot"]["location"] == LOC
    assert fake.gcode_log == [] and loc_of(sm, s["id"]) == "Shelf 2"


def test_load_confirmed_moves_location(printer, sm, fil):
    fam, pid, fake = printer
    old = spool(sm, fil, LOC, prev="Shelf 1")
    new = spool(sm, fil, "Shelf 2")
    r = fam.load(sm, pid, "T0", new["id"], False, sealed_location="Sealed stock")
    assert r["confirmed"] is True, r["problems"]
    assert fake.gcode_log == [f"SET_ACTIVE_SPOOL ID={new['id']}"]
    assert loc_of(sm, new["id"]) == LOC and prev_of(sm, new["id"]) == "Shelf 2"
    assert loc_of(sm, old["id"]) == "Shelf 1"
    assert r["moved_back"] == [{"id": old["id"], "location": "Shelf 1"}]


def test_load_not_confirmed_no_spoolman_write(printer, sm, fil):
    fam, pid, fake = printer
    fake.ignore_gcode = True
    s = spool(sm, fil, "Shelf 2")
    r = fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")
    assert r["confirmed"] is False and "not confirmed" in r["problems"][0]
    assert loc_of(sm, s["id"]) == "Shelf 2"


def test_load_gcode_refused_word_for_word(printer, sm, fil):
    fam, pid, fake = printer
    fake.gcode_errors["SET_ACTIVE_SPOOL"] = "Unknown command:\"SET_ACTIVE_SPOOL\""
    s = spool(sm, fil, "Shelf 2")
    r = fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")
    assert r["confirmed"] is False
    assert any("Unknown command" in p for p in r["problems"])
    assert loc_of(sm, s["id"]) == "Shelf 2"


def test_load_ws_drop_mid_confirm(printer, sm, fil, monkeypatch):
    """Review Focus 1: the websocket closes between the gcode and the confirmation → not confirmed, no write."""
    fam, pid, fake = printer
    monkeypatch.setattr(loads, "CONFIRM_TIMEOUT", 30.0)     # far from the test's own ceiling: only the drop can end it early
    fake.ignore_gcode = True                 # the printer takes the gcode but no update arrives ...
    s = spool(sm, fil, "Shelf 2")

    def drop_soon():
        if wait_for(lambda: fake.gcode_log):         # ... the gcode has arrived: the kit is now waiting to confirm
            fake.drop()
    dropper = threading.Thread(target=drop_soon)
    dropper.start()
    t0 = time.monotonic()
    r = fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")
    dropper.join(10)
    assert time.monotonic() - t0 < 15      # the drop ended the wait, not the 30 s timeout
    assert r["confirmed"] is False
    assert loc_of(sm, s["id"]) == "Shelf 2"


def test_load_notices_a_drop_it_only_sees_the_end_of(printer, sm, fil, monkeypatch):
    """The drop comes and the reconnect is done between two looks at `connected` (a busy machine; the reviewer's flaky
    run of the test above): the next look ends the wait, instead of the wait running out. Counted, not timed."""
    fam, pid, fake = printer
    fake.ignore_gcode = True
    s = spool(sm, fil, "Shelf 2")
    real_wait, real_model = fam._wait_shows, fam.model
    looks = []
    waiter = []                 # the follow thread calls model() as well when the printer reconnects

    def wait_shows(*a):
        waiter.append(threading.current_thread())
        try:
            return real_wait(*a)
        finally:
            waiter.clear()

    def model(p):
        if threading.current_thread() in waiter:
            looks.append(1)
            if len(looks) == 1:
                sub = fam._conn(pid).sub
                before = sub.drops
                fake.drop()
                assert wait_for(lambda: sub.drops > before and sub.connected)
        return real_model(p)
    monkeypatch.setattr(fam, "_wait_shows", wait_shows)
    monkeypatch.setattr(fam, "model", model)
    r = fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")
    assert len(looks) == 1 and r["confirmed"] is False
    assert loc_of(sm, s["id"]) == "Shelf 2"


def test_load_refused_while_printing(printer, sm, fil):
    fam, pid, fake = printer
    fake.push({"print_stats": {"state": "printing"}})
    assert wait_for(lambda: fam.status(pid)["gcode_state"] == "RUNNING")
    s = spool(sm, fil, "Shelf 2")
    with pytest.raises(loading.SlotInUse):
        fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")
    fake.push({"print_stats": {"state": "paused"}})
    assert wait_for(lambda: fam.status(pid)["gcode_state"] == "PAUSE")
    assert fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")["confirmed"] is True


def test_load_unknown_slot_and_spool(printer, sm, fil):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 2")
    with pytest.raises(loading.NotFound):
        fam.load(sm, pid, "T5", s["id"], True, sealed_location="Sealed stock")
    with pytest.raises(loading.NotFound):
        fam.load(sm, pid, "T0", 9999, True, sealed_location="Sealed stock")


def test_tap_follow_mode(printer, sm, fil):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 3")
    fake.set_spool(s["id"])                  # an nfc2klipper tap runs SET_ACTIVE_SPOOL on the printer
    assert wait_for(lambda: loc_of(sm, s["id"]) == LOC)
    assert prev_of(sm, s["id"]) == "Shelf 3"
    fake.set_spool(None)                     # CLEAR_ACTIVE_SPOOL on the printer → back to its shelf
    assert wait_for(lambda: loc_of(sm, s["id"]) == "Shelf 3")


def _spoolman_down(fam, monkeypatch):
    """Spoolman fails every move until the test sets the returned event. Not "fails once": the printer's own updates
    retry the move, and a retry right after the failure took the call count past 1 before a test polling every 30 ms
    saw it (the flaky test_connect_reconcile_is_retried_when_spoolman_was_down and its two siblings)."""
    real, calls, up = fam._move, [], threading.Event()

    def flaky(*a, **kw):
        calls.append(a)
        if not up.is_set():
            raise OSError("Spoolman unreachable")
        return real(*a, **kw)
    monkeypatch.setattr(fam, "_move", flaky)
    return calls, up


def test_follow_retries_a_tap_when_spoolman_was_down(printer, sm, fil, monkeypatch):
    """FA-066: a spool change made while Spoolman fails is applied on the next update, not lost."""
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 3")
    calls, up = _spoolman_down(fam, monkeypatch)
    fake.set_spool(s["id"])
    assert wait_for(lambda: len(calls) >= 1)
    time.sleep(0.2)
    assert loc_of(sm, s["id"]) == "Shelf 3"
    up.set()                                 # Spoolman is back
    fam._follow_fail.clear()                 # and the pause has run out
    fam._follow_q.put(pid)                   # the next update
    assert wait_for(lambda: loc_of(sm, s["id"]) == LOC)


def test_follow_retries_an_unload_when_spoolman_was_down(printer, sm, fil, monkeypatch):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 3")
    fake.set_spool(s["id"])
    assert wait_for(lambda: loc_of(sm, s["id"]) == LOC)
    calls, up = _spoolman_down(fam, monkeypatch)
    fake.set_spool(None)
    assert wait_for(lambda: len(calls) >= 1)
    time.sleep(0.2)
    assert loc_of(sm, s["id"]) == LOC
    up.set()
    fam._follow_fail.clear()
    fam._follow_q.put(pid)
    assert wait_for(lambda: loc_of(sm, s["id"]) == "Shelf 3")


def test_connect_reconcile_is_retried_when_spoolman_was_down(moonraker, sm, fil, monkeypatch):
    s = spool(sm, fil, "Shelf 1")
    moonraker.set_spool(s["id"])
    pid = registry.add_klipper("Voron", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    calls, up = _spoolman_down(fam, monkeypatch)
    fam.start()
    try:
        assert fam.wait_settled(pid, 8) == "unknown_model"
        assert wait_for(lambda: len(calls) >= 1)
        time.sleep(0.2)
        assert loc_of(sm, s["id"]) == "Shelf 1"
        up.set()                             # Spoolman is back
        fam._follow_fail.clear()             # and the pause has run out
        fam._follow_q.put(pid)               # the next update
        assert wait_for(lambda: loc_of(sm, s["id"]) == "Voron – T0")
    finally:
        fam.stop()


def test_reconnect_during_a_follow_move_keeps_the_rebaseline(printer, sm, fil, monkeypatch):
    """A disconnect that pops the seen map while a move is in flight: the move's late write must not recreate it, or
    the next status skips the connect baseline and unloads what Moonraker forgot."""
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 3")
    fam._seen[pid] = {"T0": None}
    real = fam._move

    def move_then_disconnect(*a, **kw):
        r = real(*a, **kw)
        fam._on_change(pid, "klippy", {"state": "disconnected"})
        return r
    monkeypatch.setattr(fam, "_move", move_then_disconnect)
    fam._follow_move(pid, "T0", s["id"])
    assert pid not in fam._seen


def test_one_failing_slot_does_not_block_the_next(printer, monkeypatch):
    fam, pid, fake = printer
    fam._seen[pid] = {"T0": None, "T1": None}
    monkeypatch.setattr(fam, "_current", lambda p: {"T0": 11, "T1": 12})
    done = []

    def move(p, label, sid):
        if label == "T0":
            raise OSError("bad patch")
        done.append(label)
    monkeypatch.setattr(fam, "_follow_move", move)
    fam._follow_check(pid)
    assert done == ["T1"]


def test_a_failing_spoolman_pauses_the_follow_calls_with_a_growing_bounded_backoff(printer, monkeypatch):
    fam, pid, fake = printer
    clock = [100.0]
    fam._follow_clock = lambda: clock[0]
    fam._seen[pid] = {"T0": None, "T1": None}
    monkeypatch.setattr(fam, "_current", lambda p: {"T0": 11, "T1": 12})
    calls, broken = [], [True]

    def move(p, label, sid):
        calls.append(label)
        if broken[0]:
            raise OSError("spoolman down")
        fam._seen[p][label] = sid
    monkeypatch.setattr(fam, "_follow_move", move)
    first, cap = loads.FOLLOW_BACKOFF
    fam._follow_check(pid)
    assert calls == ["T0", "T1"]                       # both slots tried once: one failure does not skip the other
    fam._follow_check(pid)
    clock[0] += first - 0.1
    fam._follow_check(pid)
    assert len(calls) == 2                             # inside the pause: Spoolman is not called
    clock[0] += 0.2
    fam._follow_check(pid)
    assert len(calls) == 4                             # the pause is over; fails again, and the pause doubles
    clock[0] += first + 0.1
    fam._follow_check(pid)
    assert len(calls) == 4
    for _ in range(10):                                # the pause stops growing at the cap
        clock[0] += cap + 0.1
        fam._follow_check(pid)
    assert fam._follow_fail[pid][1] == cap
    n = len(calls)
    broken[0] = False
    clock[0] += cap + 0.1
    fam._follow_check(pid)
    assert len(calls) == n + 2 and pid not in fam._follow_fail      # a success clears it
    fam._seen[pid] = {"T0": None, "T1": None}
    broken[0] = True
    fam._follow_check(pid)
    assert fam._follow_fail[pid][1] == first           # and the next failure starts small again


def test_tap_during_kit_load(printer, sm, fil):
    """Review Focus 2: a kit load of spool A is in flight and a tap sets spool B → one spool ends in the slot,
    the one the printer shows."""
    fam, pid, fake = printer
    a = spool(sm, fil, "Shelf A")
    b = spool(sm, fil, "Shelf B")
    fake.ignore_gcode = True                 # the kit's gcode never lands; the tap does

    def tap():
        if wait_for(lambda: fake.gcode_log):         # the kit's gcode has gone out and it is waiting to confirm
            fake.set_spool(b["id"])
    tapper = threading.Thread(target=tap)
    tapper.start()
    r = fam.load(sm, pid, "T0", a["id"], False, sealed_location="Sealed stock")
    tapper.join(10)
    assert r["confirmed"] is False
    assert wait_for(lambda: loc_of(sm, b["id"]) == LOC)
    here = [x["id"] for x in sm.get("spool") if x.get("location") == LOC]
    assert here == [b["id"]]
    assert loc_of(sm, a["id"]) == "Shelf A"


def test_connect_reconciles_what_the_printer_shows(moonraker, sm, fil):
    """Final review I4: a tap while the kit was not running. At connect the printer's spool wins: it moves into the
    slot and the spool Spoolman still had there goes back to its shelf."""
    old = spool(sm, fil, "Voron – T0", prev="Shelf 5")
    s = spool(sm, fil, "Shelf 1")
    moonraker.set_spool(s["id"])             # set on the printer before the kit connects
    pid = registry.add_klipper("Voron", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    fam.start()
    try:
        assert fam.wait_settled(pid, 8) == "unknown_model"
        assert wait_for(lambda: loc_of(sm, s["id"]) == "Voron – T0")
        assert loc_of(sm, old["id"]) == "Shelf 5"
    finally:
        fam.stop()


def test_connect_reconciles_even_when_the_first_follow_check_came_too_early(moonraker, sm, fil, monkeypatch):
    """The FLAKY run of the test above (v0.4.2 pre-tag): the first snapshot's follow check ran before the subscriber
    was marked connected, did nothing, and nothing asked again until the printer's next change. Here the first check is
    made to do nothing on purpose; set-up asks once more after the snapshot, so the reconcile still happens.

    Set-up's request waits for that first check: a follow thread that wakes late would otherwise take both requests as
    one check (`_follow_run` coalesces them), and the stub would swallow the only one."""
    checks: list[str] = []
    first_done = threading.Event()
    real = KlipperFamily._follow_check

    def first_one_too_early(self, pid):
        checks.append(pid)
        if len(checks) == 1:
            first_done.set()
            return
        real(self, pid)
    monkeypatch.setattr(KlipperFamily, "_follow_check", first_one_too_early)
    old = spool(sm, fil, "Voron – T0", prev="Shelf 5")
    s = spool(sm, fil, "Shelf 1")
    moonraker.set_spool(s["id"])
    pid = registry.add_klipper("Voron", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    put = fam._follow_q.put

    def set_up_waits_for_the_first_check(item):
        if not threading.current_thread().name.startswith("moonraker-"):     # the subscriber's own requests go at once
            first_done.wait(8)
        put(item)
    monkeypatch.setattr(fam._follow_q, "put", set_up_waits_for_the_first_check)
    fam.start()
    try:
        assert fam.wait_settled(pid, 8) == "unknown_model"
        assert wait_for(lambda: loc_of(sm, s["id"]) == "Voron – T0")
        assert loc_of(sm, old["id"]) == "Shelf 5" and len(checks) >= 2
    finally:
        fam.stop()


def test_connect_leaves_spoolman_alone_when_the_printer_shows_none(moonraker, sm, fil):
    """Moonraker forgets its active spool on a restart: an empty printer slot is no reason to unload Spoolman."""
    s = spool(sm, fil, "Voron – T0", prev="Shelf 5")
    pid = registry.add_klipper("Voron", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    fam.start()
    try:
        assert fam.wait_settled(pid, 8) == "unknown_model"
        time.sleep(0.5)
        assert loc_of(sm, s["id"]) == "Voron – T0"
    finally:
        fam.stop()


def test_unknown_spool_on_the_printer_changes_nothing(printer, sm, fil, caplog):
    """Final review I3: the printer shows a spool this Spoolman does not have (another Spoolman, a deleted spool)."""
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 1")
    assert fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")["confirmed"] is True
    import logging
    with caplog.at_level(logging.WARNING):
        fake.set_spool(99999)
        time.sleep(1.0)
        for i in range(5):                   # more updates must not repeat the attempt
            fake.push({"print_stats": {"print_duration": float(i)}})
        time.sleep(0.5)
    assert loc_of(sm, s["id"]) == LOC        # nothing sent back for a spool we cannot place
    assert sum("99999" in r.getMessage() for r in caplog.records) == 1
    assert not any(r.levelname == "ERROR" for r in caplog.records)
    s2 = spool(sm, fil, "Shelf 2")
    fake.set_spool(s2["id"])                 # a real spool afterwards still follows
    assert wait_for(lambda: loc_of(sm, s2["id"]) == LOC)


def test_renamed_printer_keeps_prev(printer, sm, fil):
    """Review Focus 3: spools sitting in a renamed printer keep their shelf as prev_location."""
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 1")
    assert fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")["confirmed"] is True
    registry.rename(pid, "Big Sovol")
    # the spool still says "SV08 MAX – T0"; a load into the renamed printer must not make that its shelf
    fake.set_spool(None)
    t = spool(sm, fil, "Shelf 9")
    fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")
    assert loc_of(sm, s["id"]) == "Big Sovol – T0"
    assert prev_of(sm, s["id"]) == "Shelf 1"
    assert loc_of(sm, t["id"]) == "Shelf 9"


def test_unload_sends_back_and_clears(printer, sm, fil):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 1")
    assert fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")["confirmed"] is True
    r = fam.unload(sm, pid, "T0", False, sealed_location="Sealed stock")
    assert r["moved_back"] == [{"id": s["id"], "location": "Shelf 1"}]
    assert fake.gcode_log[-1] == "CLEAR_ACTIVE_SPOOL"
    assert loc_of(sm, s["id"]) == "Shelf 1"
    with pytest.raises(loading.NotFound):
        fam.unload(sm, pid, "T0", False, sealed_location="Sealed stock")


def test_clear_sends_back_clears_the_printer_and_shapes_the_answer(printer, sm, fil):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 1")
    assert fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")["confirmed"] is True
    d = fam.clear(sm, pid, "T0", True, sealed_location="Sealed stock")
    assert d["dry_run"] is True and loc_of(sm, s["id"]) == LOC and d["printer_cleared"] is True
    r = fam.clear(sm, pid, "T0", False, sealed_location="Sealed stock")
    assert fake.gcode_log[-1] == "CLEAR_ACTIVE_SPOOL"
    assert (r["slot"], r["moved_back"], r["waiting_ended"], r["printer_cleared"]) == ("T0", "Shelf 1", False, True)
    assert r["spool"]["id"] == s["id"] and loc_of(sm, s["id"]) == "Shelf 1"
    again = fam.clear(sm, pid, "T0", False, sealed_location="Sealed stock")      # nothing recorded: not an error
    assert again["spool"] is None and again["moved_back"] is None


def test_clear_offline_is_spoolman_only(sm, fil):
    pid = registry.add_klipper("Gone", "127.0.0.1", 9).serial
    s = spool(sm, fil, "Gone – T0", prev="Shelf 4")
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 5)
        r = fam.clear(sm, pid, "T0", False, sealed_location="Sealed stock")
        assert r["moved_back"] == "Shelf 4" and r["printer_cleared"] is False
        assert loc_of(sm, s["id"]) == "Shelf 4"
    finally:
        fam.stop()


def test_unload_of_a_slot_with_no_safe_gcode_is_a_not_found(printer, sm, fil, monkeypatch):
    from spoolwarden.bridge.klipper.adapters.base import UnknownSlot
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 1")
    assert fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")["confirmed"] is True

    def refuse(self, *a, **kw):
        raise UnknownSlot("lane name not usable in gcode")
    monkeypatch.setattr(type(fam.model(pid)[2]), "clear_gcode", refuse)
    with pytest.raises(loading.NotFound, match="T0"):
        fam.unload(sm, pid, "T0", False, sealed_location="Sealed stock")
    assert loc_of(sm, s["id"]) == LOC        # nothing moved


def test_unload_offline_is_spoolman_only(sm, fil):
    pid = registry.add_klipper("Gone", "127.0.0.1", 9).serial
    s = spool(sm, fil, "Gone – T0", prev="Shelf 4")
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    fam.start()
    try:
        fam.wait_settled(pid, 5)
        r = fam.unload(sm, pid, "T0", False, sealed_location="Sealed stock")
        assert r["moved_back"] == [{"id": s["id"], "location": "Shelf 4"}]
    finally:
        fam.stop()


def test_nozzle_from_klipper_config(printer, sm, fil):
    fam, pid, fake = printer
    fake.status["configfile"] = {"settings": {"extruder": {"nozzle_diameter": 0.6}}}
    fam.sync()
    c = fam._conn(pid)
    c._again.set()                       # set up again: re-reads the config
    assert wait_for(lambda: fam._nozzle(pid) == (0.6, False))
    s = spool(sm, fil, "Shelf 2")
    r = fam.load(sm, pid, "T0", s["id"], True, sealed_location="Sealed stock")
    assert (r["nozzle_mm"], r["nozzle_assumed"], r["preset"]) == (0.6, False, None)


def test_nozzle_assumed_from_xml(printer):
    fam, pid, fake = printer
    assert fam._nozzle(pid) == (0.4, True)


def test_a_klipper_load_writes_spool_loaded_and_unloaded_in_one_batch(printer, sm, fil, tmp_path):
    from spoolwarden import event_sink
    from spoolwarden.events import EventStore
    store = EventStore(tmp_path / "state" / "events")
    event_sink.set_sink(event_sink.StoreSink(store))
    try:
        fam, pid, fake = printer
        old = spool(sm, fil, LOC, prev="Shelf 1")
        new = spool(sm, fil, "Shelf 2")
        fam.load(sm, pid, "T0", new["id"], False, sealed_location="Sealed stock")
        es = store.read()["events"]
        assert [(e["kind"], e["subject"]["id"]) for e in es] == [("spool.unloaded", str(old["id"])),
                                                                  ("spool.loaded", str(new["id"]))]
        assert es[1]["data"]["after_location"] == LOC and es[1]["data"]["after_slot"] == "T0"
        assert es[0]["data"]["batch"] == es[1]["data"]["batch"]
        fam.load(sm, pid, "T0", new["id"], True, sealed_location="Sealed stock")      # a preview
        assert len(store.read()["events"]) == 2
    finally:
        event_sink.set_sink(None)


# ---------- checked out, the one send-back, Return ----------

SINCE = "2026-11-20T10:00:00Z"


def test_a_klipper_load_records_home_and_time_and_slot_to_slot_keeps_them(printer, sm, fil):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 2")
    assert fam.load(sm, pid, "T0", s["id"], False)["confirmed"] is True
    home, since = inventory.prev_entry(sm.get(f"spool/{s['id']}"))
    assert home == "Shelf 2" and since and since.endswith("Z")
    # a spool arriving from another slot keeps the home and the time it had (the follow move's patch)
    other = spool(sm, fil, "SV08 MAX \u2013 T1")
    sm.patch(f"spool/{other['id']}", {"extra": {**inventory.prev_extra("Shelf 9", SINCE)}})
    patch = loads._patch(sm.get(f"spool/{other['id']}"), LOC)
    assert inventory.prev_entry({"extra": patch["extra"]}) == ("Shelf 9", SINCE)
    older = spool(sm, fil, "SV08 MAX \u2013 T1", prev="Shelf 8")                  # an older entry, no time
    patch = loads._patch(sm.get(f"spool/{older['id']}"), LOC)
    assert inventory.prev_entry({"extra": patch["extra"]}) == ("Shelf 8", None)


def test_a_klipper_unload_with_no_home_is_placed_by_the_rules(printer, sm, fil):
    from spoolwarden import storage
    fam, pid, fake = printer
    s = spool(sm, fil, LOC)                                   # recorded in the slot, no home
    goes = inventory.auto_place(sm, s, storage.current())[0]
    r = fam.unload(sm, pid, "T0", False)
    assert r["moved_back"] == [{"id": s["id"], "location": goes}] and goes != "Sealed stock"


def test_return_sends_the_spool_home_and_clears_the_printer(printer, sm, fil):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 1")
    assert fam.load(sm, pid, "T0", s["id"], False)["confirmed"] is True
    r = fam.return_spool(sm, pid, s["id"])
    assert r["spool"]["location"] == "Shelf 1" and r["view"]["checked_out"] is False
    assert fake.gcode_log[-1] == "CLEAR_ACTIVE_SPOOL"
    assert loc_of(sm, s["id"]) == "Shelf 1" and prev_of(sm, s["id"]) == ""
    with pytest.raises(inventory.NotCheckedOut):
        fam.return_spool(sm, pid, s["id"])


def test_return_while_the_printer_is_off_moves_the_record_and_follow_does_not_load_it_back(moonraker, sm, fil):
    """Prove-first 5: the printer is off (nothing answers) while its spool is returned; when it comes back it still
    shows that spool in the slot, and the Hub's record stays where the return put it."""
    s = spool(sm, fil, "Voron \u2013 T0")
    sm.patch(f"spool/{s['id']}", {"extra": {**inventory.prev_extra("Shelf 5", SINCE)}})
    moonraker.set_spool(s["id"])                              # the printer shows the spool in its slot
    pid = registry.add_klipper("Voron", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))              # not started: the printer does not answer
    r = fam.return_spool(sm, pid, s["id"])
    assert r["spool"]["location"] == "Shelf 5" and moonraker.gcode_log == []
    fam.start()
    try:
        assert fam.wait_settled(pid, 8) == "unknown_model"
        assert wait_for(lambda: fam._seen.get(pid) is not None)       # the first look at the printer was made
        time.sleep(0.5)
        assert loc_of(sm, s["id"]) == "Shelf 5" and prev_of(sm, s["id"]) == ""
        moonraker.set_spool(None)                             # the printer clears the slot: the hold ends
        assert wait_for(lambda: not fam._returned.get(pid))
        moonraker.set_spool(s["id"])                          # a later tap of the same spool is followed again
        assert wait_for(lambda: loc_of(sm, s["id"]) == "Voron \u2013 T0")
    finally:
        fam.stop()


def test_return_with_a_printer_that_refuses_the_clear_still_returns(printer, sm, fil):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 1")
    assert fam.load(sm, pid, "T0", s["id"], False)["confirmed"] is True
    fake.gcode_errors["CLEAR_ACTIVE_SPOOL"] = "Klipper is busy"
    assert fam.return_spool(sm, pid, s["id"])["spool"]["location"] == "Shelf 1"


def _remembered(monkeypatch, number):
    """Recently added holds one record, older than any spool here, that saved spool `number`."""
    record = {"at": "2020-01-01T00:00:00Z", "saved": [{"spool_ids": [number]}]}
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: ["r1"])
    monkeypatch.setattr(intake_history, "_load", lambda rid: record)


def test_a_number_that_another_spool_had_is_asked_about_and_not_moved(printer, sm, fil, monkeypatch):
    fam, pid, fake = printer
    s = spool(sm, fil, "Shelf 3")
    _remembered(monkeypatch, s["id"])
    fake.set_spool(s["id"])                  # the printer still remembers the number
    assert wait_for(lambda: "CLEAR_ACTIVE_SPOOL" in fake.gcode_log)      # so nothing is charged to the new spool
    assert loc_of(sm, s["id"]) == "Shelf 3"
    asked = fam.status(pid)["reused"]
    assert len(asked) == 1 and f"spool number {s['id']}" in asked[0] and asked[0] in fam.status(pid)["notes"]
    out = fam.load(sm, pid, "T0", s["id"], False, sealed_location="Sealed stock")      # the owner says which it is
    assert out["confirmed"] and loc_of(sm, s["id"]) == LOC and "reused" not in fam.status(pid)


def test_a_reused_number_the_owner_placed_in_the_slot_stays(printer, sm, fil, monkeypatch):
    fam, pid, fake = printer
    s = spool(sm, fil, LOC)
    _remembered(monkeypatch, s["id"])
    fake.set_spool(s["id"])
    time.sleep(0.5)
    assert "CLEAR_ACTIVE_SPOOL" not in fake.gcode_log and loc_of(sm, s["id"]) == LOC
    assert "reused" not in fam.status(pid)


def _asked_while_printing(moonraker, sm, fil, monkeypatch):
    """A Happy Hare printer that prints, with a number on gate 0 that another spool had, and an old spool recorded there."""
    old = spool(sm, fil, "Voron – G0")
    new = spool(sm, fil, "Shelf 3")
    _remembered(monkeypatch, new["id"])
    moonraker.objects = json.loads((DATA / "happyhare" / "objects.json").read_text())["objects"]
    moonraker.status = json.loads((DATA / "happyhare" / "status.json").read_text())
    moonraker.status["mmu"]["gate_spool_id"] = [new["id"], -1, -1, -1]
    pid = registry.add_klipper("Voron", moonraker.host, moonraker.port).serial
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    fam.start()
    assert fam.wait_settled(pid, 8) in ("connected", "unknown_model")
    assert wait_for(lambda: fam.status(pid).get("reused"))
    return fam, pid, old, new


def _cleared(fake):
    return [line for line in fake.gcode_log if "GATE=0" in line]


def test_a_multi_tool_printer_is_not_commanded_while_printing_and_is_cleared_after(moonraker, sm, fil, monkeypatch):
    fam, pid, old, new = _asked_while_printing(moonraker, sm, fil, monkeypatch)
    try:
        moonraker.push({"print_stats": {"print_duration": 5.0}})
        time.sleep(0.5)
        assert _cleared(moonraker) == []
        moonraker.push({"print_stats": {"state": "complete"}})
        assert wait_for(lambda: _cleared(moonraker))
        moonraker.push({"mmu": {"gate_spool_id": [-1, -1, -1, -1]}})
        assert loc_of(sm, new["id"]) == "Shelf 3"
    finally:
        fam.stop()


def test_a_reused_number_placed_in_the_slot_during_the_print_is_not_cleared_after(moonraker, sm, fil, monkeypatch):
    fam, pid, old, new = _asked_while_printing(moonraker, sm, fil, monkeypatch)
    try:
        sm.patch(f"spool/{new['id']}", {"location": "Voron – G0"})         # the owner: it is that spool
        moonraker.push({"print_stats": {"state": "complete"}})
        assert wait_for(lambda: "reused" not in fam.status(pid))
        assert _cleared(moonraker) == []
    finally:
        fam.stop()


def test_a_clear_the_printer_refused_is_sent_again(printer, sm, fil, monkeypatch):
    fam, pid, fake = printer
    monkeypatch.setattr(loads, "FOLLOW_BACKOFF", (0.2, 0.2))
    s = spool(sm, fil, "Shelf 3")
    _remembered(monkeypatch, s["id"])
    fake.gcode_errors["CLEAR_ACTIVE_SPOOL"] = "Klipper is busy"
    fake.set_spool(s["id"])
    assert wait_for(lambda: "CLEAR_ACTIVE_SPOOL" in fake.gcode_log)
    time.sleep(0.3)
    assert fake.spool_id == s["id"]
    fake.gcode_errors.clear()
    fake.push({"print_stats": {"print_duration": 1.0}})
    assert wait_for(lambda: fake.spool_id is None)
    assert loc_of(sm, s["id"]) == "Shelf 3"


def test_the_clear_of_a_number_that_was_not_taken_moves_nothing(printer, sm, fil, monkeypatch):
    """The printer then shows no spool: that is the Hub's own clear, so the spool recorded in the slot stays."""
    fam, pid, fake = printer
    old = spool(sm, fil, LOC)
    new = spool(sm, fil, "Shelf 3")
    _remembered(monkeypatch, new["id"])
    fake.set_spool(new["id"])
    assert wait_for(lambda: "CLEAR_ACTIVE_SPOOL" in fake.gcode_log)
    fake.push({"print_stats": {"print_duration": 1.0}})
    time.sleep(0.5)
    assert loc_of(sm, old["id"]) == LOC and loc_of(sm, new["id"]) == "Shelf 3"
