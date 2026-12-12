"""RTA-X0302: the Tag Reader's "Hub IP override" takes a dotted IPv4 address or nothing.

The reader's firmware reads the override as an IPv4 address only (`reader/lib/reader_core/src/hub_address.cpp`
`isIpv4`) and a remote value shadows the address set at USB setup (`reader/src/hub_client.cpp`), so a host name saved
on the Hub was dropped silently and the reader lost its fallback address. A save now refuses anything else, naming the
field; what the firmware takes (empty, or four numbers 0-255) is kept as before, and a value saved by an older Hub is
still read as it is."""
from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from test_remote_ota_config import _FakePage

from spoolwarden import envnames, reader_config, reader_tokens
from spoolwarden.setup_console import device_tab

TID = "r1"  # a reader id in the token store's id form


@pytest.mark.parametrize("bad", ["hub.local", "spoolwarden.example", "fe80::1", "192.168.1", "192.168.1.256",
                                 "192.168.1.20:443", "1.2.3.4.5", "192.168.1.x"])
def test_a_value_the_reader_cannot_use_is_refused_and_nothing_is_saved(tmp_path, bad):
    p = tmp_path / "reader-config.xml"
    with pytest.raises(reader_config.ReaderConfigError) as e:
        reader_config.update(TID, {"hub_ip": bad}, path=p)
    assert e.value.field == "hub_ip" and "IPv4" in str(e.value)
    assert not p.exists()
    assert reader_config.effective(TID, path=p)["hub_ip"] == ""


@pytest.mark.parametrize("good,stored", [("192.168.1.20", "192.168.1.20"), ("10.0.0.5", "10.0.0.5"),
                                         (" 192.168.1.20 ", "192.168.1.20"), ("", "")])
def test_an_ipv4_address_or_nothing_is_saved_as_before(tmp_path, good, stored):
    p = tmp_path / "reader-config.xml"
    reader_config.update(TID, {"hub_ip": good}, path=p)
    assert reader_config.effective(TID, path=p)["hub_ip"] == stored


def test_a_value_an_older_hub_saved_is_still_read(tmp_path):
    p = tmp_path / "reader-config.xml"
    p.write_text('<?xml version="1.0" encoding="utf-8"?>\n<reader-config version="1"><reader id="r1" config-version="3" '
                 'ota-now="0" reboot-now="0"><setting id="hub_ip" value="hub.local" /></reader></reader-config>',
                 encoding="utf-8")
    assert reader_config.effective(TID, path=p)["hub_ip"] == "hub.local"
    # another setting saves without touching it; clearing it is allowed
    reader_config.update(TID, {"dim_after_s": 90}, path=p)
    assert reader_config.effective(TID, path=p)["hub_ip"] == "hub.local"
    reader_config.update(TID, {"hub_ip": ""}, path=p)
    assert reader_config.effective(TID, path=p)["hub_ip"] == ""


def test_the_devices_page_gets_a_field_error(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        path = tmp_path / name
        path.mkdir()
        monkeypatch.setenv(envnames.NEW_PREFIX + name.upper(), str(path))
    tid, _ = reader_tokens.TokenStore().issue("bench")
    app = Starlette(routes=[Route(p, h, methods=[m]) for p, h, m in device_tab.routes(_FakePage())])
    with TestClient(app) as c:
        bad = c.post(f"/device/reader-{tid}/settings", json={"hub_ip": "hub.local"})
        assert bad.status_code == 400 and bad.json()["field"] == "hub_ip"
        assert "IPv4" in bad.json()["error"]
        good = c.post(f"/device/reader-{tid}/settings", json={"hub_ip": "192.168.1.20"})
        assert good.status_code == 200
        assert {s["id"]: s["value"] for s in good.json()["settings"]}["hub_ip"] == "192.168.1.20"
