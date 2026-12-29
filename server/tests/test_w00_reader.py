"""Reader configuration, setup retries and update availability on a clean Hub."""
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import cli, local_intake_install, reader_api, reader_config, reader_flash, reader_setup, reader_tokens
from spoolwarden.cli import reader_usb
from spoolwarden.setup_console import device_tab
from test_reader_flash import BUILD, _answers, _args, _run
from test_remote_ota_config import _FakePage, reader_env  # noqa: F401


def test_unrelated_hub_refresh_preserves_reader_buzzer_polarity(reader_env, monkeypatch):
    tid, token = reader_tokens.TokenStore().issue("bench")
    reader = reader_api.Reader(SimpleNamespace(kit_bridge=lambda: None), None,
                               queue=reader_api.LoadQueue(start_thread=False))
    monkeypatch.setattr(reader, "_hand_over", lambda: None)
    reader_config.update(tid, {"dim_after_s": 90})
    with TestClient(Starlette(routes=reader.routes()), client=("127.0.0.1", 50000)) as client:
        def refresh():
            response = client.get("/reader/config", headers={"X-Auth-Token": token})
            assert response.status_code == 200
            return response.json()

        body = refresh()
        assert body["dim_after_s"] == 90
        # Firmware starts from the stored board polarity and overlays only an explicit boolean.
        assert not isinstance(body.get("buzzer_low"), bool)
        for active_low in (True, False):
            listed = reader_config.update(tid, {"buzzer_low": active_low})
            assert refresh()["buzzer_low"] is active_low
            assert "volume" not in next(s["label"] for s in listed if s["id"] == "buzzer_low").lower()


@pytest.mark.parametrize("wifi,server", [("fail", "-"), ("ok", "fail"), ("ok", "-")])
def test_reader_setup_respects_terminal_wifi_failure_and_hub_retry_budget(reader_env, monkeypatch, wifi, server):
    monkeypatch.setattr(reader_flash, "bundled_image", lambda: (reader_env / "reader.bin", BUILD))
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(reader_setup, "find_readers", lambda: [reader_setup.Reader("/dev/ttyACM0", None, "USB JTAG")])
    monkeypatch.setattr(reader_usb, "_answers_as_panel", lambda port: False)
    settings = {}
    reports = []

    class Board:
        def send_settings(self, data):
            settings.update(data)

        def hello(self, wait, done=lambda h: True):
            if not settings:
                return reader_flash.Hello(BUILD, False, "-", "-")
            for state in ((wifi, server), ("ok", "ok")):
                if reports and wait < 70:
                    return None  # The last firmware reach attempt has not finished yet.
                reports.append(state)
                answer = reader_flash.Hello(BUILD, True, *state)
                terminal = done(answer)
                if state[0] == "fail":
                    assert terminal, "a definite Wi-Fi failure must stop polling immediately"
                if terminal:
                    return answer
            return None

    monkeypatch.setattr(reader_flash, "Device", lambda port: Board())
    run, _ = _run()
    result = reader_usb._reader_setup_usb(_args(ssid="Home", buzzer="low"), _answers(),
                                          _answers("wifi-pass", "wifi-pass"), run=run)
    if wifi == "fail":
        assert result == 1
        assert reports == [("fail", "-")]
        assert reader_tokens.TokenStore().identify(settings["token"]) is None
        return
    assert reader_tokens.TokenStore().identify(settings["token"]) is not None
    assert reports == [(wifi, server), ("ok", "ok")]
    assert result == 0


@pytest.mark.parametrize("manifest_only", [False, True])
def test_no_reader_update_without_deliverable_firmware(reader_env, monkeypatch, manifest_only):
    tid, _ = reader_tokens.TokenStore().issue("bench")
    reader_tokens.record_seen([{"id": tid, "build": 77, "seen_at": "2026-11-25T10:00:00+00:00"}])
    if manifest_only:
        folder = reader_env / "state" / "reader-fw"
        folder.mkdir()
        (folder / "manifest.json").write_text('{"build":80}', encoding="utf-8")
    monkeypatch.setattr(device_tab, "_pairings", lambda: [])
    monkeypatch.setattr(device_tab.station_client, "station_reach", lambda devs, url: {})
    routes = [Route(path, handler, methods=[method]) for path, handler, method in device_tab.routes(_FakePage())]
    with TestClient(Starlette(routes=routes)) as client:
        url = f"/device/reader-{tid}"
        detail = client.get(url)
        assert detail.status_code == 200
        assert detail.json()["ota_capable"] is False
        assert detail.json()["offered_build"] is None
        assert client.post(url + "/ota", json={}).status_code in (400, 409)
        assert reader_config.pending(tid)["ota_now"] is False


@pytest.mark.parametrize("document", [
    '<!DOCTYPE c [<!ENTITY note "inert">]><c token="replacement"/>',
    '<!DOCTYPE c [<!ENTITY % stub SYSTEM "urn:example:inert">%stub;]><c token="replacement"/>',
    '<!DOCTYPE c [<!ENTITY note "x">]><c token="&note;&note;"/>',
])
def test_reader_config_rejects_entity_declaration_without_replacing_token(tmp_path, monkeypatch, document):
    monkeypatch.setenv("SPOOLWARDEN_LOCAL_INTAKE_STATE_DIR", str(tmp_path))
    saved = []
    monkeypatch.setattr(local_intake_install.local_reader, "write_token", saved.append)
    path = tmp_path / "service_config.xml"
    path.write_text('<c token="original"/>', encoding="utf-8")
    local_intake_install._sync_reader_token()
    assert saved == ["original"]
    # No file or network target. The internal replacement would be only two characters.
    path.write_text(document, encoding="utf-8")
    local_intake_install._sync_reader_token()
    assert saved == ["original"]
