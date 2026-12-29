"""After a restore no given-out id comes back, and a restore with too few locks is refused before anything is dropped."""
from __future__ import annotations

import contextlib

import pytest

from spoolwarden.enterprise.store import cluster
from spoolwarden.enterprise.store.health import summary
from spoolwarden.enterprise.store.restore import live_state, locks, steps

KEY = "a" * 64  # one inventory selection's digest
OWNER = "host=/unused dbname=spoolwarden user=sw_owner"  # never dialled: the connection is replaced


class Cursor:
    """Answers each read from a queue and keeps what was written."""

    def __init__(self, *answers):
        self.answers = list(answers)  # what the reads return, in order
        self.writes: list[tuple] = []  # the parameters of every setval and insert

    def execute(self, query, params=None):
        text = str(query)
        if "setval" in text or "INSERT INTO" in text:
            self.writes.append(tuple(params))

    def fetchone(self):
        return self.answers.pop(0)

    def fetchall(self):
        return self.answers.pop(0)


@pytest.mark.parametrize("live,expected", [
    ({("s", "t", "id"): 40}, 40),   # ids above the backup's were given out and deleted or lost
    ({("s", "t", "id"): 2}, 7),     # the backup is ahead
    ({}, 7),                        # a table the live database did not have yet
    (None, 1007),                   # the live ids could not be read
])
def test_a_sequence_goes_past_the_live_value(monkeypatch, live, expected):
    monkeypatch.setattr(steps, "_identity_values", lambda cur: [("s", "t", "id", 7)])
    cur = Cursor((5,))
    steps._sync_identity_sequences(cur, live, steps._ids_gap({"mode": "same_host", "identity_values": live}))
    assert cur.writes == [("s", "t", "id", expected)]


BUILT_IN = "bed8cf0df73383473e11ddeaac9a8637acffddc5f022889e9db4e2a81fcb254e"  # the native service's selection


@pytest.mark.parametrize("live,expected", [({BUILT_IN: 9}, 10), ({BUILT_IN: 1}, 4), (None, 1004)])
def test_a_selection_generation_goes_one_past_the_higher_value(live, expected):
    cur = Cursor((True,), [(BUILT_IN, 3), (KEY, 3)])     # KEY: another server's selection, which keeps its generation
    steps._raise_selection_generations(cur, live, steps.ID_GAP if live is None else 0)
    assert cur.writes == [(BUILT_IN, expected)]


@pytest.mark.parametrize("live,expected", [
    ({KEY: 5}, [(KEY, 5)]),                 # rotated since the backup: the old identity does not come back
    ({"c" * 64: 2}, [("c" * 64, 2)]),       # a selection only the live database has
    ({KEY: 1}, []), ({KEY: 3}, []), (None, []),
])
def test_another_inventory_keeps_the_higher_generation(live, expected):
    cur = Cursor((True,), [(KEY, 3)])
    steps._raise_selection_generations(cur, live, steps.ID_GAP if live is None else 0)
    assert cur.writes == expected


class Connection:
    """A live database that answers from a cursor."""

    def __init__(self, cur):
        self.cur = cur  # answers every read

    def cursor(self):
        return contextlib.nullcontext(self.cur)

    def rollback(self):
        pass

    def close(self):
        pass


@pytest.mark.parametrize("sequence,generation", [
    (0, 0),    # a rebuilt host: a policy is there, nothing has been given out
    (7, 3),    # a restore stopped after step 2: the loaded rows, the sequences not yet raised
])
def test_a_disaster_restore_leaves_the_gap_on_top_of_what_it_can_read(tmp_path, monkeypatch, sequence, generation):
    monkeypatch.setattr(live_state, "_file_store_last_id", lambda: 0)
    monkeypatch.setattr(live_state, "_identity_values", lambda cur: [("s", "t", "id", sequence)])
    monkeypatch.setattr(live_state, "_connect", lambda *args, **kwargs: Connection(Cursor((True,), [(KEY, generation)])))
    path = tmp_path / "live.xml"
    live_state._write_disaster_live_state(path, OWNER)
    read = live_state._read_live_state(path)
    assert read["identity_values"] == {("s", "t", "id"): sequence}
    assert read["selection_generations"] == {KEY: generation}
    assert steps._ids_gap(read) == steps.ID_GAP and "1000" in steps._ids_gap_text(read)


