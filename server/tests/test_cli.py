import copy
import io
import json
import os
import re
import sys

import pytest

from spoolwarden import cli, config, modules, pairing
from conftest import old_rows


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "bk"))
    monkeypatch.setenv("FK_OPT", str(tmp_path / "opt"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    (tmp_path / "etc").mkdir()
    (tmp_path / "state").mkdir()
    return tmp_path


def _cert():
    config.paths().etc.mkdir(parents=True, exist_ok=True)
    return pairing.make_cert("fk-test", ["127.0.0.1"], config.paths().etc)


def test_status_reports_the_inventory_service_down(capsys, monkeypatch):
    cfg = config.load()
    monkeypatch.setattr("spoolwarden.inventory_backends.NATIVE_URL", "http://127.0.0.1:1")    # the built-in inventory's address, with nothing listening
    cfg.update(inventory_backend="native", spoolman_url="http://127.0.0.1:1")
    config.save(cfg)
    assert cli.main(["status"]) == 1
    out = capsys.readouterr().out
    assert "needs a look" in out
    assert "inventory service not answering" in out and "sudo systemctl start" in out


def test_status_all_ok(capsys, spoolman_url):
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=spoolman_url)   # the fake answers as the built-in inventory (conftest.spoolman_url)
    config.save(cfg)
    fp = _cert()
    (config.paths().etc / "anthropic_key").write_text("sk-ant-secret", encoding="utf-8")
    pairing.issue("x")

    class Models:
        def list(self):
            return []

    class Client:
        models = Models()

    seen = {}

    def factory(key):
        seen["key"] = key
        return Client()

    assert cli.main(["status"], client_factory=factory) == 0
    out = capsys.readouterr().out
    assert "needs a look" not in out
    assert " ".join(fp[i:i + 4] for i in range(0, len(fp), 4)) in " ".join(out.split())
    assert "sk-ant-secret" not in out
    assert seen["key"] == "sk-ant-secret"
    assert "reads used today: 0" in out


def test_status_rejected_key(capsys, spoolman_url):
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=spoolman_url)   # the fake answers as the built-in inventory (conftest.spoolman_url)
    config.save(cfg)
    _cert()
    (config.paths().etc / "anthropic_key").write_text("sk-bad", encoding="utf-8")

    def factory(key):
        raise RuntimeError("401 invalid x-api-key")

    assert cli.main(["status"], client_factory=factory) == 1
    out = capsys.readouterr().out
    assert "needs a look" in out and "sk-bad" not in out


def test_status_counts_reads_today(capsys, spoolman_url):
    import time
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=spoolman_url)   # the fake answers as the built-in inventory (conftest.spoolman_url)
    config.save(cfg)
    now = time.time()
    (config.paths().state / "reads.json").write_text(json.dumps([now - 10, now - 20, now - 90000]))
    cli.main(["status"])
    assert "reads used today: 2" in capsys.readouterr().out


def test_pair_prints_code(capsys):
    _cert()
    assert cli.main(["pair", "--no-wait"]) == 0
    out = capsys.readouterr().out
    pend = pairing._read("pending.json")
    assert f"Pairing code: {pend[0]['code'][:3]} {pend[0]['code'][3:]}" in out
    assert "fkit://pair?" in out or "█" in out or "▀" in out


def test_pair_without_cert_fails(capsys):
    assert cli.main(["pair"]) == 1
    assert "certificate" in capsys.readouterr().err


def test_unpair_lists_and_revokes(capsys):
    _cert()
    p = pairing.issue("pixel")
    pairing.redeem_code(p.code)
    dev = pairing.devices()[0]
    assert cli.main(["unpair"]) == 0
    assert dev["id"] in capsys.readouterr().out
    assert cli.main(["unpair", dev["id"], "--yes"]) == 0
    assert pairing.devices() == []
    assert cli.main(["unpair", "nope"]) == 2


