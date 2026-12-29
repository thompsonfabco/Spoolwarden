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


@pytest.mark.parametrize("store", ["C17", "C18"])
def test_device_guard_refusal_preserves_other_status_rows(phones, capsys, monkeypatch, store):
    from spoolwarden import datastore_mode as dm

    guard = dm.guard_store

    def check(code, *args, **kwargs):
        if code == store:
            raise dm.DatastoreRefused("sealed_source", "/private/reader-secret")
        return guard(code, *args, **kwargs)

    monkeypatch.setattr(dm, "guard_store", check)
    monkeypatch.setattr(device_tab, "rows", lambda: pytest.fail("read after refusal"))
    with pytest.raises(dm.DatastoreRefused, match=".+"):
        status.device_warning(paired=True)
    rc, out, err = run(capsys, ["status", "--json"])
    assert rc == 1
    rows = doc(out)["rows"]
    row, = (r for r in rows if r["key"] == "devices.out-of-date")
    assert row["group"] == "Devices" and row["state"] == status.FAIL
    assert "sealed_source" in row["text"] and row["fix"] == dm.ACTIONS["sealed_source"]
    assert any(r["key"] == "hub.display-name" for r in rows)
    assert any(r["key"] == "label-reader.reads-today" for r in rows)
    assert "reader-secret" not in out + err and "WorkshopPhone" not in out
    rc, out, err = run(capsys, ["status"])
    assert rc == 1 and "sealed_source" in out
    assert "reader-secret" not in out + err and "WorkshopPhone" not in out


def test_ordinary_device_error_remains_optional(phones, monkeypatch):
    def unavailable():
        raise OSError("unavailable")

    monkeypatch.setattr(device_tab, "rows", unavailable)
    assert status._outdated_devices() == 0
    assert status.device_warning(paired=True, readers=True) is None
