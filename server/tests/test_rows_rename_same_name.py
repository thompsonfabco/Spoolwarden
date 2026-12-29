"""A printer renamed to the name it already has: no write, no activity entry, no "Renamed" message."""
import pytest

from spoolwarden import cli, config, event_sink, events
from spoolwarden.bridge import registry
from spoolwarden.cli import context, printer_menu
from test_api_printer_edit import SERIAL, Spools, _bambu, _client


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for key in ("etc", "state", "opt"):
        (tmp_path / key).mkdir(exist_ok=True)
        for prefix in ("FK_", "SPOOLWARDEN_"):
            monkeypatch.setenv(prefix + key.upper(), str(tmp_path / key))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setenv("SPOOLWARDEN_SETUP_RUN", str(tmp_path / "run"))
    config.save({"modules": {"server": True, "enterprise": False, "printers": True}})
    monkeypatch.setattr(registry, "_cache", None)
    log = events.EventStore(tmp_path / "state" / "events")
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink(log))
    _bambu()
    return log


def _changes(log):
    found = [log.get(i) for i in range(1, log.last_id() + 1)]     # None: a security entry, not shown without a reader
    return [e for e in found if e is not None and e["kind"] == "printer.changed"]


def _file():
    f = config.paths().state / registry.FILE
    st = f.stat()
    return f.read_bytes(), st.st_ino, st.st_mtime_ns


@pytest.mark.parametrize("caller", ["registry", "api", "command", "menu"])
def test_same_name_is_no_change(hub, caller, monkeypatch, capsys, tmp_path):
    inventory = Spools((registry._slot_prefix("Shop P1S") + "A1", "Shelf"))
    if caller == "registry":
        def rename(name):
            registry.rename(SERIAL, name, actor="cli", inventory_client=inventory)
    elif caller == "api":
        from spoolwarden import pairing
        pairing.make_cert("fkhost", [], tmp_path / "etc")
        client, _, _ = _client(inventory=inventory)

        def rename(name):
            assert client.patch(f"/api/printers/{SERIAL}", json={"name": name}).status_code == 200
    elif caller == "command":
        page = context._Hub(None)
        page.page.inventory_client = inventory
        monkeypatch.setattr(context, "_hub", lambda: page)
        monkeypatch.setattr(context, "_server_api", lambda: None)

        def rename(name):
            with event_sink.acting("cli"):
                assert cli.main(["printer", "rename", SERIAL, name]) == 0
    else:
        monkeypatch.setattr(printer_menu, "configured_client", lambda cfg: inventory)

        def rename(name):
            monkeypatch.setattr(printer_menu.common, "_ask", lambda *a: name)
            with event_sink.acting("cli"):
                printer_menu._printer_do(registry.load()[SERIAL], "r")
    rename("Annex")                     # control: a real change is written and noted once
    assert registry.load()[SERIAL].name == "Annex" and len(_changes(hub)) == 1
    before = _file()
    capsys.readouterr()
    rename("Annex")
    said = capsys.readouterr().out
    print("SAME NAME", caller, "entries", len(_changes(hub)), "file same", _file() == before, "said", repr(said))
    problems = []
    if _file() != before:
        problems.append("file written again")
    if len(_changes(hub)) != 1:
        problems.append("second activity entry")
    if "Renamed" in said:
        problems.append("says renamed")
    assert not problems, problems