def _menu(monkeypatch, script, *flags):
    """`config --numbered` with `script` as the typed lines."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(script))
    return cli.main(["config", "--numbered", *flags])


def test_config_menu_server_name_and_model(monkeypatch):
    # 2 General: 1 display name; 5 Label Reader (Cloud only: 1 engine note, 2 key, 3 model, 4 reads)
    assert _menu(monkeypatch, "2\n1\nmy-kit\nq\n5\n3\nclaude-x\n4\n30\nq\ns\nq\n") == 0
    cfg = config.load()
    assert cfg["server_name"] == "my-kit"
    assert cfg["model"] == "claude-x"
    assert cfg["reads_per_day"] == 30


def test_key_never_printed(monkeypatch, capsys, secret_terminal):
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "sk-ant-TOPSECRET")
    assert _menu(monkeypatch, "5\n2\nq\ns\nq\n") == 0               # 2 = Anthropic API key
    cap = capsys.readouterr()
    assert "sk-ant-TOPSECRET" not in cap.out + cap.err
    assert (config.paths().etc / "anthropic_key").read_text().strip() == "sk-ant-TOPSECRET"


def test_cert_creates_once_and_never_regenerates(capsys):
    assert cli.main(["cert"]) == 0
    first = capsys.readouterr().out
    pem = (config.paths().etc / "cert.pem").read_bytes()
    assert first.startswith("Made a new certificate.\nTag Readers set up for this Hub must be set up again.\nFingerprint:\n")
    assert "".join(first.split("Fingerprint:")[1].split()) == pairing.fingerprint(pem)
    assert cli.main(["certificate"]) == 0
    assert (config.paths().etc / "cert.pem").read_bytes() == pem
    second = capsys.readouterr().out
    assert second.startswith("Certificate present.\n")
    assert second.split("Fingerprint:")[1] == first.split("Fingerprint:")[1]            # the same fingerprint; the Tag Reader line is for a new one


def test_cert_force_not_offered():
    with pytest.raises(SystemExit):
        cli.main(["cert", "--force"])


def test_ensure_fields(capsys, spoolman_url):
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=spoolman_url)   # the fake answers as the built-in inventory (conftest.spoolman_url)
    config.save(cfg)
    assert cli.main(["ensure-fields"]) == 0
    assert "nfc_id" in capsys.readouterr().out
    assert cli.main(["ensure-fields"]) == 0


def test_ensure_fields_unreachable(capsys, monkeypatch):
    cfg = config.load()
    monkeypatch.setattr("spoolwarden.inventory_backends.NATIVE_URL", "http://127.0.0.1:1")    # the built-in inventory's address, with nothing listening
    cfg.update(inventory_backend="native", spoolman_url="http://127.0.0.1:1")
    config.save(cfg)
    assert cli.main(["ensure-fields"]) == 1


def test_cert_uses_hostname_not_display_name(monkeypatch):
    from cryptography import x509
    cfg = config.load()
    cfg["server_name"] = "Kit's Küche"
    config.save(cfg)
    import socket as _sock
    monkeypatch.setattr(_sock, "gethostname", lambda: "fkbox")
    monkeypatch.setattr(pairing, "_candidate_ips", lambda: ["169.254.7.7", "192.168.1.20", "127.0.0.1"])
    assert cli.main(["cert"]) == 0
    cert = x509.load_pem_x509_certificate((config.paths().etc / "cert.pem").read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert cert.subject.rfc4514_string() == "CN=fkbox"
    assert set(san.get_values_for_type(x509.DNSName)) == {"fkbox", "fkbox.local", "localhost"}
    assert [str(a) for a in san.get_values_for_type(x509.IPAddress)] == ["192.168.1.20"]


class _Active:
    stdout = "active\n"


def _systemd_on(monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD")
    import subprocess as _subp
    monkeypatch.setattr(_subp, "run", lambda *a, **kw: _Active())


def test_status_api_not_answering_fails(capsys, monkeypatch):
    from conftest import free_port
    _systemd_on(monkeypatch)
    cfg = config.load()
    cfg["port"] = free_port()
    config.save(cfg)
    assert cli.main(["status"]) == 1
    out = old_rows(capsys.readouterr().out)
    assert f"FAIL Spoolwarden API not answering at https://127.0.0.1:{cfg['port']}/api/info" in out
    assert "     fix: sudo journalctl -u filament-kit -n 50" in out


def test_status_api_answering_ok(capsys, monkeypatch):
    _systemd_on(monkeypatch)
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import urllib.request as _ureq
    real_urlopen = _ureq.urlopen

    def urlopen(url, timeout=None, context=None):
        if not isinstance(url, str):  # Spoolman's own requests
            return real_urlopen(url, timeout=timeout)
        seen.update(url=url, timeout=timeout, verify=context.verify_mode)
        return Resp()

    import urllib.request as _ureq
    monkeypatch.setattr(_ureq, "urlopen", urlopen)
    cli.main(["status"])
    out = old_rows(capsys.readouterr().out)
    assert "OK   Spoolwarden API answering at https://127.0.0.1:8710/api/info" in out
    import ssl
    assert seen == {"url": "https://127.0.0.1:8710/api/info", "timeout": 5, "verify": ssl.CERT_NONE}


def test_cert_short_hostname_keeps_full_name_as_san(monkeypatch):
    from cryptography import x509
    import socket as _sock
    monkeypatch.setattr(_sock, "gethostname", lambda: "fkbox.lan.example")
    monkeypatch.setattr(pairing, "_candidate_ips", lambda: [])
    assert cli.main(["cert"]) == 0
    cert = x509.load_pem_x509_certificate((config.paths().etc / "cert.pem").read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert cert.subject.rfc4514_string() == "CN=fkbox"
    assert set(san.get_values_for_type(x509.DNSName)) == {"fkbox", "fkbox.local", "localhost", "fkbox.lan.example"}


def test_status_api_bad_http_answer_fails(capsys, monkeypatch):
    import http.client
    _systemd_on(monkeypatch)
    import urllib.request as _ureq
    real_urlopen = _ureq.urlopen

    def urlopen(url, timeout=None, context=None):
        if not isinstance(url, str):
            return real_urlopen(url, timeout=timeout)
        raise http.client.BadStatusLine("garbage")

    import urllib.request as _ureq
    monkeypatch.setattr(_ureq, "urlopen", urlopen)
    assert cli.main(["status"]) == 1
    raw = capsys.readouterr().out
    out = " ".join(raw.split())
    assert "needs a look Spoolwarden API not answering" in out
    assert any("sudo journalctl -u filament-kit -n 50" in x for x in raw.splitlines()), raw     # the command: one line


def test_status_api_check_skipped_without_systemd(capsys):
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "api/info" not in out and f"display name: {config.load()['server_name']}" in out


# ---------- printers menu ----------

def _printers_session(monkeypatch, lines, code="ACCESS1234"):
    monkeypatch.setattr("spoolwarden.secret_input._isatty", lambda s: s is sys.stdin)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": code)
    return _menu(monkeypatch, lines)


ADD = "a\nb\n"           # the Printers screen's add, a Bambu Lab printer


def test_printers_add_rename_remove(capsys, monkeypatch, fake_inventory):
    from spoolwarden.bridge import registry
    cfg = config.load()
    modules.native_settings(cfg)
    assert cfg["inventory_url"] == fake_inventory
    config.save(cfg)
    # 11 Printers; a add, b Bambu: address, (Access Code), name, serial, model
    assert _printers_session(monkeypatch, "11\n" + ADD + "10.0.0.5\nOffice\nSER1\n\nq\nq\n") == 0
    p = registry.load()["SER1"]
    assert (p.name, p.ip, p.access_code, p.configured) == ("Office", "10.0.0.5", "ACCESS1234", True)
    out = capsys.readouterr().out
    assert "ACCESS1234" not in out and "Added Office." in out

    assert _printers_session(monkeypatch, "11\n1\nr\nShed\nq\nq\nq\n") == 0
    assert "Renamed Office to Shed." in capsys.readouterr().out
    assert registry.load()["SER1"].name == "Shed"
    assert registry.load()["SER1"].access_code == "ACCESS1234"

    assert _printers_session(monkeypatch, "11\n1\nf\n\nq\nq\nq\n") == 0      # a bare Enter is a no
    assert "SER1" in registry.load()
    assert "Nothing changed." in capsys.readouterr().out
    assert _printers_session(monkeypatch, "11\n1\nf\ny\nq\nq\n") == 0        # forgotten: back on the list
    assert registry.load() == {}
    out = capsys.readouterr().out
    assert "Forgot Shed." in out and "ACCESS1234" not in out


def test_printers_add_under_a_taken_name_gets_a_free_one(capsys, monkeypatch):
    from spoolwarden.bridge import registry
    assert _printers_session(monkeypatch, "11\n" + ADD + "10.0.0.5\nOffice\nSER1\n\nq\nq\n") == 0
    assert _printers_session(monkeypatch, "11\n" + ADD + "10.0.0.6\nOffice\nSER2\n\nq\nq\n") == 0
    assert _printers_session(monkeypatch, "11\n" + ADD + "10.0.0.5\nOffice\nSER1\n\nq\nq\n") == 0   # SER1 again
    got = registry.load()
    assert (got["SER1"].name, got["SER2"].name) == ("Office", "Office 2")
    assert "Added Office 2." in capsys.readouterr().out


def test_printers_list_shows_detected_without_code(capsys, monkeypatch):
    from spoolwarden.bridge import registry
    registry.detected("DET1", "10.0.0.9", "C11", "Found one")
    registry.upsert(registry.Printer("CFG1", "Mine", "O1D", "10.0.0.2", "SECRETCODE", True))
    assert _printers_session(monkeypatch, "11\nq\nq\n") == 0
    out = capsys.readouterr().out
    assert "Found one" in out and "Mine" in out and "SECRETCODE" not in out
    assert "found, not added" in out and "1 set up - 1 found" in out


def test_printers_add_rejects_blank_fields(capsys, monkeypatch):
    from spoolwarden.bridge import registry
    assert _printers_session(monkeypatch, "11\n" + ADD + "\n\n10.0.0.5\n\n\nq\nq\n") == 0
    assert registry.load() == {}
    assert "an address is needed" in capsys.readouterr().err


def test_config_menu_lists_printers_entry(capsys, monkeypatch):
    assert _menu(monkeypatch, "q\n") == 0
    out = capsys.readouterr().out
    assert "11  Printers" in out and "12  Features" in out


def test_printers_bad_number_is_an_error_and_asks_again(capsys, monkeypatch):
    from spoolwarden.bridge import registry
    registry.upsert(registry.Printer("S1", "A", configured=True))
    assert _printers_session(monkeypatch, "11\n9\n0\nq\nq\n") == 0
    assert capsys.readouterr().err.count('is not a number or letter on this screen.') == 2
    assert "S1" in registry.load()


def test_printers_corrupt_file_reports_error_and_keeps_it(capsys, monkeypatch, env):
    f = env / "state" / "printers.json"
    f.write_text("garbage")
    assert _printers_session(monkeypatch, "11\n" + ADD + "10.0.0.5\nOffice\nSER1\n\nq\nq\n") == 0
    assert "unreadable" in capsys.readouterr().err
    assert f.read_text() == "garbage"


# ---------- final review ----------

def test_printers_add_rejects_bad_serial(capsys, monkeypatch):
    from spoolwarden.bridge import registry
    assert _printers_session(monkeypatch, "11\n" + ADD + "10.0.0.5\nOffice\nbad serial!\n\nq\nq\n") == 0
    assert registry.load() == {}
    assert "serial" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("code", ["1234-5678", "x" * 33, "côde12"])
def test_printers_add_rejects_bad_access_code(capsys, monkeypatch, code):
    from spoolwarden.bridge import registry
    assert _printers_session(monkeypatch, "11\n" + ADD + "10.0.0.5\nOffice\nSER1\n\nq\nq\n", code=code) == 0
    assert registry.load() == {}
    cap = capsys.readouterr()
    assert "Access Code" in cap.err and code not in cap.out + cap.err


def test_printers_add_records_the_model_for_the_camera(capsys, monkeypatch):
    # A printer added by hand never announces itself, so its model (which picks the camera kind) is asked for.
    from spoolwarden.bridge import models, registry
    assert _printers_session(monkeypatch, "11\n" + ADD + "10.0.0.6\nWorkshop\nSER2\nH2D\nq\nq\n") == 0
    p = registry.load()["SER2"]
    assert p.model == "H2D" and models.camera_kind(p.model) == "hls"


def test_pair_prints_grouped_certificate_fingerprint(capsys):
    _cert()
    fp = pairing.fingerprint((config.paths().etc / "cert.pem").read_bytes())
    assert cli.main(["pair", "--no-wait"]) == 0
    out = capsys.readouterr().out
    groups = [fp[i:i + 4] for i in range(0, len(fp), 4)]
    assert 'Certificate fingerprint, all on the phone ("It matches" / "It does not match"):' in out
    assert "  " + " ".join(groups[:8]) in out.splitlines() and "  " + " ".join(groups[8:]) in out.splitlines()
    assert len(groups) == 16


# ---------- Task 7b: profiles, pair --pc, status lines ----------

import time  # noqa: E402

from spoolwarden import library as library_mod  # noqa: E402
from spoolwarden.profiles import builds, lines as lines_mod  # noqa: E402


def _ensure_saved(vendor, product, material, *, bambu_parent, library, store):
    with lines_mod.transaction() as ls:
        return lines_mod.ensure(ls, vendor, product, material, bambu_parent=bambu_parent, library=library,
                                store=store, used_fids=set())


def _spoolman_cfg(url):
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=url)   # the fake answers as the built-in inventory (conftest.spoolman_url)
    config.save(cfg)


def test_profiles_build_waiting_exits_0_with_message(capsys, spoolman_url):
    _spoolman_cfg(spoolman_url)
    assert cli.main(["profiles", "build"]) == 0
    out = capsys.readouterr()
    assert "install and pair the PC sync" in " ".join(out.out.split())
    assert "Fix: sudo spoolwarden pair --slicer-sync" in out.out
    assert "FAIL" not in out.out and "failed" not in out.out and out.err == ""


def test_profiles_build_ok_prints_stamp(capsys, monkeypatch, spoolman_url):
    _spoolman_cfg(spoolman_url)
    seen = {}

    def run_build(sm):
        seen["sm"] = sm
        return {"stamp": "20261102-080100", "ok": True, "error": None, "problems": ["a: no parent"]}

    monkeypatch.setattr(builds, "run_build", run_build)
    monkeypatch.setattr(builds, "current", lambda: {"stamp": "20261102-080100", "presets": 12, "problems": 1})
    assert cli.main(["profiles", "build"]) == 0
    out = capsys.readouterr().out
    assert "done          Presets built: 12. Problems: 1:" in out
    assert "needs a look  a: no parent" in out
    assert seen["sm"] is not None


def test_profiles_build_failed_exits_1(capsys, monkeypatch, spoolman_url):
    _spoolman_cfg(spoolman_url)
    monkeypatch.setattr(builds, "run_build", lambda sm: {"stamp": None, "ok": False, "error": "ValueError: boom",
                                                        "problems": []})
    assert cli.main(["profiles", "build"]) == 1
    assert "ValueError: boom" in capsys.readouterr().err


def test_pair_pc_prints_link_not_qr(capsys, monkeypatch):
    _cert()

    def no_qr(link):
        raise AssertionError("pair --pc must not make a QR code")

    from spoolwarden import qr as _qr
    monkeypatch.setattr(_qr, "text", no_qr)
    assert cli.main(["pair", "--pc", "--no-wait"]) == 0
    out = capsys.readouterr().out
    rows = out.splitlines()
    i = rows.index("Paste this link into the Slicer Sync when it asks:")
    assert rows[i + 1].startswith("fkit://pair?")
    fp = pairing.fingerprint((config.paths().etc / "cert.pem").read_bytes())
    assert "  " + " ".join(fp[j:j + 4] for j in range(0, 32, 4)) in rows
    pend = pairing._read("pending.json")
    assert f"Pairing code: {pend[0]['code'][:3]} {pend[0]['code'][3:]}" in out
    pairing.redeem_code(pend[0]["code"])
    assert [d["name"] for d in pairing.devices()] == ["pc"]


def test_pair_qr_has_four_module_quiet_zone(capsys, monkeypatch):
    _cert()
    monkeypatch.setenv("PATH", "")      # no qrencode: the Hub draws the code itself
    assert cli.main(["pair", "--no-wait"]) == 0
    rows = [re.sub(r"\x1b\[[0-9;]*m", "", ln) for ln in capsys.readouterr().out.splitlines()
            if ln.startswith("\x1b[30;47m")]
    assert rows and rows[0].strip() == "" and rows[1].strip() == ""     # 4 blank module rows = 2 character rows
    assert all(r[:4].strip() == "" and r[-4:].strip() == "" for r in rows)


def _ok_client(key):
    class Models:
        def list(self):
            return []

    class Client:
        models = Models()
    return Client()


def _status_setup(spoolman_url):
    _spoolman_cfg(spoolman_url)
    _cert()
    (config.paths().etc / "anthropic_key").write_text("sk-ant-secret", encoding="utf-8")


def _status_lines(capsys) -> list:
    return old_rows(capsys.readouterr().out)


def test_status_fresh_install_profiles_lines_no_fail(capsys, spoolman_url, no_library):
    _status_setup(spoolman_url)
    assert cli.main(["status"], client_factory=_ok_client) == 0
    out = _status_lines(capsys)
    assert not any(ln.startswith("FAIL") for ln in out)
    assert "--   Filament Catalog not downloaded (spoolwarden catalog update), 0 local additions" in out
    assert "--   Slicer presets: no build yet (waiting for Slicer Sync)" in out
    assert "--   Slicer Sync: not set up (see README: Pair your PC)" in out


def test_status_after_waiting_build_no_fail(capsys, spoolman_url):
    _status_setup(spoolman_url)
    assert cli.main(["profiles", "build"]) == 0
    capsys.readouterr()
    assert cli.main(["status"], client_factory=_ok_client) == 0
    out = _status_lines(capsys)
    assert not any(ln.startswith("FAIL") for ln in out)
    assert "--   Slicer presets: no build yet (waiting for Slicer Sync)" in out


def _fake_profiles(monkeypatch, **st):
    base = {"lines": 3, "presets": 0, "orca_presets": None, "build": None, "last_attempt": None, "installed": None,
            "pc": None, "stale": [], "orca_stale": [], "problems": [], "updates": {}}
    base.update(st)
    monkeypatch.setattr(builds, "status", lambda: copy.deepcopy(base))      # a fresh one each time, as the real one is


def _fake_library(monkeypatch, source="bundled", local=2, last_check=None, at=None):
    monkeypatch.setattr(library_mod, "status", lambda: {"version": 7, "source": source, "local": local,
                                                        "url": "x", "last_check": last_check})
    monkeypatch.setattr(library_mod, "_pointer", lambda name: {"dir": "7-x", "version": 7, "at": at}
                        if name == "current.json" and at else None)


def test_status_good_build_and_pc_sync(capsys, monkeypatch, spoolman_url):
    _status_setup(spoolman_url)
    up = time.mktime((2026, 11, 2, 8, 1, 0, 0, 0, -1))
    _fake_profiles(monkeypatch, presets=12,
                   build={"stamp": "20261102-080100", "live_hash": "h", "created": up, "presets": 12, "problems": 2},
                   last_attempt={"at": up, "ok": True, "error": None},
                   installed={"stamp": "20261102-080100", "at": up}, pc={"device_id": "d1", "last_upload": up})
    _fake_library(monkeypatch, source="updated", at=up)
    assert cli.main(["status"], client_factory=_ok_client) == 0
    out = _status_lines(capsys)
    assert "--   Filament Catalog version 7 (updated 2026-11-02), 2 local additions" in out
    assert "OK   Slicer presets: build 20261102-080100, 12 Slicer presets for 3 lines (2 problems)" in out
    assert "--   Slicer Sync: last upload 2026-11-02 08:01, installed build 20261102-080100" in out


def test_status_failed_build_and_library_update_warning(capsys, monkeypatch, spoolman_url):
    _status_setup(spoolman_url)
    _fake_profiles(monkeypatch, presets=12,
                   build={"stamp": "20261101-070000", "live_hash": "h", "created": 1.0, "presets": 12, "problems": 0},
                   last_attempt={"at": 2.0, "ok": False, "error": "ValueError: boom"},
                   pc={"device_id": "d1", "last_upload": None})
    _fake_library(monkeypatch, last_check={"at": 1.0, "ok": False, "error": "HTTP 404: using bundled version 7"})
    assert cli.main(["status"], client_factory=_ok_client) == 1
    out = _status_lines(capsys)
    assert any(line.startswith("--   Filament Catalog update: HTTP 404: using bundled version 7. Failed ")
               for line in out)
    i = next(i for i, line in enumerate(out) if line.startswith(
        "FAIL Slicer presets: last build failed: ValueError: boom; using build 20261101-070000. Failed "))
    assert out[i + 1] == "     fix: sudo journalctl -u filament-kit-build -n 50"
    assert "--   Slicer Sync: last upload never, no build installed yet" in out


def _parents_reported(monkeypatch):
    """The Slicer Sync has reported its parents (what the Hub's parents route says before a dialog opens)."""
    from spoolwarden.setup_console import presets_tab
    monkeypatch.setattr(presets_tab, "_parents", lambda material, target: {"parents": [], "synced": True})


def test_profiles_lines_and_set_parent(capsys, monkeypatch):
    _parents_reported(monkeypatch)
    lib = library_mod.load()
    _ensure_saved("ELEGOO", "PETG HF", "PETG", bambu_parent=None, library=lib, store=None)
    assert cli.main(["profiles", "lines"]) == 0
    out = capsys.readouterr().out
    assert "elegoo--petg-hf" in out and "Bambu PETG HF (library)" in out
    asked = []
    monkeypatch.setattr(builds, "request_rebuild", lambda reason, live_hash=None, *, orca_live_hash=None: asked.append(reason))
    assert cli.main(["profiles", "set-parent", "elegoo--petg-hf", "Generic PETG"]) == 0
    line = lines_mod.load()["elegoo--petg-hf"]
    assert (line.bambu_parent, line.parent_source) == ("Generic PETG", "user")
    assert asked
    assert cli.main(["profiles", "set-parent", "nope--x", "Generic PETG"]) == 2
    assert "there is no line nope--x." in capsys.readouterr().err
    assert cli.main(["profiles", "set-parent", "elegoo--petg-hf", "Generic PETG @BBL H2D"]) == 1
    assert "@" in capsys.readouterr().err
    assert lines_mod.load()["elegoo--petg-hf"].bambu_parent == "Generic PETG"


def test_profiles_set_parent_unknown_with_store(capsys, monkeypatch):
    import io as _io

    import test_builds as TB
    lib = library_mod.load()
    _ensure_saved("ELEGOO", "PETG HF", "PETG", bambu_parent=None, library=lib, store=None)
    TB.pair("a")
    builds.store_upload("system", _io.BytesIO(TB.system_zip()), device_id="a")
    monkeypatch.setattr(builds, "request_rebuild", lambda reason, live_hash=None, *, orca_live_hash=None: None)
    assert cli.main(["profiles", "set-parent", "elegoo--petg-hf", "No Such Preset"]) == 1
    assert "not a usable" in capsys.readouterr().err
    assert lines_mod.load()["elegoo--petg-hf"].parent_source == "library"


def test_profiles_status_and_restore_deleted(capsys, monkeypatch):
    assert cli.main(["profiles", "status"]) == 0
    assert "No build yet." in capsys.readouterr().out
    asked = []
    monkeypatch.setattr(builds, "request_rebuild", lambda reason, live_hash=None, *, orca_live_hash=None: asked.append(reason))
    assert cli.main(["profiles", "restore-deleted"]) == 0
    assert (config.paths().state / "profiles" / "restore-deleted").exists() and asked


def test_import_guard_removed():
    import inspect
    assert "ImportError" not in inspect.getsource(__import__("spoolwarden.cli.cmd_catalog_presets", fromlist=["_request_rebuild"])._request_rebuild)


def test_presets_set_parent_waits_for_the_slicer_sync_to_report_parents(capsys, monkeypatch):
    lib = library_mod.load()
    _ensure_saved("ELEGOO", "PETG HF", "PETG", bambu_parent=None, library=lib, store=None)
    asked = []
    monkeypatch.setattr(builds, "request_rebuild", lambda reason, live_hash=None, *, orca_live_hash=None: asked.append(reason))
    for argv in (["presets", "set-parent", "elegoo--petg-hf", "Generic PETG"],
                 ["presets", "set-parent", "elegoo--petg-hf", "Overture PLA Pro", "--orca"]):
        assert cli.main(argv) == 1
        assert " ".join(capsys.readouterr().err.split()).startswith(
            "Error: the Slicer Sync has not reported any parents yet. It reports them when it runs.")
    assert asked == [] and lines_mod.load()["elegoo--petg-hf"].parent_source == "library"
    _parents_reported(monkeypatch)
    assert cli.main(["presets", "set-parent", "elegoo--petg-hf", "Generic PETG"]) == 0
    assert capsys.readouterr().out == "Saved. A build was asked for.\n" and len(asked) == 1


def test_profiles_lines_shows_orca_parent_and_set_parent_orca(capsys, monkeypatch):
    import io as _io
    _parents_reported(monkeypatch)

    import test_builds as TB
    lib = library_mod.load()
    _ensure_saved("ELEGOO", "PETG HF", "PETG", bambu_parent=None, library=lib, store=None)
    assert cli.main(["profiles", "lines"]) == 0
    assert "Orca Slicer Generic PETG (material)" in " ".join(capsys.readouterr().out.split())
    asked = []
    monkeypatch.setattr(builds, "request_rebuild", lambda reason, live_hash=None, *, orca_live_hash=None: asked.append(reason))
    assert cli.main(["profiles", "set-parent", "elegoo--petg-hf", "Overture PLA Pro", "--orca"]) == 0
    assert capsys.readouterr().out == "Saved. A build was asked for.\n"
    line = lines_mod.load()["elegoo--petg-hf"]
    assert (line.orca_parent, line.orca_parent_source) == ("Overture PLA Pro", "user")
    assert line.parent_source == "library" and asked
    assert cli.main(["profiles", "lines"]) == 0
    assert "Orca Slicer Overture PLA Pro (user)" in " ".join(capsys.readouterr().out.split())
    # with an Orca store uploaded the name is checked against its library index
    TB.pair("a")
    builds.store_upload("orca_system", _io.BytesIO(TB.orca_system_zip()), device_id="a")
    assert cli.main(["profiles", "set-parent", "elegoo--petg-hf", "No Such", "--orca"]) == 1
    assert "not an Orca Slicer library preset" in capsys.readouterr().err
    assert cli.main(["profiles", "set-parent", "elegoo--petg-hf", "Generic PETG @System", "--orca"]) == 1
    assert "@" in capsys.readouterr().err
    assert lines_mod.load()["elegoo--petg-hf"].orca_parent == "Overture PLA Pro"



def test_profiles_set_parent_orca_canonical_spelling(capsys, monkeypatch):
    import io as _io

    import test_builds as TB
    _ensure_saved("ELEGOO", "PETG HF", "PETG", bambu_parent=None, library=library_mod.load(), store=None)
    monkeypatch.setattr(builds, "request_rebuild", lambda reason, live_hash=None, *, orca_live_hash=None: None)
    TB.pair("a")
    builds.store_upload("orca_system", _io.BytesIO(TB.orca_system_zip()), device_id="a")
    assert cli.main(["profiles", "set-parent", "elegoo--petg-hf", "generic petg", "--orca"]) == 0
    assert capsys.readouterr().out == "Saved. A build was asked for.\n"
    assert lines_mod.load()["elegoo--petg-hf"].orca_parent == "Generic PETG"


def test_profiles_help_mentions_orca(capsys):
    with pytest.raises(SystemExit):
        cli.main(["profiles", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "Bambu Studio and Orca Slicer presets" in out
    assert "or with --orca the Orca Slicer library preset" in out


def test_status_help_names_the_built_in_inventory():
    import argparse

    ap, _, _ = cli._build_parser()
    sub = next(a for a in ap._actions if isinstance(a, argparse._SubParsersAction))
    status_help = next(c.help for c in sub._choices_actions if c.dest == "status")
    assert status_help == "check services, the built-in inventory, key, certificate"
    assert "spoolman" not in status_help.lower()


# ---------- C-M7: a root-only file read as another user ----------

@pytest.mark.parametrize("argv", [["modules", "list"], ["remote", "firewall"]])
def test_unreadable_config_says_run_with_sudo(argv, monkeypatch, capsys):
    def denied(*a, **k):
        raise PermissionError(13, "Permission denied", "/etc/filament-kit/config.json")

    monkeypatch.setattr(config, "load", denied)
    assert cli.main(argv) == 3
    err = capsys.readouterr().err
    assert "/etc/filament-kit/config.json" in err and f"sudo spoolwarden {argv[0]}" in err
    assert "Traceback" not in err


def test_label_reader_off_shows_only_records_kept_and_says_where_to_switch_it_on(monkeypatch, capsys):
    """R1: AI is optional; with both readers off the group says so and keeps only Records kept."""
    cfg = config.load()
    cfg["modules"] = {n: n in modules.MODES["server"] for n in modules.MODULES}
    config.save(cfg)
    assert _menu(monkeypatch, "5\nq\nq\n") == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "The Label Reader is switched off. Spools are then added by hand. Switch it on in Features (12)." in out
    assert "off: only Records kept" in out and "Records kept" in out and "Anthropic API key" not in out


def test_pair_weigh_station_says_when_the_link_runs_out(capsys):
    _cert()
    assert cli.main(["pair", "--station", "--no-wait"]) == 0
    assert re.search(r"Expires at \d\d:\d\d \(in 10 min\)\.", capsys.readouterr().out)


@pytest.mark.parametrize("flags", [["--pc", "--station"]])
def test_pair_kinds_are_mutually_exclusive(capsys, flags):
    _cert()
    with pytest.raises(SystemExit) as e:
        cli.main(["pair", *flags])
    assert e.value.code == 2 and "not allowed with" in capsys.readouterr().err
    assert not (config.paths().state / "pending.xml").exists()


def test_config_menu_station_voice_piper_or_espeak(monkeypatch, capsys):
    """Final review M5: the menu switches the station's speech between Piper and espeak-ng (no download)."""
    cfg = config.load()
    cfg["modules"] = {n: True for n in modules.MODULES if n not in modules.NEWER}
    config.save(cfg)
    monkeypatch.setattr(cli.context, "_run_apply", lambda pairing=True: print("APPLIED") or 0)
    monkeypatch.setattr(cli.context, "_plan_error", lambda cfg: None)
    assert _menu(monkeypatch, "10\n1\n2\nq\ns\nq\n") == 0                # 10 Weigh Station voice, 2 espeak-ng
    assert config.load()["station"]["tts"] == "espeak" and "APPLIED" in capsys.readouterr().out
    assert _menu(monkeypatch, "10\n1\n1\nq\ns\nq\n") == 0
    assert config.load()["station"]["tts"] == "auto" and "APPLIED" in capsys.readouterr().out
    assert _menu(monkeypatch, "10\n1\n\nq\nq\n") == 0                    # an empty answer keeps it
    assert config.load()["station"]["tts"] == "auto" and "APPLIED" not in capsys.readouterr().out


def test_status_shows_the_pc_sync_waiting_for_studio(capsys, monkeypatch, spoolman_url):
    """The PC sync's last heartbeat says it waits for Bambu Studio to close."""
    _status_setup(spoolman_url)
    since = time.mktime((2026, 11, 3, 10, 0, 0, 0, 0, -1))
    _fake_profiles(monkeypatch, pc={"device_id": "d1", "last_upload": since,
                                    "waiting": {"since": since, "app": "Bambu Studio", "at": since + 3600}})
    _fake_library(monkeypatch)
    assert cli.main(["status"], client_factory=_ok_client) == 0
    out = _status_lines(capsys)
    assert "--   PC sync waiting for Bambu Studio to close since 2026-11-03 10:00" in out
    assert cli.main(["profiles", "status"]) == 0
    assert "PC sync waiting for Bambu Studio to close since 2026-11-03 10:00." in capsys.readouterr().out


def test_status_without_a_wait_has_no_waiting_line(capsys, monkeypatch, spoolman_url):
    _status_setup(spoolman_url)
    _fake_profiles(monkeypatch, pc={"device_id": "d1", "last_upload": 1.0})
    _fake_library(monkeypatch)
    cli.main(["status"], client_factory=_ok_client)
    assert not any("waiting for Bambu Studio" in ln for ln in _status_lines(capsys))


@pytest.mark.parametrize("flags", [["--pc", "--text"], ["--station", "--text"]])
def test_pair_text_goes_with_either_kind(capsys, flags):
    _cert()
    assert cli.main(["pair", *flags, "--no-wait"]) == 0
    assert not capsys.readouterr().err


def test_restore_help_does_not_say_a_zip_only():
    import contextlib

    from spoolwarden.cli import help_text

    for argv in (["restore", "--help"], ["enterprise", "db", "restore", "--help"]):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
            cli.main(argv)
        said = " ".join(out.getvalue().split())
        assert "backup file" in said and "backup zip" not in said, argv
    assert not any("Hub backup zip" in row[1] for row in help_text._COMMAND_TABLE)