def test_the_second_reading_keeps_the_higher_values(tmp_path, monkeypatch):
    monkeypatch.setattr(live_state, "_file_store_last_id", lambda: 0)
    values = {"last": 40}  # what the database answers at each reading
    monkeypatch.setattr(live_state, "_identity_values", lambda cur: [("s", "t", "id", values["last"])])
    path = tmp_path / "live.xml"
    monkeypatch.setattr(live_state, "_connect", lambda *args, **kwargs: Connection(Cursor((True,), [(KEY, 9)])))
    live_state._write_disaster_live_state(path, OWNER)
    values["last"] = 41
    locked = [(None,)] * len(steps._IDENTITY_COLUMNS) + [(None,)]  # no table to lock in this stand-in
    live_state._raise_saved_ids(Cursor(*locked, (True,), [(KEY, 8)]), path)
    read = live_state._read_live_state(path)
    assert read["identity_values"] == {("s", "t", "id"): 41} and read["selection_generations"] == {KEY: 9}


def test_too_few_locks_are_refused_with_the_value_and_what_to_do():
    assert locks.refusal((256, 16)) == "" and locks.refusal(None) == ""
    why = locks.refusal((64, 16))
    assert "64" in why and "256" in why and "postgresql@16-spoolwarden" in why


def test_the_start_of_a_restore_refuses(monkeypatch):
    monkeypatch.setattr(steps, "destination_refusal", lambda **kwargs: "")
    monkeypatch.setattr(steps, "lock_refusal", lambda **kwargs: "too few locks")
    with pytest.raises(steps.DestinationRefused, match="too few locks"):
        steps._require_destination(OWNER)


def test_the_database_check_shows_a_note_for_a_low_limit():
    assert not summary._locks_low({"lock_limit": (256, 16)}) and not summary._locks_low({"lock_limit": None})
    row = summary._build_locks_low({"lock_limit": (64, 16)})
    assert row["state"] == "warn" and "64" in row["text"] and row["key"] == summary.LOCKS_LOW_KEY


@pytest.mark.parametrize("old_line", ["", "max_locks_per_transaction = 64\n"])
def test_the_lock_limit_alone_waits_for_the_next_restart(tmp_path, old_line):
    root = tmp_path / "root"  # stands for the file system's root
    cluster._apply_managed_config(16, root=root, initial=True, emit_drift=False)
    conf = cluster.cluster_etc_dir(16, root=root) / "conf.d" / "50-spoolwarden.conf"
    current = conf.read_bytes()
    conf.write_bytes(current.replace(b"max_locks_per_transaction = 256\n", old_line.encode()))
    calls: list = []  # the commands run
    cluster.reapply_config(major=16, root=root, run=lambda cmd, **kwargs: calls.append(cmd), emit_drift=False)
    assert conf.read_bytes() == current and calls == []


def test_an_external_database_is_told_to_ask_its_administrator(monkeypatch):
    from types import SimpleNamespace

    from spoolwarden.enterprise.store import conninfo
    from spoolwarden.enterprise.store.restore import locks

    monkeypatch.setattr(conninfo, "load_config", lambda: SimpleNamespace(mode="remote"))
    assert "administrator" in locks.advice(17)


def test_a_refusal_of_a_device_command_is_said_not_crashed(monkeypatch):
    from types import SimpleNamespace

    import pytest

    from spoolwarden.cli import context
    from spoolwarden.setup_console import device_tab
    from spoolwarden.setup_page import Refused
    from spoolwarden.web.slots import SlotError

    async def refuse(request, body):
        raise Refused(409, "this device has no settings")

    monkeypatch.setattr(context, "_hub", lambda: SimpleNamespace(page=None))
    monkeypatch.setattr(device_tab, "routes", lambda page: [("/x", refuse, "GET")])
    with pytest.raises(SlotError) as refused:
        context._page_call()("GET", "x")
    assert (refused.value.http, refused.value.code) == (409, "refused")
