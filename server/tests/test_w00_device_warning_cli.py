"""Device status identifies outdated hardware only for an authorized human reader."""

import pytest
from test_cli_json_quiet import doc, kit, run  # noqa: F401

from spoolwarden import address_texts, status
from spoolwarden.cli import context
from spoolwarden.setup_console import device_tab


@pytest.fixture
def phones(monkeypatch):
    paired = [
        {"id": "a", "name": "WorkshopPhone", "kind": "phone", "version": "1.2.3"},
        {"id": "b", "name": "CurrentPhone", "kind": "phone", "version": "2.0.0"},
        {"id": "c", "name": "UnknownPhone", "kind": "phone"},
    ]
    monkeypatch.setattr(device_tab, "_pairings", lambda: paired)
    monkeypatch.setattr(device_tab, "_readers", lambda: [])
    monkeypatch.setattr(device_tab, "_phone_offer", lambda: "2.0.0")
    monkeypatch.setattr(device_tab, "_reader_offer", lambda: None)
    return paired


def test_human_status_names_only_the_outdated_phone(phones, capsys):
    rc, out, _ = run(capsys, ["status"])
    assert rc == 1
    assert "WorkshopPhone" in out
    assert "CurrentPhone" not in out and "UnknownPhone" not in out


def test_json_and_unprivileged_status_keep_count_only(phones, capsys, monkeypatch):
    rc, out, err = run(capsys, ["status", "--json"])
    assert rc == 1
    expected = address_texts.say("check_devices_out_of_date", count=1)
    row, = (r for r in doc(out)["rows"] if r["key"] == "devices.out-of-date")
    assert set(row) == {"state", "text", "fix", "action", "group", "key"}
    assert row["text"] == expected
    assert row["fix"] == address_texts.say("check_devices_out_of_date_fix")
    assert all(d["name"] not in out + err for d in phones)
    monkeypatch.setattr(context, "_is_root", lambda: False)
    rc, out, err = run(capsys, ["status"])
    assert rc == 1 and expected in out
    assert all(d["name"] not in out + err for d in phones)


def test_human_status_does_not_add_a_missing_check(phones, capsys, monkeypatch):
    monkeypatch.setattr(status, "rows", lambda **kw: iter([status.Row(status.OK, "fine", group="Hub")]))
    rc, out, _ = run(capsys, ["status"])
    assert rc == 0
    assert "WorkshopPhone" not in out
