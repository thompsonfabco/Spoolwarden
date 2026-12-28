"""NI-13: the update-time migration (plan 2.7). Four parts:

* the refusal of `install.sh` with no arguments, `get.sh` forwarding and `install.sh --migrate` (bash, stubbed systemctl,
  systemd-run and friends in a fake root; Linux only);
* the preflight, one test per refusal of step 1 (the standard-library tool, imported from its path);
* the failure rule, read from the settings on disk, and the way back;
* the 0.8.0 side (`update_migration`, `cmd_update_migrate`) with the importers' interfaces faked.

Nothing here touches a real unit, Spoolman, printer or the network beyond loopback.
"""
from __future__ import annotations

import argparse
import http.server
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import re
import tarfile
import zipfile
import hashlib
import signal
import threading
import time
from collections import namedtuple
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parent.parent  # repository root
INSTALL_SH = ROOT / "install" / "install.sh"  # the installer under test
GET_SH = ROOT / "get.sh"  # the one-command installer under test
PREFLIGHT = ROOT / "install" / "migrate_preflight.py"  # the stdlib preflight under test
SERVER = ROOT / "server"  # the server package, importable from a plain checkout
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))
BASH = shutil.which("bash")  # the shell the script tests run in
OLD_BACKEND = "spoolman"  # the inventory_backend value of the old Hubs
HEX = "ab" * 32  # a SHA-256 fingerprint as the owner would paste it
OLD_LINE = ("This Hub has the 0.8 program, but its settings still name Spoolman. Go back to 0.7.7 with: curl -fsSL "
            "https://github.com/thompsonfabco/Spoolwarden/releases/download/v0.7.7/get.sh | sudo bash -s -- --version 0.7.7 ; "
            "then run the update again with --migrate.")  # NI-4's RECOVERY_LINE, word for word (INTERFACES-wave1.md)
unix = pytest.mark.skipif(os.name == "nt" or not BASH, reason="bash and a Unix host (Linux)")  # script tests


def _load_preflight():
    """The preflight tool as a module (it lives in install/, outside any package)."""
    spec = importlib.util.spec_from_file_location("migrate_preflight", PREFLIGHT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["migrate_preflight"] = mod
    spec.loader.exec_module(mod)
    return mod


pf = _load_preflight()  # the module under test


# ---------------------------------------------------------------- a fake root, settings and a fake source

def write_settings(etc: Path, *, backend: str | None = "spoolman", modules=None, url: str = "http://127.0.0.1:7912", xml=False):
    """config.json (or config.xml) as a release writes it; `modules` None leaves the key out (a file from before modules)."""
    etc.mkdir(parents=True, exist_ok=True)
    cfg: dict = {"spoolman_url": url}
    if backend is not None:
        cfg["inventory_backend"] = backend
    if modules is not None:
        cfg["modules"] = modules
    if xml:
        attrs = "".join(f' {k.replace("_", "-")}="{v}"' for k, v in cfg.items() if k != "modules")
        mods = "" if modules is None else "  <modules" + "".join(f' {k}="{"true" if v else "false"}"' for k, v in modules.items()) + "/>\n"
        (etc / "config.xml").write_text(f'<?xml version="1.0"?>\n<config version="1"{attrs}>\n{mods}</config>\n')
    else:
        (etc / "config.json").write_text(json.dumps(cfg))


def install_program(opt: Path, version: str) -> None:
    """The dist-info folder the installed program leaves in its venv."""
    d = opt / "venv" / "lib" / "python3.12" / "site-packages" / f"spoolwarden-{version}.dist-info"
    d.mkdir(parents=True, exist_ok=True)


class FakeSource:
    """A Spoolman answering /api/v1/info and the three listings on loopback; `writer` makes it change between two reads."""

    def __init__(self, host: str = "127.0.0.1", version: str = "0.27.0"):
        self.version = version  # what /info reports
        self.writer = False  # True: the spool list grows after the first full read
        self.name = ""  # the `name` /info reports ('' leaves it out; a Hub's own inventory says Spoolwarden...)
        self.no_total = False  # True: the listings carry no X-Total-Count header
        self.shuffle = False  # True: the vendor listing is not in id order
        self.full_reads = 0  # completed first-page reads of the vendor list
        self.redirect_paths: set = set()  # paths answered with a 302 to the same path with a slash
        self.status = 200  # the status of the listings (203: a 2xx that is not a plain read)
        self.oversize = False  # True: the vendor page holds more rows than the count says
        self.count_flip = False  # True: the record count grows from the second page on
        self.short_page = False  # True: the listings run dry after the first page
        self.field_body = None  # what /field/<entity> answers (None: an empty list)
        self.setting_body = None  # what /setting/ answers (None: an empty dict)
        self.setting_changes = False  # True: a setting has another value on every read
        self.setting_reads = 0  # reads of /setting/ so far
        self.data = {"vendor": [{"id": 1, "name": "A"}], "filament": [{"id": 1, "name": "PLA"}], "spool": [{"id": 1, "used": 0}]}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence the server's own request log
                pass

            def _send(self, status, body, total=None):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if total is not None and not outer.no_total:
                    self.send_header("X-Total-Count", str(total))
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                path = self.path.split("?")[0]
                query = parse_qs(urlsplit(self.path).query)
                if path in outer.redirect_paths:
                    self.send_response(302)
                    self.send_header("Location", path + "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path == "/api/v1/info":
                    self._send(200, {"version": outer.version, **({"name": outer.name} if outer.name else {})})
                elif path.startswith("/api/v1/field/"):
                    self._send(200, [] if outer.field_body is None else outer.field_body)
                elif path == "/api/v1/setting/":
                    outer.setting_reads += 1
                    changing = {"note": {"is_set": True, "value": str(outer.setting_reads)}}
                    self._send(200, changing if outer.setting_changes else ({} if outer.setting_body is None else outer.setting_body))
                else:
                    kind = path.rsplit("/", 1)[-1]
                    rows = outer.data.get(kind)
                    if rows is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    if kind == "vendor" and outer.shuffle:
                        rows = [{"id": 2, "name": "B"}, {"id": 1, "name": "A"}]
                    off, lim = int(query.get("offset", ["0"])[0]), int(query.get("limit", ["100"])[0])
                    page = rows[off:off + lim]
                    if kind == "vendor" and off == 0:
                        outer.full_reads += 1
                        if outer.writer and outer.full_reads == 2:
                            outer.data["spool"].append({"id": 2, "used": 5})
                    if outer.short_page and off > 0:
                        page = []
                    if outer.oversize and kind == "vendor":
                        page = rows + [{"id": 99, "name": "extra"}]
                    self._send(outer.status, page, len(rows) + (1 if outer.count_flip and off > 0 else 0))

        self.server = http.server.ThreadingHTTPServer((host, 0), Handler)
        self.url = f"http://{host}:{self.server.server_address[1]}"  # the base address
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def source():
    """A fake source on 127.0.0.2 (a host the preflight does not call this computer: case C), closed at the end."""
    try:
        s = FakeSource("127.0.0.2")
    except OSError:
        pytest.skip("127.0.0.2 cannot be bound here")
    yield s
    s.close()


@pytest.fixture
def local_source():
    """A fake source on 127.0.0.1 (the preflight calls that address this computer: cases A and B)."""
    s = FakeSource("127.0.0.1")
    yield s
    s.close()


@pytest.fixture
def hub(tmp_path):
    """A fake Hub on disk: settings naming Spoolman at a remote address, the 0.7.7 program, an empty printer registry."""
    h = argparse.Namespace(etc=tmp_path / "etc", state=tmp_path / "state", opt=tmp_path / "opt", lib=tmp_path / "lib",
                           source_db=str(tmp_path / "source.db"), source_marker_dir=str(tmp_path / "source-opt"),
                           import_anyway=False, repoint_printers=False, trust_cert="", after_install=False)
    for d in (h.state, h.lib, Path(h.source_marker_dir)):
        d.mkdir()
    install_program(h.opt, "0.7.7")
    write_settings(h.etc, modules={"server": True, "spoolman": False, "enterprise": False}, url="http://127.0.0.2:1")
    return h


@pytest.fixture(autouse=True)
def _host_facts(monkeypatch):
    """The preflight asks systemd and dpkg: here the managed Spoolman is enabled and every package is installed."""
    monkeypatch.setattr(pf, "unit_is_enabled", lambda unit: True)
    monkeypatch.setattr(pf, "pkg_installed", lambda name: True)
    monkeypatch.setattr(pf, "main_pid", lambda unit: 4242)              # the managed Spoolman runs...
    monkeypatch.setattr(pf, "owns_file", lambda pid, info: True)        # ...and holds its database file


def point_at(hub, url: str, **kw) -> None:
    """Settings that name the Spoolman at `url`."""
    kw.setdefault("modules", {"server": True, "spoolman": False})
    write_settings(hub.etc, url=url, **kw)


def run_pf(hub, **kw) -> list:
    """The preflight, with no wait between the two reads and printers that all answer 'idle, on this Hub'."""
    return pf.preflight(hub, get=kw.pop("get", idle_printers({})), sleep=lambda s: None)


def names(refusals) -> list[str]:
    """The check names of a refusal list."""
    return [r.check for r in refusals]


def add_printer(hub, pid="v1", name="Voron", host="10.0.0.5") -> None:
    """A registered Klipper printer."""
    (hub.state / "printers.xml").write_text(
        f'<?xml version="1.0"?>\n<printers version="1"><printer id="{pid}" family="klipper" name="{name}" host="{host}" '
        'port="7125" configured="true"/></printers>\n')


def idle_printers(servers: dict, state: str = "standby"):
    """A Moonraker stand-in: every printer is in `state`; `servers` maps printer host -> its [spoolman] server (or absent)."""
    def get(p, path):
        if path.startswith("/printer/objects/query"):
            return {"status": {"print_stats": {"state": state}}}
        if path == "/server/config":
            s = servers.get(p.host)
            return {"config": {"spoolman": {"server": s}} if s else {}}
        raise AssertionError(path)
    return get


# ---------------------------------------------------------------- the refusal of install.sh with no arguments

def test_refuse_prints_the_tag_url_line_for_a_spoolman_config(tmp_path, capsys):
    write_settings(tmp_path, modules={"server": True})
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == 10
    err = capsys.readouterr().err
    assert "https://github.com/thompsonfabco/Spoolwarden/releases/download/v0.8.0/get.sh" in err
    assert "--version 0.8.0 --migrate" in err and "releases/latest" not in err
    assert err.startswith("This update moves the Hub from Spoolman to the built-in inventory. Run it yourself: curl -fsSL")


@pytest.mark.parametrize("settings", [
    {"backend": "native", "modules": {"server": True}},
    {"backend": "spoolman", "modules": {"station": True, "server": False}},
    {"backend": None, "modules": None, "xml": True},
])
def test_refuse_by_the_settings_on_disk(tmp_path, settings):
    write_settings(tmp_path, **settings)
    # the old backend named, or a config with no `modules` (the server mode of before modules): it names the old inventory
    expected = 10 if settings["modules"] is None or settings["backend"] == OLD_BACKEND else 0
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == expected


def test_refuse_reads_the_xml_form_when_there_is_no_json(tmp_path):
    write_settings(tmp_path, modules={"server": True}, xml=True)
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == 10
    write_settings(tmp_path, backend="native", modules={"server": True}, xml=True)
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == 0


def test_refuse_lets_an_unreadable_or_missing_config_pass(tmp_path):
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == 0
    (tmp_path / "config.json").write_text("{not json")
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == 0


def _xml_with_json_hash(etc: Path, backend: str, js_bytes: bytes, *, recorded: bytes | None = None) -> None:
    """A config.xml that records the hash of the config.json it was saved with (as `config.save` does)."""
    sha = hashlib.sha256(js_bytes if recorded is None else recorded).hexdigest()
    (etc / "config.xml").write_text(f'<?xml version="1.0"?>\n<config version="1" inventory-backend="{backend}" json-sha256="{sha}">\n'
                                    '  <modules server="true"/>\n</config>\n')


def test_a_stale_config_json_naming_the_old_backend_beside_a_native_xml_is_not_a_refusal(tmp_path):
    js = json.dumps({"inventory_backend": OLD_BACKEND, "modules": {"server": True}}).encode()
    (tmp_path / "config.json").write_bytes(js)
    _xml_with_json_hash(tmp_path, "native", js)                     # the XML was saved with this very JSON: the XML rules
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == 0
    assert pf.read_settings(tmp_path).backend == "native"


def test_a_stale_config_json_naming_native_beside_an_old_backend_xml_is_still_a_refusal(tmp_path):
    js = json.dumps({"inventory_backend": "native", "modules": {"server": True}}).encode()
    (tmp_path / "config.json").write_bytes(js)
    _xml_with_json_hash(tmp_path, OLD_BACKEND, js)
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == 10


def test_a_config_json_changed_after_the_xml_was_saved_is_read_as_the_loader_does(tmp_path):
    old = json.dumps({"inventory_backend": "native", "modules": {"server": True}}).encode()
    (tmp_path / "config.json").write_bytes(json.dumps({"inventory_backend": OLD_BACKEND, "modules": {"server": True}}).encode())
    _xml_with_json_hash(tmp_path, "native", old)                    # another hash: an older release wrote the JSON after
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == 10
    (tmp_path / "config.json").write_bytes(old)
    _xml_with_json_hash(tmp_path, OLD_BACKEND, old, recorded=b"other")
    assert pf.main(["refuse", "--etc", str(tmp_path)]) == 0


# ---------------------------------------------------------------- the line texts

def test_recovery_line_is_the_one_ni4_publishes():
    assert pf.RECOVERY_LINE == OLD_LINE
    release = pytest.importorskip("spoolwarden.release")
    assert release.REPO == pf.REPO
    inventory_backends = pytest.importorskip("spoolwarden.inventory_backends")
    assert inventory_backends.RECOVERY_LINE == pf.RECOVERY_LINE
    assert inventory_backends.REPAIR_LINE == pf.REPAIR_LINE


# ---------------------------------------------------------------- the failure rule (read from the settings on disk)

@pytest.mark.parametrize("phase", [4, 5, 6])
def test_config_still_names_spoolman_after_the_program_install_prints_only_the_way_back(tmp_path, phase):
    write_settings(tmp_path, modules={"server": True})
    finished, line = pf.outcome(pf.read_settings(tmp_path), phase, 1)
    assert not finished and line == f"Migration failed. {OLD_LINE}"
    assert "\n" not in line


@pytest.mark.parametrize("phase", [1, 2, 3])
def test_config_still_names_spoolman_before_the_program_install_says_nothing_changed(tmp_path, phase):
    write_settings(tmp_path, modules={"server": True})
    finished, line = pf.outcome(pf.read_settings(tmp_path), phase, 1)
    assert not finished and line.startswith("Migration failed: nothing was changed") and pf.MIGRATE_LINE in line


@pytest.mark.parametrize("phase", [5, 6])
def test_config_names_native_is_never_reverted_and_prints_modules_apply(tmp_path, phase):
    write_settings(tmp_path, backend="native", modules={"server": True})
    finished, line = pf.outcome(pf.read_settings(tmp_path), phase, 1)
    assert not finished and line.endswith("sudo spoolwarden modules apply")
    assert "0.7.7" not in line


def test_an_unreadable_config_after_the_program_install_prints_the_way_back(tmp_path):
    assert pf.outcome(None, 5, 1) == (False, f"Migration failed. {OLD_LINE}")


def test_a_unit_that_does_not_start_after_the_save_is_named_with_data_intact_and_the_command(tmp_path):
    write_settings(tmp_path, backend="native", modules={"server": True})
    finished, line = pf.outcome(pf.read_settings(tmp_path), 6, 1, "inventory.service (activating)")
    assert not finished and "\n" not in line
    assert "inventory.service (activating) did not start" in line
    assert "data is intact" in line and "not reverted" in line
    assert "journalctl -u inventory.service" in line and line.endswith("then run: sudo spoolwarden modules apply")
    assert pf.main(["outcome", "--etc", str(tmp_path), "--phase", "6", "--rc", "1", "--failing", "x.service (failed)"]) == 1


def test_a_unit_the_run_stopped_and_never_started_is_not_named_for_its_journal(tmp_path):
    """`hub-main.service (inactive)` was stopped by the run; its journal says nothing about the failed step."""
    write_settings(tmp_path, backend="native", modules={"server": True})
    _, line = pf.outcome(pf.read_settings(tmp_path), 6, 1, "hub-main.service (inactive)")
    assert "journalctl -u hub-main.service" not in line and f"journalctl -u {pf.MIGRATE_UNIT}" in line
    assert line.endswith("then run: sudo spoolwarden modules apply")
    _, line = pf.outcome(pf.read_settings(tmp_path), 6, 1, "hub-main.service (inactive), inventory.service (failed)")
    assert "journalctl -u inventory.service" in line and "journalctl -u hub-main.service" not in line
    assert re.search(r'MIGRATE_UNIT=(\S+)', INSTALL_SH.read_text(encoding="utf-8")).group(1) == pf.MIGRATE_UNIT


def test_success_line_starts_with_the_prefix_install_sh_reads(tmp_path):
    finished, line = pf.outcome(pf.read_settings(tmp_path), 6, 0)
    assert finished and line.startswith(pf.OK_PREFIX) and pf.OK_PREFIX == "Migration finished"
    assert f'MIGRATE_OK="{pf.OK_PREFIX}"' in INSTALL_SH.read_text(encoding="utf-8")


def test_outcome_command_prints_the_line_and_exits_by_it(tmp_path, capsys):
    write_settings(tmp_path, modules={"server": True})
    assert pf.main(["outcome", "--etc", str(tmp_path), "--phase", "5", "--rc", "1"]) == 1
    assert capsys.readouterr().out.strip() == f"Migration failed. {OLD_LINE}"
    assert pf.main(["outcome", "--etc", str(tmp_path), "--phase", "6", "--rc", "0"]) == 0


# ---------------------------------------------------------------- preflight: one test per refusal of plan 2.7 step 1

def test_a_clean_remote_source_passes(hub, source):
    point_at(hub, source.url)
    assert run_pf(hub) == []


def test_0_7_6_is_refused_with_update_to_0_7_7_first(hub, source):
    point_at(hub, source.url)
    shutil.rmtree(hub.opt / "venv")
    install_program(hub.opt, "0.7.6")
    found = run_pf(hub)
    assert names(found) == ["version"] and "Update to 0.7.7 first" in found[0].message and pf.BACK_LINE in found[0].message


def test_the_0_8_program_is_refused_with_the_way_back_line(hub, source):
    point_at(hub, source.url)
    shutil.rmtree(hub.opt / "venv")
    install_program(hub.opt, "0.8.0")
    found = run_pf(hub)
    assert [r.message for r in found] == [OLD_LINE]


def test_the_version_command_alone_refuses_a_0_8_program(hub, capsys):
    shutil.rmtree(hub.opt / "venv")
    install_program(hub.opt, "0.8.1")
    assert pf.main(["version", "--etc", str(hub.etc), "--opt", str(hub.opt)]) == 1
    assert OLD_LINE in capsys.readouterr().err


def test_settings_that_do_not_name_spoolman_have_nothing_to_move(hub):
    write_settings(hub.etc, backend="native", modules={"server": True})
    assert names(run_pf(hub)) == ["settings"]


def test_a_source_that_does_not_answer_is_refused(hub):
    point_at(hub, "http://127.0.0.2:9")
    found = run_pf(hub)
    assert names(found)[:1] == ["source"] and "not answering" in found[0].message


def test_an_unsupported_source_version_is_refused(hub, source):
    source.version = "0.20.0"
    point_at(hub, source.url)
    found = run_pf(hub)
    assert names(found) == ["version-source"] and "0.20.0" in found[0].message and "0.27.0" in found[0].message


def test_plain_http_to_a_public_address_is_refused(hub):
    point_at(hub, "http://8.8.8.8:7912")
    found = run_pf(hub)
    assert names(found) == ["source"] and "https" in found[0].message


def test_plain_http_is_accepted_for_a_vpn_overlay_address_as_the_command_accepts_it():
    """the preflight and the capture make the one decision (inventory_migration._private_host)."""
    assert pf._private("100.101.102.103") and pf._private("192.168.1.5") and pf._private("127.0.0.1")
    assert not pf._private("100.128.0.1") and not pf._private("8.8.8.8")
    pytest.importorskip("spoolwarden.inventory_migration")
    from spoolwarden import inventory_migration as im
    assert str(im.CGNAT) == str(pf.CGNAT)
    for host in ("100.101.102.103", "100.63.255.255", "100.128.0.1", "10.1.2.3", "169.254.1.1", "8.8.8.8"):
        assert pf._private(host) == im._private_host(host), host


def test_a_writer_active_on_a_remote_source_is_refused_and_import_anyway_lets_it_through(hub, source):
    source.writer = True
    point_at(hub, source.url)
    found = run_pf(hub)
    assert names(found) == ["writers"] and "--import-anyway" in found[0].message and "spool count 1 -> 2" in found[0].message
    source.full_reads, source.data["spool"] = 0, source.data["spool"][:1]
    hub.import_anyway = True
    assert run_pf(hub) == []


def test_a_certificate_that_does_not_verify_is_refused_until_its_fingerprint_is_given(hub, monkeypatch):
    import ssl
    import urllib.error
    point_at(hub, "https://127.0.0.2:8443")
    state = {"trusted": False}

    def get(self, path):
        if self.ctx is None:
            raise urllib.error.URLError(ssl.SSLCertVerificationError("self-signed certificate"))
        state["trusted"] = True
        return ({"version": "0.27.0"} if path.endswith("/info") else {} if "setting" in path else []), {"X-Total-Count": "0"}

    monkeypatch.setattr(pf.Source, "get", get)
    monkeypatch.setattr(pf, "fingerprint", lambda host, port: HEX)
    found = run_pf(hub)
    assert names(found) == ["certificate"] and f"--trust-cert {HEX}" in found[0].message and not state["trusted"]
    hub.trust_cert = "ab:" * 31 + "ab"            # as a browser prints it, with colons
    assert run_pf(hub) == [] and state["trusted"]
    hub.trust_cert = "cd" * 32                     # another certificate than the one presented
    assert names(run_pf(hub)) == ["certificate"]


def test_enterprise_without_a_backup_password_is_refused(hub, source):
    point_at(hub, source.url, modules={"server": True, "enterprise": True})
    assert names(run_pf(hub)) == ["enterprise"]
    (hub.etc / "backup_password").write_text("secret\n")
    assert run_pf(hub) == []


def test_a_printing_klipper_printer_is_refused(hub, source):
    point_at(hub, source.url)
    add_printer(hub)
    found = run_pf(hub, get=idle_printers({}, state="printing"))
    assert names(found) == ["printers-idle"] and "Voron" in found[0].message


def test_a_klipper_printer_that_does_not_answer_is_refused(hub, source):
    point_at(hub, source.url)
    add_printer(hub)

    def get(p, path):
        raise OSError("unreachable")

    assert names(run_pf(hub, get=get)) == ["printers-reachable"]


def test_a_printer_on_a_separate_spoolman_is_refused_unless_repoint_printers(hub, source):
    point_at(hub, source.url)
    add_printer(hub)
    get = idle_printers({"10.0.0.5": "http://192.0.2.50:7912"})
    found = run_pf(hub, get=get)
    assert names(found) == ["printers-spoolman"] and "--repoint-printers" in found[0].message
    hub.repoint_printers = True
    assert run_pf(hub, get=get) == []


def test_case_a_printers_on_the_hubs_own_port_are_not_separate(hub, local_source, tmp_path, monkeypatch):
    point_at(hub, local_source.url, modules={"server": True, "spoolman": True})
    (Path(hub.source_marker_dir) / pf.MARKER_NAME).write_text("")
    Path(hub.source_db).write_bytes(b"")
    import sqlite3
    sqlite3.connect(hub.source_db).close()
    monkeypatch.setattr(pf, "SOURCE_URL", local_source.url)
    add_printer(hub)
    assert pf.classify(pf.read_settings(hub.etc), Path(hub.source_marker_dir)) == "A"
    assert run_pf(hub, get=idle_printers({"10.0.0.5": "http://127.0.0.1:7912"})) == []


def test_case_a_with_an_unopenable_database_is_refused(hub, local_source, monkeypatch):
    point_at(hub, local_source.url, modules={"server": True, "spoolman": True})
    (Path(hub.source_marker_dir) / pf.MARKER_NAME).write_text("")
    monkeypatch.setattr(pf, "SOURCE_URL", local_source.url)
    assert names(run_pf(hub)) == ["freeze"]


def test_case_b_printers_reporting_to_the_foreign_spoolman_on_7912_are_refused_and_repoint_does_not_help(hub, source, monkeypatch):
    point_at(hub, "http://127.0.0.1:7912")
    monkeypatch.setattr(pf, "_held_by_other", lambda port: True)
    monkeypatch.setattr(pf, "probe", lambda src: ({"version": "0.27.0"}, []))
    monkeypatch.setattr(pf, "compare_reads", lambda src, **kw: (0, []))
    (hub.state / "printers.xml").write_text(
        '<printers version="1">' + "".join(
            f'<printer id="v{n}" family="klipper" name="P{n}" host="10.0.0.{n}" port="7125" configured="true"/>' for n in (1, 2))
        + "</printers>")
    hub.repoint_printers = True
    found = run_pf(hub, get=idle_printers({"10.0.0.1": "http://127.0.0.1:7912", "10.0.0.2": "http://127.0.0.1:7912"}))
    assert names(found) == ["port-7912"]
    assert found[0].message.startswith("Another Spoolman on this computer holds port 7912 and 2 Klipper printers report to it")
    assert "Free port 7912" in found[0].message


def test_case_b_with_nothing_listening_is_refused(hub, monkeypatch):
    point_at(hub, "http://127.0.0.1:7912")
    monkeypatch.setattr(pf, "_held_by_other", lambda port: False)
    assert names(run_pf(hub)) == ["source"]


def test_low_disk_is_refused(hub, source, monkeypatch):
    point_at(hub, source.url)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(pf.shutil, "disk_usage", lambda path: usage(10, 9, 1024))
    found = run_pf(hub)
    assert names(found) == ["disk"] and "MiB" in found[0].message


def test_the_check_command_exits_1_with_one_message_per_failed_check(hub, source, capsys):
    point_at(hub, source.url, modules={"server": True, "enterprise": True})
    source.version = "0.20.0"
    argv = ["check", "--etc", str(hub.etc), "--state", str(hub.state), "--opt", str(hub.opt), "--lib", str(hub.lib)]
    assert pf.main(argv) == 1
    err = capsys.readouterr().err.splitlines()
    assert any("backup password" in l for l in err) and any("0.20.0" in l for l in err)
    assert pf.main([*argv, "--trust-cert", "xyz"]) == 1


def test_after_install_skips_only_the_version_check(hub, source):
    point_at(hub, source.url)
    shutil.rmtree(hub.opt / "venv")
    install_program(hub.opt, "0.8.0")
    hub.after_install = True
    assert run_pf(hub) == []


# ---------------------------------------------------------------- shell: install.sh and get.sh in a fake root

@pytest.fixture
def box(tmp_path):
    """A fake root for install.sh: stub commands first on PATH (each logs its calls), the kept 0.8.0 tarball, settings
    naming Spoolman, the 0.7.7 program. Skips where install.sh's own host checks would refuse the host."""
    if os.name == "nt" or not BASH:
        pytest.skip("bash and a Unix host")
    try:
        osr = dict(l.split("=", 1) for l in Path("/etc/os-release").read_text().splitlines() if "=" in l)
    except OSError:
        pytest.skip("no /etc/os-release")
    if osr.get("ID") != "ubuntu" or int(osr.get("VERSION_ID", '"0"').strip('"').split(".")[0]) < 24:
        pytest.skip("install.sh checks for Ubuntu 24.04 or newer")
    b = argparse.Namespace(root=tmp_path, bin=tmp_path / "bin", log=tmp_path / "calls.log", stage=tmp_path / "stage")
    b.etc, b.opt, b.state, b.lib = (tmp_path / n for n in ("etc", "opt", "state", "lib"))
    b.mroot, b.mlog = tmp_path / "lib" / "spoolwarden-migrate", tmp_path / "migrate.log"
    for d in (b.bin, b.stage / "install", b.state, b.lib):
        d.mkdir(parents=True)
    install_program(b.opt, "0.7.7")
    write_settings(b.etc, modules={"server": True}, url="http://127.0.0.2:1")
    shutil.copy(INSTALL_SH, b.stage / "install.sh")
    shutil.copy(PREFLIGHT, b.stage / "install" / "migrate_preflight.py")
    (b.stage / "install" / "systemd").mkdir()
    for w in ("spoolwarden-0.8.0-py3-none-any.whl", "filament" + "_kit-0.8.0-py3-none-any.whl"):  # the stub dist's name
        (b.stage / w).write_bytes(b"")
    # the kept copy get.sh leaves: a tarball (with a recognisable install.sh) and its hash list
    kept = b.opt / "releases" / "0.8.0"
    kept.mkdir(parents=True)
    src = tmp_path / "pack" / "spoolwarden-0.8.0"
    src.mkdir(parents=True)
    (src / "install.sh").write_text("#!/bin/bash\necho unpacked\n")
    tb = kept / "spoolwarden-0.8.0.tar.gz"
    with tarfile.open(tb, "w:gz") as tf:
        tf.add(src, arcname="spoolwarden-0.8.0")
    (kept / "SHA256SUMS").write_text(f"{hashlib.sha256(tb.read_bytes()).hexdigest()}  spoolwarden-0.8.0.tar.gz\n")
    stubs = {
        # root, and chown-free `install` (the tests do not run as root)
        "id": '[ "$1" = -u ] && { echo 0; exit 0; }; exec /usr/bin/id "$@"',
        "install": 'a=(); while [ $# -gt 0 ]; do case "$1" in -o|-g) shift 2 ;; *) a+=("$1"); shift ;; esac; done; exec /usr/bin/install "${a[@]}"',
        "apt-get": 'echo "apt-get $*" >> "$BOX_LOG"; exit 1',
        # the unit: active on the first question, then done
        "systemctl": 'echo "systemctl $*" >> "$BOX_LOG"; if [ "$1" = is-active ]; then\n'
                     '  [ -f "$BOX_ROOT/unit-busy" ] && { echo active; exit 0; }\n'
                     '  if [ -f "$BOX_ROOT/unit-started" ] && [ ! -f "$BOX_ROOT/unit-asked" ]; then : > "$BOX_ROOT/unit-asked"; echo active; exit 0; fi\n'
                     '  echo inactive; exit 3; fi\nexit 0',
        "systemd-run": 'echo "systemd-run $*" >> "$BOX_LOG"; : > "$BOX_ROOT/unit-started"\n'
                       'printf \'%s\\n\' "${BOX_RESULT:-Migration finished. stub}" >> "$SPOOLWARDEN_MIGRATE_LOG"',
        "journalctl": 'echo "journalctl $*" >> "$BOX_LOG"; exec sleep 30',
    }
    for name, body in stubs.items():
        f = b.bin / name
        f.write_text(f"#!/bin/bash\n{body}\n")
        f.chmod(0o755)
    b.env = {**os.environ, "PATH": f"{b.bin}:{os.environ['PATH']}", "BOX_LOG": str(b.log), "BOX_ROOT": str(tmp_path),
             "SPOOLWARDEN_ETC": str(b.etc), "SPOOLWARDEN_OPT": str(b.opt), "SPOOLWARDEN_STATE": str(b.state),
             "SPOOLWARDEN_LIB": str(b.lib), "SPOOLWARDEN_MIGRATE_ROOT": str(b.mroot), "SPOOLWARDEN_MIGRATE_LOG": str(b.mlog),
             "SPOOLWARDEN_MIGRATE_POLL": "0.1", "SPOOLWARDEN_NO_SYSTEMD": "1"}
    return b


def sh(box, *args, script="install.sh", env=None):
    """install.sh (or another script of the stage) with `args`, stdin closed; (exit status, stdout, stderr)."""
    p = subprocess.run([BASH, str(box.stage / script), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       timeout=60, env={**box.env, **(env or {})})
    return p.returncode, p.stdout, p.stderr


def calls(box) -> list[str]:
    """What the stubs were called with, in order."""
    return box.log.read_text().splitlines() if box.log.exists() else []


@unix
def test_install_sh_with_no_arguments_on_a_spoolman_config_refuses_first(box):
    rc, out, err = sh(box)
    assert rc == 1 and "releases/download/v0.8.0/get.sh | sudo bash -s -- --version 0.8.0 --migrate" in err
    assert calls(box) == [] and not (box.etc / "config.xml").exists()        # nothing ran, not even the root check's id


@unix
def test_install_sh_with_no_arguments_on_a_native_config_goes_on(box):
    write_settings(box.etc, backend="native", modules={"server": True})
    rc, out, err = sh(box)
    assert "moves the Hub" not in err and any(c.startswith("apt-get") for c in calls(box))      # it got as far as apt


@unix
def test_the_refusal_comes_before_the_root_check(box):
    stub = box.bin / "id"
    stub.write_text("#!/bin/bash\necho 1000\n")
    rc, out, err = sh(box)
    assert rc == 1 and "Run it yourself" in err and "run as root" not in err


@unix
@pytest.mark.parametrize("args", [("--mode", "server"), ("--mode", "all-in-one"), ("--modules", "server,printers"),
                                  ("--modules", "server", "--set", "web.public_url=https://hub.test")])
def test_arguments_do_not_skip_the_refusal_on_a_hub_that_has_not_moved(box, args):
    """--mode and --modules would switch the settings to an empty built-in inventory: refused before anything runs."""
    rc, out, err = sh(box, *args)
    assert rc == 1 and "--version 0.8.0 --migrate" in err
    assert calls(box) == [] and not (box.etc / "config.xml").exists()
    assert json.loads((box.etc / "config.json").read_text())["inventory_backend"] == OLD_BACKEND


@unix
@pytest.mark.parametrize("args", [("--mode", "server"), ("--modules", "server,printers")])
def test_arguments_on_a_native_config_or_a_first_install_go_on(box, args):
    write_settings(box.etc, backend="native", modules={"server": True})
    rc, out, err = sh(box, *args)
    assert "Run it yourself" not in err and (args[0] != "--mode" or any(c.startswith("apt-get") for c in calls(box)))
    (box.etc / "config.json").unlink()                                                       # no saved settings: a first install
    box.log.unlink(missing_ok=True)
    rc, out, err = sh(box, *args)
    assert "Run it yourself" not in err and (args[0] != "--mode" or any(c.startswith("apt-get") for c in calls(box)))


def test_the_install_menu_names_no_old_inventory_for_server_mode():
    """A-S2: the first-install question describes the Hub by what it has now."""
    lines = [ln for ln in INSTALL_SH.read_text(encoding="utf-8").splitlines() if ln.lstrip().startswith('echo "  server ')]
    assert len(lines) == 1 and OLD_BACKEND not in lines[0].lower() and "built-in inventory" in lines[0]


def _break_preflight(box, how: str) -> dict:
    """Make the preflight unable to answer: not shipped, python3 missing, or a script that fails. Returns env changes."""
    pf_file = box.stage / "install" / "migrate_preflight.py"
    if how == "missing":
        pf_file.unlink()
    elif how == "crash":
        pf_file.write_text("raise RuntimeError('broken')\n")
    elif how == "exit3":
        pf_file.write_text("import sys\nsys.exit(3)\n")
    else:                                   # no python3 anywhere on PATH: the stubs plus the few tools the refusal needs
        tools = box.root / "tools"
        tools.mkdir()
        for t in ("bash", "dirname", "tr", "grep", "sed", "head", "cat", "id", "env"):
            (tools / t).symlink_to(shutil.which(t))
        return {"PATH": f"{box.bin}:{tools}"}
    return {}


@unix
@pytest.mark.parametrize("how", ["missing", "no-python3", "crash", "exit3"])
@pytest.mark.parametrize("xml", [False, True])
def test_the_refusal_fails_closed_when_the_preflight_cannot_answer(box, how, xml):
    write_settings(box.etc, modules={"server": True}, xml=xml)
    if xml:
        (box.etc / "config.json").unlink(missing_ok=True)
    rc, out, err = sh(box, env=_break_preflight(box, how))
    assert rc == 1 and "releases/download/v0.8.0/get.sh | sudo bash -s -- --version 0.8.0 --migrate" in err
    assert not any(c.startswith("apt-get") for c in calls(box))


@unix
@pytest.mark.parametrize("how", ["missing", "no-python3", "crash"])
def test_the_fallback_refuses_a_config_with_no_backend_key_and_one_it_cannot_read(box, how):
    env = _break_preflight(box, how)
    write_settings(box.etc, backend=None, modules={"server": True})          # no key: the old default
    assert sh(box, env=env)[0] == 1
    (box.etc / "config.json").write_text("{not json")                        # no readable key at all
    rc, out, err = sh(box, env=env)
    assert rc == 1 and "Run it yourself" in err


@unix
@pytest.mark.parametrize("how", ["missing", "no-python3", "crash"])
def test_a_native_config_still_installs_when_the_preflight_cannot_answer(box, how):
    write_settings(box.etc, backend="native", modules={"server": True})
    rc, out, err = sh(box, env=_break_preflight(box, how))
    assert "Run it yourself" not in err
    assert how == "no-python3" or any(c.startswith("apt-get") for c in calls(box))     # it got as far as apt


@unix
def test_migrate_unpacks_into_its_own_folder_and_starts_the_unit_without_pipe_or_wait(box):
    stale = box.mroot / "0.7.0"
    stale.mkdir(parents=True)
    (stale / "left-over").write_text("x")
    rc, out, err = sh(box, "--migrate", "--import-anyway", "--trust-cert", HEX.upper(), "--repoint-printers")
    assert rc == 0, (out, err)
    assert (box.mroot / "0.8.0" / "install.sh").read_text().startswith("#!/bin/bash") and not stale.exists()
    run = next(c for c in calls(box) if c.startswith("systemd-run"))
    assert f"--unit=spoolwarden-migrate --collect" in run
    assert f"/bin/bash {box.mroot}/0.8.0/install.sh --migrate-run --import-anyway --trust-cert {HEX} --repoint-printers" in run
    assert "--pipe" not in run and "--wait" not in run
    assert any(c.startswith("journalctl -fu spoolwarden-migrate") for c in calls(box))
    assert out.rstrip().splitlines()[-1] == "Migration finished. stub"          # the log's last line is printed


@unix
def test_migrate_exits_non_zero_when_the_last_line_is_a_failure(box):
    rc, out, err = sh(box, "--migrate", env={"BOX_RESULT": "Migration failed: nothing was changed; run again: x"})
    assert rc == 1 and out.rstrip().splitlines()[-1].startswith("Migration failed")


@unix
def test_migrate_refuses_while_the_unit_is_active_and_leaves_the_folder_alone(box):
    (box.mroot / "0.7.9").mkdir(parents=True)
    (box.root / "unit-busy").write_text("")
    rc, out, err = sh(box, "--migrate")
    assert rc == 1 and "already running" in err and "journalctl -fu spoolwarden-migrate" in err
    assert (box.mroot / "0.7.9").is_dir() and not any(c.startswith("systemd-run") for c in calls(box))


@unix
def test_migrate_on_the_0_8_program_refuses_with_the_way_back_and_starts_nothing(box):
    shutil.rmtree(box.opt / "venv")
    install_program(box.opt, "0.8.0")
    rc, out, err = sh(box, "--migrate")
    assert rc == 1 and OLD_LINE in err
    assert not any(c.startswith("systemd-run") for c in calls(box)) and not box.mroot.exists()


@unix
def test_migrate_on_0_7_6_refuses_with_update_first(box):
    shutil.rmtree(box.opt / "venv")
    install_program(box.opt, "0.7.6")
    rc, out, err = sh(box, "--migrate")
    assert rc == 1 and "Update to 0.7.7 first" in err and not any(c.startswith("systemd-run") for c in calls(box))


@unix
def test_migrate_refuses_a_kept_copy_that_does_not_match_its_hash(box):
    (box.opt / "releases" / "0.8.0" / "SHA256SUMS").write_text(f"{'0' * 64}  spoolwarden-0.8.0.tar.gz\n")
    rc, out, err = sh(box, "--migrate")
    assert rc == 1 and "signed hash" in err and not box.mroot.exists()


@unix
def test_migrate_without_a_kept_copy_refuses(box):
    shutil.rmtree(box.opt / "releases")
    rc, out, err = sh(box, "--migrate")
    assert rc == 1 and "kept copy" in err


@unix
@pytest.mark.parametrize("args, text", [
    (["--import-anyway"], "go with --migrate"),
    (["--repoint-printers"], "go with --migrate"),
    (["--trust-cert", HEX], "go with --migrate"),
    (["--migrate", "--trust-cert", "nothex"], "64 hex digits"),
    (["--migrate", "--trust-cert", "ab" * 31], "64 hex digits"),
    (["--migrate", "--mode", "server"], "no other install option"),
])
def test_answer_flags_belong_to_migrate_and_are_checked(box, args, text):
    if "--migrate" not in args:
        write_settings(box.etc, backend="native", modules={"server": True})      # a Hub that has moved: the refusal has nothing to say, the flag check does
    rc, out, err = sh(box, *args)
    assert rc != 0 and text in err and not any(c.startswith("systemd-run") for c in calls(box))


@unix
def test_get_sh_forwards_migrate_and_the_answer_flags(tmp_path):
    """get.sh's fixed flag list: the new flags reach install.sh in order (its download is replaced by a stub)."""
    text = GET_SH.read_text(encoding="utf-8")
    case = text[text.index("    while [ $# -gt 0 ]; do"):text.index("    [ \"$(id -u)\" -eq 0 ]")]
    script = tmp_path / "args.sh"
    usage_fn = re.search(r"\b(\w+_usage)\b", case)[1]  # the function get.sh calls on a bad flag
    script.write_text(usage_fn + "() { echo usage; exit 2; }\nrun() {\n    local version='' token_file='' repo='' api=''\n    local -a pass=()\n"
                      + case + '    printf "%s\\n" "${pass[@]}"\n}\nrun "$@"\n')
    p = subprocess.run([BASH, str(script), "--version", "0.8.0", "--migrate", "--import-anyway", "--trust-cert", HEX,
                        "--repoint-printers"], capture_output=True, text=True, timeout=30)
    assert p.returncode == 0 and p.stdout.split() == ["--migrate", "--import-anyway", "--trust-cert", HEX, "--repoint-printers"]
    p = subprocess.run([BASH, str(script), "--trust-cert"], capture_output=True, text=True, timeout=30)
    assert p.returncode == 2


@unix
def test_get_sh_and_install_sh_are_valid_bash():
    for f in (GET_SH, INSTALL_SH):
        assert subprocess.run([BASH, "-n", str(f)], capture_output=True).returncode == 0


def _function(name: str, end: str) -> str:
    """The text of install.sh from `name() {` up to the comment line starting `end`."""
    text = INSTALL_SH.read_text(encoding="utf-8")
    a = text.index(f"{name}() {{")
    return text[a:text.index(end, a)]


@pytest.fixture
def harness(box):
    """The unit's wrapper and the work functions of install.sh, cut out and run as a script of their own."""
    def make(body: str) -> Path:
        f = box.mroot / "0.8.0" / "install.sh"
        f.parent.mkdir(parents=True, exist_ok=True)
        funcs = "\n".join([_function("tell", "add_trust"), _function("pf_check", "migrate_phase"),
                           _function("migrate_phase", "# `--migrate-steps` after"),
                           _function("migrate_finish", "# Service accounts need"),
                           _function("preparation_done", "# Only these parsed values"),
                           _function("migrate_kill_tree", "# `--migrate-run`, the unit"),
                           _function("migrate_run", "# `--migrate-steps` before"),
                           _function("migrate_before_install", "MODE=\"\"\n")])
        owner = INSTALL_SH.read_text(encoding="utf-8")
        flags = box.root / "migration_flags.py"      # the owner's own check of the flags the shell side asks for
        flags.write_text("import sys" + "".join(
            chr(10) + owner[owner.index(f"def {name}("):owner.index(f"def {after}(")]
            for name, after in (("require", "prctl"), ("migration_flags", "named"))) + "migration_flags(sys.argv[1:])\n")
        f.write_text(f'''#!/bin/bash
set -euo pipefail
say() {{ printf '\\n==> %s\\n' "$*"; }}
die() {{ printf 'error: %s\\n' "$*" >&2; exit 1; }}
SELF_DIR=$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)
MIGRATE_PREFLIGHT="{PREFLIGHT}"
SAVED_ETC="$SPOOLWARDEN_ETC"; STATE_DIR="$SPOOLWARDEN_STATE"; OPT_DIR="$SPOOLWARDEN_OPT"; LIB_DIR="$SPOOLWARDEN_LIB"
MIGRATE_ROOT="$SPOOLWARDEN_MIGRATE_ROOT"; MIGRATE_LOG="$SPOOLWARDEN_MIGRATE_LOG"
HUB_CLI="$BOX_ROOT/bin/hubcli"; VENV="$BOX_ROOT/venv"
MIGRATE_FLAGS=({os.environ.get("HARNESS_FLAGS", "")})
INSTALL_ROLE=early
request_phase() {{             # the installer's owner, which runs the named command of a phase (test_datastore_wiring.py runs the real one)
    local phase=$1; shift
    case $phase in
        switch) "{sys.executable}" -I "{flags}" "$@" && "$HUB_CLI" update-migrate run "$@" || exit 1 ;;
        apply) "$HUB_CLI" modules apply || exit 1 ;;
        finished|complete) echo "phase $phase" >> "$BOX_LOG" ;;
        *) die "unexpected phase $phase" ;;
    esac
}}
{funcs}
{body}
''')
        return f
    return make


def _stub(box, name: str, body: str) -> None:
    f = box.bin / name
    f.write_text(f"#!/bin/bash\n{body}\n")
    f.chmod(0o755)


def _wrapper(box, harness, *, phase: int, rc: int):
    """Run migrate_run with a `--migrate-steps` that ends at `phase` with status `rc`."""
    body = f'''case "${{1:-}}" in
  --migrate-steps) echo "work output"; printf '%s\\n' {phase} > "$SELF_DIR/.phase"
                   printf 'a.service\\nb.service\\n' > "$SELF_DIR/.stopped-services"; printf 't.timer\\n' > "$SELF_DIR/.stopped-timers"
                   exit {rc} ;;
  *) migrate_run ;;
esac'''
    f = harness(body)
    _stub(box, "hubcli", 'echo "cli $*" >> "$BOX_LOG"')
    box.mlog.write_text("earlier run\n")
    p = subprocess.run([BASH, str(f), "--migrate-run"], capture_output=True, text=True, timeout=60, env=box.env)
    return p, box.mlog.read_text().splitlines()


@unix
def test_wrapper_failure_before_the_program_install_restarts_the_stopped_units_and_ends_on_the_rerun_line(box, harness):
    p, log = _wrapper(box, harness, phase=2, rc=1)
    assert p.returncode == 1 and log[-1].startswith("Migration failed: nothing was changed") and pf.MIGRATE_LINE in log[-1]
    assert "work output" in log and p.stdout.rstrip().splitlines()[-1] == log[-1]
    started = [c for c in calls(box) if c.startswith("systemctl start")]
    assert started == ["systemctl start a.service", "systemctl start b.service", "systemctl start t.timer"]
    assert not box.mroot.exists() or not (box.mroot / "0.8.0").exists()                      # the folder goes at the end
    assert not any(c.startswith("cli") for c in calls(box))


@unix
def test_wrapper_failure_after_the_program_install_with_spoolman_in_the_settings_ends_on_the_way_back(box, harness):
    p, log = _wrapper(box, harness, phase=5, rc=1)
    assert p.returncode == 1 and log[-1] == f"Migration failed. {OLD_LINE}"
    assert "cli update-migrate recover" in calls(box)
    assert not any(c.startswith("systemctl start") for c in calls(box))                      # fails closed: nothing is started


@unix
def test_wrapper_failure_with_native_in_the_settings_is_never_reverted(box, harness):
    write_settings(box.etc, backend="native", modules={"server": True})
    p, log = _wrapper(box, harness, phase=6, rc=1)
    assert p.returncode == 1 and log[-1].endswith("sudo spoolwarden modules apply") and "0.7.7" not in log[-1]
    assert "journalctl -xe" in log[-1]                      # R-A5: the stub program has no `update-migrate failing`: no unit is named
    assert not any(c.startswith(("systemctl start", "systemctl stop", "systemctl enable", "systemctl disable")) for c in calls(box))


@unix
def test_wrapper_success_ends_on_the_finished_line_and_removes_its_folder(box, harness):
    write_settings(box.etc, backend="native", modules={"server": True})
    p, log = _wrapper(box, harness, phase=6, rc=0)
    assert p.returncode == 0 and log[-1].startswith("Migration finished") and log[0] == "earlier run"
    assert "phase complete" in calls(box)                   # the owner is told, so that it lets the lock go
    assert not (box.mroot / "0.8.0").exists()


@unix
def test_the_unit_is_started_with_kill_mode_mixed(box):
    rc, out, err = sh(box, "--migrate")
    run = next(c for c in calls(box) if c.startswith("systemd-run"))
    assert rc == 0 and "-p KillMode=mixed" in run


@unix
@pytest.mark.parametrize("phase, restarted", [(1, True), (2, True), (3, True), (4, False), (5, False), (6, False)])
def test_sigterm_to_the_unit_ends_the_steps_runs_the_failure_rule_and_writes_the_outcome(box, harness, phase, restarted):
    """A `systemctl stop` or a shutdown (KillMode=mixed: only this script gets the signal), in each phase group."""
    f = harness(f'''case "${{1:-}}" in
  --migrate-steps) printf '%s\\n' {phase} > "$SELF_DIR/.phase"
                   printf 'a.service\\nb.service\\n' > "$SELF_DIR/.stopped-services"; printf 't.timer\\n' > "$SELF_DIR/.stopped-timers"
                   : > "$BOX_ROOT/steps-running"; sleep 60; echo "not reached" ;;
  *) migrate_run ;;
esac''')
    _stub(box, "hubcli", 'echo "cli $*" >> "$BOX_LOG"')
    box.mlog.write_text("earlier run\n")
    p = subprocess.Popen([BASH, str(f), "--migrate-run"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=box.env)
    try:
        deadline = time.time() + 20
        while not (box.root / "steps-running").exists() and time.time() < deadline:
            time.sleep(0.05)
        assert (box.root / "steps-running").exists()
        p.send_signal(signal.SIGTERM)
        out, err = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            p.kill()
    log = box.mlog.read_text().splitlines()
    assert p.returncode == 1 and log[-1].startswith("Migration failed") and "not reached" not in out
    started = [c for c in calls(box) if c.startswith("systemctl start")]
    if restarted:
        assert started == ["systemctl start a.service", "systemctl start b.service", "systemctl start t.timer"]
        assert "cli update-migrate recover" not in calls(box)
    else:
        assert started == [] and "cli update-migrate recover" in calls(box)
    assert not (box.mroot / "0.8.0").exists()                                                # the folder goes at the end


@unix
def test_the_unit_script_refuses_to_run_outside_its_own_folder(box, harness):
    f = harness('migrate_run')
    other = box.root / "elsewhere.sh"
    shutil.copy(f, other)
    p = subprocess.run([BASH, str(other), "--migrate-run"], capture_output=True, text=True, timeout=30, env=box.env)
    assert p.returncode == 1 and "install.sh --migrate" in p.stderr and other.exists()


@unix
def test_steps_before_the_install_run_in_order_and_stop_at_the_first_refusal(box, harness):
    _stub(box, "hubcli", 'echo "cli $*" >> "$BOX_LOG"')
    _stub(box, "python3", 'echo "python3 $*" >> "$BOX_LOG"; [ "$3" = check ] && exit "${BOX_CHECK_RC:-0}"; exit 0')
    (box.root / "venv" / "bin").mkdir(parents=True)
    # the 0.7.7 program's own listing, faked: the snippet in install.sh runs against a fake `updates._units`
    pkg = box.root / "fakepkg" / "spoolwarden"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "config.py").write_text("def load():\n    return {}\n")
    (pkg / "updates.py").write_text(
        "def _units(cfg):\n    return ['hub.service', 'spoolman.service', 'web.service'], ['t.timer']\n"
        "def current_version():\n    return '0.7.7'\n"
        "def _write_state(**changes):\n"
        f"    open({str(box.root / 'state-written')!r}, 'a').write(repr(changes) + chr(10))\n")
    py = box.root / "venv" / "bin" / "python"
    py.write_text(f'#!/bin/bash\nPYTHONPATH="{box.root}/fakepkg" exec {sys.executable} -c "$3"\n')
    py.chmod(0o755)
    f = harness("migrate_before_install")
    # a stub python3 is only for the check; the listing runs through the fake venv python
    p = subprocess.run([BASH, str(f)], capture_output=True, text=True, timeout=60, env=box.env)
    assert p.returncode == 0, p.stderr
    log = calls(box)
    assert log[0].startswith("python3 -I ") and " check --etc " in log[0] and f"--lib {box.lib}" in log[0]
    assert f"--release-dir {box.mroot}/0.8.0" in log[0]      # F-06b-4: the space check sizes the program install from the release
    assert log[1] == "cli backup create"
    assert log[2:] == ["systemctl stop t.timer", "systemctl stop hub.service web.service"]       # spoolman.service stays up
    assert (box.mroot / "0.8.0" / ".phase").read_text().strip() == "3"      # phase 4 is written later, see the order test
    # F-07-1: the installed version is recorded as `previous` before the program install (phase 4), so a cut in it prints
    # the `get.sh --version 0.7.7` line; the same state the wrapper and `updates.half_install` read
    assert (box.root / "state-written").read_text().splitlines() == ["{'previous': '0.7.7'}"]
    box.log.unlink()
    (box.root / "state-written").unlink()
    p = subprocess.run([BASH, str(f)], capture_output=True, text=True, timeout=60, env={**box.env, "BOX_CHECK_RC": "1"})
    assert p.returncode == 1 and "refused" in p.stderr
    assert [c for c in calls(box) if c.startswith("cli") or c.startswith("systemctl")] == []     # no backup, nothing stopped
    assert (box.mroot / "0.8.0" / ".phase").read_text().strip() == "1"
    assert not (box.root / "state-written").exists()                                              # a refused run records nothing


def test_phase_4_is_written_just_before_the_first_step_that_replaces_program_files():
    """a failure in `apt-get` (the dpkg lock) or `pip install --upgrade pip` happens with the 0.7.7 program untouched, so
    the failure rule must still see a phase below 4: it starts the stopped units again and says that nothing was changed."""
    text = INSTALL_SH.read_text(encoding="utf-8")
    before = text[text.index("migrate_before_install() {"):text.index('\nMODE=""\n')]
    assert "migrate_phase 3" in before and "migrate_phase 4" not in before
    main = text[text.index("[ \"$MIGRATE\" -ne 3 ] || migrate_before_install"):]
    at = main.index('[ "$MIGRATE" -ne 3 ] || migrate_phase 4')
    for earlier in ('apt-get -o DPkg::Lock::Timeout="$DPKG_LOCK_TIMEOUT" update', 'install -y python3-venv curl'):
        assert main.index(earlier) < at, earlier
    for later in ('rm -rf "$VENV"', 'pip install -q --upgrade pip', "install_program" + chr(10)):
        assert at < main.index(later), later
    assert main.count("migrate_phase 4") == 1
    probe = main.index("    migrate_pip_probe\n")                          # the first pip step: before phase 4 and the marker
    assert main.index('install -y python3-venv curl') < probe < at
    assert main.count("    migrate_pip_probe\n") == 1


def _wheel(path: Path, name: str, version: str, requires: str = "", lock: str = "") -> Path:
    """A real pure-Python wheel at `path`: `requires` is the dependency of its `station` extra, `lock` the pins file of the release."""
    dist = f"{name}-{version}.dist-info"
    meta = f"Metadata-Version: 2.1{chr(10)}Name: {name}{chr(10)}Version: {version}{chr(10)}"
    if requires:
        meta += f"Provides-Extra: station{chr(10)}Requires-Dist: {requires} ; extra == 'station'{chr(10)}"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{dist}/METADATA", meta)
        z.writestr(f"{dist}/WHEEL", f"Wheel-Version: 1.0{chr(10)}Generator: test{chr(10)}Root-Is-Purelib: true{chr(10)}Tag: py3-none-any{chr(10)}")
        z.writestr(f"{dist}/RECORD", "")
        z.writestr(f"{name}/__init__.py", "")
        if lock:
            z.writestr(f"{name}-{version}/enterprise-requirements.txt", lock)
    return path


def _probe_run(box, tmp_path, *, pins: str = "", index: dict | None = None, shell: str = ""):
    """`migrate_pip_probe` cut out of install.sh (with the pin reader when the script has one) and run against a real pip:
    the release wheel needs `probedep` for its `station` extra, which only the given environment can supply."""
    wheel = _wheel(tmp_path / "spoolwarden-0.8.0-py3-none-any.whl", "spoolwarden", "0.8.0", "probedep", pins)
    text = INSTALL_SH.read_text(encoding="utf-8")
    funcs = [_function("program_pins", "install_program() {")] if "program_pins() {" in text else []
    funcs.append(_function("migrate_pip_probe", "# `--migrate`, the terminal side"))
    script = tmp_path / "probe.sh"
    script.write_text("#!/bin/bash" + chr(10) + "set -euo pipefail" + chr(10)
                      + "die() { printf 'error: %s' \"$*\" >&2; exit 1; }" + chr(10)
                      + f"OPT_DIR={box.opt}; WHEEL={wheel}; STUB_WHEEL=''" + chr(10) + shell + chr(10) + chr(10).join(funcs) + chr(10) + "migrate_pip_probe" + chr(10))
    env = {**box.env, "PIP_RETRIES": "0", "PIP_TIMEOUT": "5", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_CACHE_DIR": str(tmp_path / "cache"), **(index or {})}
    box.opt.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([BASH, str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
    return proc, wheel


def _left_over(box) -> list[str]:
    """The scratch folders the probe left in the program folder."""
    return sorted(n.name for n in box.opt.glob(".probe.*"))


@unix
def test_the_download_probe_fails_with_the_package_index_out_of_reach(box, tmp_path):
    """a real pip against a closed port: the run ends before phase 4 with nothing changed and no scratch folder left."""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    proc, _ = _probe_run(box, tmp_path, index={"PIP_INDEX_URL": f"http://127.0.0.1:{closed}/simple/"})
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 1 and "nothing was changed" in err, (out, err)
    assert _left_over(box) == [] and not list(tmp_path.rglob(".phase"))


@unix
def test_the_download_probe_passes_with_every_package_at_hand_and_holds_to_the_pins(box, tmp_path):
    """the dependency of the extra is fetched at the version the release's lock pins, not the newest; the folder is gone."""
    links = tmp_path / "links"
    links.mkdir()
    _wheel(links / "probedep-1.0-py3-none-any.whl", "probedep", "1.0")
    _wheel(links / "probedep-2.0-py3-none-any.whl", "probedep", "2.0")
    held = {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(links)}
    proc, _ = _probe_run(box, tmp_path, pins=f"probedep==1.0{chr(10)}", index=held)
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 0, (out, err)
    assert _left_over(box) == []


@unix
@pytest.mark.parametrize("migrate, python, dependency, passes", [
    (0, "Python 3.12.3", True, True), (0, "Python 3.12.3", False, False),
    (0, "Python 3.13.0", True, False), (3, "Python 3.12.3", True, False)])
def test_the_probe_with_the_index_away_asks_the_installed_venv(box, tmp_path, migrate, python, dependency, passes):
    """without `--migrate`, a venv that stays and has every package needs no index."""
    venv = box.root / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    if dependency:
        dep = _wheel(tmp_path / "probedep-1.0-py3-none-any.whl", "probedep", "1.0")
        subprocess.run([str(venv / "bin" / "python"), "-m", "pip", "install", "-q", "--no-index", str(dep)], check=True)
    mark = box.root / "marker"
    mark.write_text("spoolwarden-0.7.7.whl" + chr(10) + "Python 3.12.3" + chr(10))
    shell = (f"MIGRATE={migrate}; VENV={venv}; " + "FK" + f"_MARKER={mark}; PYVER='{python}'" + chr(10)
             + _function("venv_stays", "prepare_install() {"))
    proc, _ = _probe_run(box, tmp_path, index=_closed_index(tmp_path), shell=shell)
    out, err = proc.communicate(timeout=180)
    assert (proc.returncode == 0) is passes, (out, err)
    assert ("already installed" in out) if passes else ("nothing was changed" in err)
    assert _left_over(box) == []


def _whole_program(box, tmp_path, *, marker: bool = True):
    """The stage as an install over a native Hub: real wheels, the whole preparation; before the installer's owner
    the script ends with `PAST`. Returns the marker."""
    text = INSTALL_SH.read_text(encoding="utf-8")
    name = "filament" + "-kit"  # the installed folders' name
    for old, new in ((f"\nOPT=/opt/{name}\n", f"\nOPT={box.opt}\n"),
                     (f"/var/backups/{name}", str(box.root / "backups")),
                     (f"\nETC=/etc/{name}\n", f"\nETC={box.etc}\n"),
                     (f"\nSTATE=/var/lib/{name}\n", f"\nSTATE={box.state}\n"),
                     ('\nprepare_install "$@"\n[ -d ', '\nprepare_install "$@"\necho PAST; exit 0\n[ -d ')):
        assert old in text, old
        text = text.replace(old, new)
    (box.stage / "install.sh").write_text(text, encoding="utf-8")
    _wheel(box.stage / "spoolwarden-0.8.0-py3-none-any.whl", "spoolwarden", "0.8.0", "probedep")
    stub = "filament" + "_kit"
    _wheel(box.stage / f"{stub}-0.8.0-py3-none-any.whl", stub, "0.8.0")
    _stub(box, "apt-get", "exit 0")
    write_settings(box.etc, backend="native", modules={"server": True})
    (box.opt / "venv").mkdir(parents=True, exist_ok=True)
    (box.opt / "venv" / "kept").write_text("program")
    mark = box.opt / (".fk" + "-installed")
    if marker:
        mark.write_text("spoolwarden-0.7.7.whl\nPython 3.12.3\n")
    return mark


def _closed_index(tmp_path) -> dict:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    return {"PIP_INDEX_URL": f"http://127.0.0.1:{closed}/simple/", "PIP_RETRIES": "0", "PIP_TIMEOUT": "5",
            "PIP_CONFIG_FILE": os.devnull, "PIP_CACHE_DIR": str(tmp_path / "cache")}


@unix
def test_install_over_a_whole_program_with_the_index_away_changes_nothing(box, tmp_path):
    """0.8.2's updater sets no variable: the new install.sh asks before the marker is touched."""
    mark = _whole_program(box, tmp_path)
    before = mark.read_text()
    rc, out, err = sh(box, env=_closed_index(tmp_path))
    assert rc == 1 and "nothing was changed" in err and "PAST" not in out, (out, err)
    assert mark.read_text() == before and (box.opt / "venv" / "kept").read_text() == "program"
    assert _left_over(box) == []


@unix
@pytest.mark.parametrize("marker, checked", [(False, ""), (True, "1")])
def test_no_probe_without_a_marker_or_after_the_updaters_check(box, tmp_path, marker, checked):
    _whole_program(box, tmp_path, marker=marker)
    rc, out, err = sh(box, env={**_closed_index(tmp_path), "SPOOLWARDEN_PROGRAM_CHECKED": checked})
    assert rc == 0 and "PAST" in out, (out, err)


@unix
def test_install_over_a_whole_program_on_a_full_disk_is_refused_before_the_download(box, tmp_path):
    mark = _whole_program(box, tmp_path)
    _stub(box, "df", 'printf "Filesystem 1024-blocks Used Available Capacity Mounted\\nx 9 9 2048 99%% /\\n"')
    rc, out, err = sh(box, env=_closed_index(tmp_path))
    assert rc == 1 and "2 MB free" in err and "MB needed; nothing was changed" in err, (out, err)
    assert "pip could not download" not in err and mark.is_file()


@unix
def test_the_download_probe_leaves_no_scratch_folder_when_it_is_killed(box, tmp_path):
    """a TERM to the run (the unit stops it) while pip waits on the index: the folder is removed."""
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    srv.settimeout(90)
    proc, _ = _probe_run(box, tmp_path, index={"PIP_INDEX_URL": f"http://127.0.0.1:{srv.getsockname()[1]}/simple/", "PIP_TIMEOUT": "60"})
    try:
        conn, _ = srv.accept()                      # pip is downloading now and gets no answer
        assert _left_over(box) != []
        os.killpg(proc.pid, signal.SIGTERM)         # the tree, as the migration's own kill does
        proc.communicate(timeout=60)
        conn.close()
    finally:
        srv.close()
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert _left_over(box) == []


@unix
def test_a_failure_in_the_package_install_restarts_the_stopped_units_and_names_the_rerun_line(box, harness):
    """the steps end at phase 3 (what `migrate_before_install` now leaves) when `apt-get` or `pip` fails."""
    p, log = _wrapper(box, harness, phase=3, rc=1)
    assert p.returncode == 1 and log[-1].startswith("Migration failed: nothing was changed") and pf.MIGRATE_LINE in log[-1]
    assert [c for c in calls(box) if c.startswith("systemctl start")] == ["systemctl start a.service", "systemctl start b.service", "systemctl start t.timer"]
    assert not any(c.startswith("cli") for c in calls(box))          # `update-migrate recover` does not exist in 0.7.7: never run


@unix
def test_steps_after_the_install_check_again_then_run_apply_then_clear_the_state(box, harness):
    os.environ["HARNESS_FLAGS"] = f"--import-anyway --trust-cert {HEX}"
    try:
        _stub(box, "hubcli", 'echo "cli $*" >> "$BOX_LOG"; [ "$1 $2" = "update-migrate run" ] && exit "${BOX_RUN_RC:-0}"; exit 0')
        _stub(box, "python3", 'echo "python3 $*" >> "$BOX_LOG"; exit 0')
        f = harness("migrate_finish")
        p = subprocess.run([BASH, str(f)], capture_output=True, text=True, timeout=60, env=box.env)
        assert p.returncode == 0, p.stderr
        log = calls(box)
        assert "check" in log[0] and "--after-install" in log[0] and f"--trust-cert {HEX}" in log[0]
        assert log[1:] == [f"cli update-migrate run --import-anyway --trust-cert {HEX}", "cli modules apply", "cli update-migrate finish", "phase finished"]
        assert (box.mroot / "0.8.0" / ".phase").read_text().strip() == "6"
        box.log.unlink()
        p = subprocess.run([BASH, str(f)], capture_output=True, text=True, timeout=60, env={**box.env, "BOX_RUN_RC": "1"})
        assert p.returncode == 1 and "cli modules apply" not in calls(box)                       # a failed switch is not applied
    finally:
        os.environ.pop("HARNESS_FLAGS", None)


# ---------------------------------------------------------------- the 0.8.0 side (importers faked)

@pytest.fixture
def server_env(tmp_path, monkeypatch):
    """The server package against throwaway folders, with NI-5's importer interfaces replaced by fakes."""
    um = pytest.importorskip("spoolwarden.update_migration", reason="the server package needs its dependencies here")
    from spoolwarden import config, datastore_mode as dm, inventory_migration, updates, work_admission
    # The root suite does not inherit the server suite's temporary HOME authority.
    record = tmp_path / dm.RECORD_NAME
    record.write_bytes(dm.render(dm.Record(mode=dm.HOME, changed_at="2026-01-01T00:00:00Z", release="test")))
    monkeypatch.setattr(dm, "record_path", lambda: record)
    dm.forget_cache()
    for n in ("etc", "state", "bk", "opt"):
        (tmp_path / n).mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "bk"))
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    (tmp_path / "opt" / "releases").mkdir()
    env = argparse.Namespace(um=um, config=config, im=inventory_migration, updates=updates, calls=[], tmp=tmp_path)
    marker = tmp_path / "spoolman-marker"  # the file the Hub wrote when it installed its own Spoolman
    marker.write_text("")
    env.real_marker = inventory_migration.SOURCE_MARKER  # the Hub's own marker path, before the test one
    monkeypatch.setattr(inventory_migration, "SOURCE_MARKER", marker)
    env.marker = marker

    class LegacyConfig:
        """config.py as the update sees it: the saved 0.7.7 file also holds `modules.spoolman` (this program refuses to
        save it, so it is added on read)."""

        def __getattr__(self, name):
            return getattr(config, name)

        def load_raw(self):
            raw = config.load_raw()
            mods = raw.get("modules")
            legacy = isinstance(mods, dict) and env.legacy_spoolman and raw.get("inventory_backend") == "spoolman"
            return {**raw, "modules": {**mods, "spoolman": True}} if legacy else raw

    env.legacy_spoolman = True  # False: the saved file has the Spoolman module off
    monkeypatch.setattr(um, "config", LegacyConfig())

    class Source:
        def __init__(self, kind, label="x", url=None):
            self.kind, self.label, self.url = kind, label, url

    class Answers:
        def __init__(self, import_anyway=False, trust_cert=None, repoint_printers=False):
            self.import_anyway, self.trust_cert, self.repoint_printers = import_anyway, trust_cert, repoint_printers

    def fake(name):
        def inner(*a, **kw):
            env.calls.append((name, a, kw))
            return env.results.get(name, name + "-result")
        return inner

    env.real_sources = inventory_migration.sources  # the console's list of sources, before the fakes
    env.results = {"cleanup_at_start": ["set a store aside"], "sources": [Source("managed", url="http://127.0.0.1:7912")]}
    for name in ("capture", "stage", "cutover", "cleanup_at_start", "sources", "read_report", "refresh_printers_pending",
                 "add_report_notes", "prepare_native_folder"):
        monkeypatch.setattr(inventory_migration, name, fake(name), raising=False)
    monkeypatch.setattr(inventory_migration, "Source", Source, raising=False)
    monkeypatch.setattr(inventory_migration, "Answers", Answers, raising=False)
    monkeypatch.setattr(um.steps, "Steps", lambda n: argparse.Namespace(next=lambda text: env.calls.append(("step", text, None))))
    held = []

    class Lease:
        def __init__(self, path, exclusive):
            self.path, self.exclusive = path, exclusive

        def __enter__(self):
            held.append((self.path.name, self.exclusive))
            env.calls.append(("lease", self.path.name, self.exclusive))

        def __exit__(self, *a):
            env.calls.append(("release", self.path.name, None))

    monkeypatch.setattr(work_admission, "lease", lambda path, exclusive=False: Lease(path, exclusive))
    env.Source = Source
    return env


def save_settings(env, *, url="http://127.0.0.1:7912", modules=None, **extra):
    cfg = env.config.load()
    cfg.update({"inventory_backend": "spoolman", "spoolman_url": url, **extra})
    cfg["modules"] = modules or {n: n in {"server", "spoolman"} for n in env.um.modules.MODULES}
    env.config.save(cfg)


def test_run_cleans_reads_stages_and_cuts_over_in_order_under_both_leases(server_env):
    e = server_env
    save_settings(e)
    e.um.run(e.um.Flags(import_anyway=True, trust_cert="ab" * 32), out=lambda t: e.calls.append(("out", t, None)))
    kinds = [c[0] for c in e.calls if c[0] not in ("step", "out")]
    assert kinds == ["lease", "prepare_native_folder", "lease", "cleanup_at_start", "capture", "stage", "cutover", "release", "release"]
    leases = [c for c in e.calls if c[0] == "lease"]
    assert leases[0][1:] == ("printer-work.lock", True) and leases[1][1].endswith(".admission-lock") and leases[1][2] is True
    assert ("out", "set a store aside", None) in e.calls
    capture = next(c for c in e.calls if c[0] == "capture")
    assert capture[1][0].kind == "managed"
    answers = capture[1][1]
    assert (answers.import_anyway, answers.trust_cert, answers.repoint_printers) == (True, "ab" * 32, False)
    assert next(c for c in e.calls if c[0] == "stage")[1] == ("capture-result",)
    cut = next(c for c in e.calls if c[0] == "cutover")
    assert cut[1][0] == "stage-result" and cut[2]["units"] == [e.im.HUB] and cut[2]["policy"] is None and callable(cut[2]["step"])


def test_a_run_refused_for_a_busy_printer_makes_no_user_and_no_folder(server_env, monkeypatch):
    from spoolwarden import work_admission

    e = server_env

    def busy(path, exclusive=False):
        raise work_admission.WorkBusy("a print is running")

    monkeypatch.setattr(work_admission, "lease", busy)
    save_settings(e)
    with pytest.raises(Exception):
        e.um.run(e.um.Flags(), out=lambda t: None)
    assert not [c for c in e.calls if c[0] == "prepare_native_folder"]


def test_recover_makes_no_user_and_no_folder_and_skips_the_inventory_lock_without_one(server_env):
    e = server_env
    save_settings(e)
    e.um.recover(out=lambda t: None)
    assert not [c for c in e.calls if c[0] == "prepare_native_folder"]
    assert [c[1] for c in e.calls if c[0] == "lease"] == ["printer-work.lock"]


def test_run_builds_the_native_candidate_with_both_url_keys_and_no_spoolman_module(server_env):
    e = server_env
    save_settings(e, modules={n: n in {"server", "spoolman", "web"} for n in e.um.modules.MODULES}, native_moonraker={"x": 1},
                  web={"public_url": "https://hub.example.net/spoolwarden", "lan": ["192.0.2.0/24"]})
    e.um.run(e.um.Flags(), out=lambda t: None)
    cut = next(c for c in e.calls if c[0] == "cutover")
    raw, candidate = cut[1][1], cut[1][2]
    assert raw["inventory_backend"] == "spoolman" and candidate["inventory_backend"] == "native"
    from spoolwarden.inventory_backends import NATIVE_URL
    assert candidate["spoolman_url"] == NATIVE_URL == candidate["inventory_url"]
    assert not candidate["modules"].get("spoolman") and candidate["modules"]["server"]
    assert "native_moonraker" not in candidate
    assert cut[2]["units"] == [e.im.HUB, e.im.WEB]


def test_a_managed_source_gets_the_listener_policy_for_its_klipper_printers(server_env, monkeypatch):
    e = server_env
    save_settings(e)
    from spoolwarden import moonraker_takeover
    from spoolwarden.bridge import registry
    printer = registry.Printer(serial="v1", name="Voron", family="klipper", host="10.0.0.5", configured=True)
    monkeypatch.setattr(registry, "load", lambda: {"v1": printer, "b1": registry.Printer(serial="b1")})
    seen = {}
    policy = argparse.Namespace(config=lambda: {"listen": "0.0.0.0"})
    monkeypatch.setattr(moonraker_takeover, "for_printers",
                        lambda cfg, printers: seen.setdefault("p", sorted(printers)) and (policy, ()), raising=False)
    e.um.run(e.um.Flags(), out=lambda t: None)
    cut = next(c for c in e.calls if c[0] == "cutover")
    assert seen["p"] == ["v1"] and cut[2]["policy"] is policy and cut[1][2]["native_moonraker"] == {"listen": "0.0.0.0"}


def test_a_url_source_gets_the_policy_only_with_repoint_printers(server_env, monkeypatch):
    e = server_env
    e.results["sources"] = [e.Source("url", url="http://192.0.2.5:7912")]
    save_settings(e, url="http://192.0.2.5:7912")
    from spoolwarden import moonraker_takeover
    from spoolwarden.bridge import registry
    monkeypatch.setattr(registry, "load", lambda: {"v1": registry.Printer(serial="v1", family="klipper", configured=True)})
    policy = argparse.Namespace(config=lambda: {})
    monkeypatch.setattr(moonraker_takeover, "for_printers", lambda cfg, printers: (policy, ()), raising=False)
    e.um.run(e.um.Flags(), out=lambda t: None)
    assert next(c for c in e.calls if c[0] == "cutover")[2]["policy"] is None
    e.calls.clear()
    e.um.run(e.um.Flags(repoint_printers=True), out=lambda t: None)
    assert next(c for c in e.calls if c[0] == "cutover")[2]["policy"] is policy


def _klipper_off_hub(monkeypatch, *, reasons):
    """Two registered Klipper printers; `reasons` says what each reports (elsewhere / none / unreachable). The writes are recorded."""
    from spoolwarden import moonraker_takeover as takeover
    from spoolwarden.bridge import registry
    printers = {pid: registry.Printer(serial=pid, name=pid.upper(), family="klipper", host="10.0.0.5", configured=True) for pid in reasons}
    monkeypatch.setattr(registry, "load", lambda: printers)
    monkeypatch.setattr(takeover, "printers_off_hub",
                        lambda cfg, **kw: [takeover.OffHub(pid, pid.upper(), None, why) for pid, why in reasons.items()])
    written = []

    def point(chosen, policy, *, write, every=False):
        written.append((sorted(chosen), write))
        return tuple(chosen), (), ()

    monkeypatch.setattr(takeover, "point_at_hub", point)
    return written


def test_repoint_printers_writes_the_address_of_the_printers_on_another_inventory_only_when_asked(server_env, monkeypatch):
    """B-S5: the plan has the update repoint the printers of a separate inventory (NATIVE-INSTALL-PLAN.md:7, :614, :847)."""
    e = server_env
    e.results["sources"] = [e.Source("url", url=SEPARATE_URL)]
    save_settings(e, url=SEPARATE_URL)
    written = _klipper_off_hub(monkeypatch, reasons={"v1": "elsewhere", "v2": "unreachable", "v3": "none"})
    policy = argparse.Namespace(config=lambda: {})
    monkeypatch.setattr(e.um, "listener_policy", lambda cfg, source, flags: policy)
    monkeypatch.setattr(e.im, "refresh_printers_pending", lambda: e.calls.append(("refresh", None, None)), raising=False)
    said = []
    e.um.run(e.um.Flags(), out=said.append)
    assert written == [] and not any(c[0] == "refresh" for c in e.calls)
    e.um.run(e.um.Flags(repoint_printers=True), out=said.append)
    assert written == [(["v1"], True)] and ("refresh", None, None) in e.calls       # v2 (unreachable) is named, not written
    assert "1 printers now report to this Hub." in said
    cut = [i for i, c in enumerate(e.calls) if c[0] == "cutover"][-1]
    assert [i for i, c in enumerate(e.calls) if c[0] == "refresh"][-1] > cut          # only after the commit


def test_a_printer_that_cannot_be_written_is_named_with_the_line_to_set_and_the_update_still_ends_well(server_env, monkeypatch):
    e = server_env
    save_settings(e)
    from spoolwarden import moonraker_takeover as takeover
    _klipper_off_hub(monkeypatch, reasons={"v1": "elsewhere"})
    monkeypatch.setattr(takeover, "point_at_hub",
                        lambda chosen, policy, *, write, every=False: ((), (takeover.Instruction("v1", "V1", "[section] server: http://10.0.0.2:7000"),), ()))
    monkeypatch.setattr(e.um, "listener_policy", lambda cfg, source, flags: argparse.Namespace(config=lambda: {}))
    monkeypatch.setattr(e.im, "refresh_printers_pending", lambda: None, raising=False)
    said = []
    e.um.run(e.um.Flags(repoint_printers=True), out=said.append)
    assert "On V1, set: [section] server: http://10.0.0.2:7000" in said and said[-1] == "The settings now select the built-in inventory."


def _repoint_case(server_env, monkeypatch, *, addresses, reasons=None, policy_clients=("10.0.0.5",), writes=True):
    """One --repoint-printers run with the real `point_at_hub`: `addresses` maps each printer to what its name resolves to,
    `reasons` what printers_off_hub says (elsewhere by default). Returns (what was said, the report notes added, writes)."""
    import ipaddress
    from spoolwarden import moonraker_takeover as takeover, pairing
    from spoolwarden.bridge import registry
    e = server_env
    e.results["sources"] = [e.Source("url", url=SEPARATE_URL)]
    save_settings(e, url=SEPARATE_URL)
    reasons = reasons or {pid: "elsewhere" for pid in addresses}
    printers = {pid: registry.Printer(serial=pid, name=pid.upper(), family="klipper", host=f"{pid}.local", configured=True)
                for pid in addresses}
    monkeypatch.setattr(registry, "load", lambda: printers)
    monkeypatch.setattr(takeover, "printers_off_hub",
                        lambda cfg, **kw: [takeover.OffHub(pid, pid.upper(), "192.0.2.5:7000", why) for pid, why in reasons.items()])
    monkeypatch.setattr(takeover, "_addresses",
                        lambda printer: {ipaddress.IPv4Address(a) for a in addresses[printer.serial]})
    monkeypatch.setattr(pairing, "local_ips", lambda: ["10.0.0.2"])
    wrote = []
    monkeypatch.setattr(takeover, "_write_printer", lambda printer, ip, url: wrote.append((printer.serial, url)) or ("restarted" if writes else ""))
    policy = takeover.Policy.parse({"bind": "0.0.0.0", "clients": list(policy_clients)}) if policy_clients else None
    monkeypatch.setattr(e.um, "listener_policy", lambda cfg, source, flags: policy)
    monkeypatch.setattr(e.im, "refresh_printers_pending", lambda: None, raising=False)
    notes = []
    monkeypatch.setattr(e.im, "add_report_notes", lambda added: notes.extend(added), raising=False)
    said = []
    e.um.run(e.um.Flags(repoint_printers=True), out=said.append)
    assert said[-1] == "The settings now select the built-in inventory."      # nothing here fails the finished update
    return said, notes, wrote


def _restart_note() -> str:
    """The line that follows every printer left to set by hand."""
    from spoolwarden import moonraker_takeover as takeover
    return takeover.RESTART_NOTE


def _hub_line() -> str:
    """What each printer is told to set: the Hub's address on its network (10.0.0.2 in these tests)."""
    from spoolwarden import moonraker_takeover as takeover
    return f"[{takeover.SECTION}] server: http://10.0.0.2:{takeover.PORT}"


@pytest.mark.parametrize("addresses, reason", [
    ({"v1": ["10.0.0.5"], "v2": []}, "its address does not resolve"),
    ({"v1": ["10.0.0.5"], "v2": ["10.0.0.7", "10.0.0.8"]}, "its name resolves to several addresses"),
    ({"v1": ["10.0.0.5"], "v2": ["10.0.0.9"]}, "Klipper port does not admit"),
    ({"v1": ["10.0.0.5"], "v2": ["8.8.8.8"]}, "its address is not a private one"),
], ids=["unresolved", "ambiguous", "not-admitted", "not-private"])
def test_repoint_names_a_printer_it_cannot_resolve_or_admit_with_the_line_in_output_and_report(server_env, monkeypatch,
                                                                                               addresses, reason):
    """B-RN1: a printer left out is never silent; the one it could set is set."""
    said, notes, wrote = _repoint_case(server_env, monkeypatch, addresses=addresses)
    assert [w[0] for w in wrote] == ["v1"] and "1 printers now report to this Hub." in said
    named = [s for s in said if s.startswith("V2 was not set")]
    assert len(named) == 1 and reason in named[0]
    line = next(s for s in said if s.startswith("On V2, set: "))
    assert line == f"On V2, set: {_hub_line()}"                 # the Hub's address on its network, or its first one
    assert len(notes) == 2 and notes[0].startswith(server_env.um.HAND_NOTE + "V2: ") and reason in notes[0]
    assert notes[1] == _restart_note()
    assert notes[0].endswith(line.removeprefix("On V2, set: "))


def test_repoint_names_a_printer_whose_settings_could_not_be_written(server_env, monkeypatch):
    said, notes, wrote = _repoint_case(server_env, monkeypatch, addresses={"v1": ["10.0.0.5"]}, writes=False)
    assert [w[0] for w in wrote] == ["v1"] and _hub_line().endswith(wrote[0][1]) and "1 printers now report to this Hub." not in said
    assert "V1 was not set to report to this Hub: its Moonraker settings could not be written." in said
    assert f"On V1, set: {_hub_line()}" in said and notes == [
        f"{server_env.um.HAND_NOTE}V1: its Moonraker settings could not be written; on it, set: {_hub_line()}",
        _restart_note()]


def test_repoint_names_a_printer_that_cannot_be_reached_and_does_not_write_it(server_env, monkeypatch):
    said, notes, wrote = _repoint_case(server_env, monkeypatch, addresses={"v1": ["10.0.0.5"]}, reasons={"v1": "unreachable"})
    assert wrote == [] and "V1 was not set to report to this Hub: it could not be reached." in said
    assert f"On V1, set: {_hub_line()}" in said and len(notes) == 2 and notes[-1] == _restart_note()


def test_repoint_names_every_printer_when_no_printer_is_admitted(server_env, monkeypatch):
    """No policy at all (no printer resolved before the cutover): each printer still gets its line."""
    said, notes, wrote = _repoint_case(server_env, monkeypatch, addresses={"v1": [], "v2": ["10.0.0.7", "10.0.0.8"]},
                                       policy_clients=())
    assert wrote == [] and [s for s in said if s.startswith("On ")] == [f"On V1, set: {_hub_line()}", f"On V2, set: {_hub_line()}"]
    assert len(notes) == 3 and notes[-1] == _restart_note()


def test_repoint_names_every_printer_when_setting_them_fails(server_env, monkeypatch):
    from spoolwarden import moonraker_takeover as takeover

    def boom(*a, **k):
        raise takeover.TakeoverError("This Hub has no network address a printer can reach.")

    monkeypatch.setattr(takeover, "point_at_hub", boom)
    said, notes, wrote = _repoint_case(server_env, monkeypatch, addresses={"v1": ["10.0.0.5"], "v2": ["10.0.0.6"]})
    assert "V1 was not set to report to this Hub: the update could not set it." in said
    assert "V2 was not set to report to this Hub: the update could not set it." in said
    assert f"On V1, set: {_hub_line()}" in said and f"On V2, set: {_hub_line()}" in said and len(notes) == 3 and notes[-1] == _restart_note()


def test_repoint_still_ends_well_when_even_the_hand_line_cannot_be_worked_out(server_env, monkeypatch):
    """B-RR1: an error while working out a hand line (unreachable or failed printer) never fails the finished update."""
    from spoolwarden import moonraker_takeover as takeover

    def broken(printer):
        raise OSError("no interfaces")

    def boom(*a, **k):
        raise takeover.TakeoverError("This Hub has no network address a printer can reach.")

    monkeypatch.setattr(takeover, "hand_line", broken)
    monkeypatch.setattr(takeover, "point_at_hub", boom)
    said, notes, wrote = _repoint_case(server_env, monkeypatch, addresses={"v1": ["10.0.0.5"], "v2": ["10.0.0.6"]},
                                       reasons={"v1": "unreachable", "v2": "elsewhere"})
    placeholder = f"[{takeover.SECTION}] server: http://<this Hub's address>:{takeover.PORT}"
    assert f"On V1, set: {placeholder}" in said and f"On V2, set: {placeholder}" in said and len(notes) == 3 and notes[-1] == _restart_note()
    assert "V1 was not set to report to this Hub: it could not be reached." in said


def test_the_report_lines_repeat_the_printers_left_to_set_by_hand(server_env):
    ns = argparse.Namespace
    hand = server_env.um.HAND_NOTE + "V1: it could not be reached; on it, set: " + _hub_line()
    report = ns(counts=ns(vendors=0, filaments=0, spools=0), fields=ns(added=(), merged=(), conflicts=()),
                anomalies=ns(null_initial_weight=(), used_over_initial=(), shared_nfc=()), difference=None,
                identity=ns(kind="url"), printers_pending=(), notes=("Set aside inventory.db as x.", hand))
    lines = server_env.um.report_lines(report)
    assert hand in lines and "Set aside inventory.db as x." not in lines


def test_add_report_notes_keeps_the_notes_already_there(monkeypatch):
    import dataclasses
    im = pytest.importorskip("spoolwarden.inventory_migration", reason="the server package needs its dependencies here")

    @dataclasses.dataclass(frozen=True)
    class Report:
        notes: tuple = ()       # the report's notes, the one field this test reads
        finished: str = "x"     # another field, which must come through unchanged

    seen = []
    monkeypatch.setattr(im, "read_report", lambda path=None: Report(notes=("old",)), raising=False)
    monkeypatch.setattr(im, "_write_report", seen.append, raising=False)
    im.add_report_notes(["new"])
    assert seen == [Report(notes=("old", "new"))]
    monkeypatch.setattr(im, "read_report", lambda path=None: None, raising=False)
    im.add_report_notes(["new"])
    assert len(seen) == 1                                       # no report: nothing written


def test_the_preflight_with_repoint_printers_changes_no_printer(hub, source, monkeypatch):
    """A rehearsal (the preflight) never writes a printer's configuration, flag or no flag."""
    from spoolwarden import moonraker_takeover as takeover
    monkeypatch.setattr(takeover, "point_at_hub", lambda *a, **k: pytest.fail("the preflight wrote a printer"), raising=False)
    monkeypatch.setattr(takeover, "_write_printer", lambda *a, **k: pytest.fail("the preflight wrote a printer"), raising=False)
    point_at(hub, source.url)
    add_printer(hub)
    hub.repoint_printers = True
    assert run_pf(hub, get=idle_printers({"10.0.0.5": SEPARATE_URL})) == []


def test_a_pre_modules_file_is_the_managed_inventory_and_goes_to_case_a(hub, local_source):
    """B1: a settings file from before modules named no old feature; the Hub's own marker and address make it case A."""
    write_settings(hub.etc, backend=None, modules=None, url=MANAGED_URL)
    (Path(hub.source_marker_dir) / pf.MARKER_NAME).write_text("")
    st = pf.read_settings(hub.etc)
    assert st.names_spoolman() and pf.classify(st, Path(hub.source_marker_dir)) == "A"
    write_settings(hub.etc, backend=None, modules={"server": True}, url=MANAGED_URL)     # 0.7.x with a modules map but not the old feature
    assert pf.classify(pf.read_settings(hub.etc), Path(hub.source_marker_dir)) == "B"


def test_a_failing_importer_becomes_one_sentence_and_the_leases_are_released(server_env, monkeypatch):
    e = server_env
    save_settings(e)

    def boom(*a, **kw):
        raise e.im.MigrationError("The source changed.")

    monkeypatch.setattr(e.im, "capture", boom)
    with pytest.raises(e.um.UpdateMigrationError, match="The source changed."):
        e.um.run(e.um.Flags(), out=lambda t: None)
    assert [c[0] for c in e.calls if c[0] in ("lease", "release")] == ["lease", "lease", "release", "release"]
    assert not any(c[0] == "stage" for c in e.calls)


def test_run_refuses_settings_that_do_not_name_spoolman(server_env):
    e = server_env
    save_settings(e)
    cfg = e.config.load()
    cfg["inventory_backend"] = "native"
    cfg["spoolman_url"] = "http://127.0.0.1:7913"
    e.config.save(cfg)
    with pytest.raises(e.um.UpdateMigrationError, match="nothing to move"):
        e.um.run(e.um.Flags(), out=lambda t: None)
    assert not any(c[0] in ("capture", "cutover") for c in e.calls)


def test_failure_line_is_read_from_the_settings_on_disk(server_env, monkeypatch):
    e = server_env
    monkeypatch.setattr("spoolwarden.inventory_backends.RECOVERY_LINE", OLD_LINE)
    assert e.um.failure_line({"inventory_backend": "spoolman", "modules": {"server": True}}) == OLD_LINE
    assert e.um.failure_line({"inventory_backend": "native", "modules": {"server": True}}) == "sudo spoolwarden modules apply"


NAMES_TABLE = json.loads((ROOT / "tests" / "old_inventory_cases.json").read_text(encoding="utf-8"))  # settings and whether they name the old inventory
MANAGED_URL = "http://127.0.0.1:7912"  # the address of the Hub's own managed inventory in a 0.7.x file
SEPARATE_URL = "http://192.0.2.5:7000"  # an inventory on another machine


@pytest.mark.parametrize("case", NAMES_TABLE, ids=[c["id"] for c in NAMES_TABLE])
@pytest.mark.parametrize("form", ["json", "xml"])
def test_the_preflight_and_the_program_read_the_settings_the_same_way(server_env, case, form):
    """The preflight keeps its own copy of the rule (it runs without the program): one table pins it, as read from a
    config.json and from a config.xml, to the program's one rule and to the update's reader of the saved settings."""
    cfg = case["cfg"]
    etc = server_env.tmp / "etc"
    if form == "json":
        (etc / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    else:
        server_env.config.save(dict(cfg))
    from spoolwarden import inventory_backends
    settings = pf.read_settings(etc)
    assert settings is not None
    raw = server_env.config.load_raw() if form == "xml" else cfg
    answers = {"preflight": settings.names_spoolman(), "rule": inventory_backends.names_spoolman(cfg), "update": server_env.um.names_spoolman(raw)}
    assert answers == dict.fromkeys(answers, case["names"])


def test_finish_clears_previous_and_failed_but_nothing_else(server_env, monkeypatch):
    e = server_env
    e.results["read_report"] = None
    e.updates._write_state(previous="0.7.6", failed="0.8.0", last_ok_at=123, held=None)
    out = []
    e.um.finish(out=out.append)
    st = e.updates._read_state()
    assert st.get("previous") is None and st.get("failed") is None and st.get("last_ok_at") == 123
    assert out == ["The migration report was not written; the Hub's inventory page shows what was moved."]


def test_the_half_install_line_names_0_7_7_once_the_migration_recorded_it_and_finish_clears_it(server_env):
    e = server_env
    (e.tmp / "opt" / "venv").mkdir()                                       # a program folder without its install marker: half installed
    assert e.updates.half_install() == e.updates.config.GET_COMMAND         # nothing recorded: the generic line (F-07-1)
    e.updates._write_state(previous="0.7.7")                               # what install.sh records before step 4
    assert e.updates.half_install() == f"{e.updates.config.GET_COMMAND} --version 0.7.7"
    e.results["read_report"] = None
    e.um.finish(out=lambda line: None)
    assert e.updates.half_install() == e.updates.config.GET_COMMAND         # success clears it (plan 2.4(1))
    assert e.updates._read_state().get(e.updates.MIGRATED) == "0.7.7"       # and leaves the record the rollback check reads


def test_failing_units_names_the_enabled_units_that_are_not_active(server_env, monkeypatch):
    e = server_env
    im = e.im
    answers = {("is-enabled", im.NATIVE_UNIT): "enabled", ("is-active", im.NATIVE_UNIT): "activating",
               ("is-enabled", im.HUB): "enabled", ("is-active", im.HUB): "active",
               ("is-enabled", im.WEB): "disabled", ("is-active", im.WEB): "inactive"}
    monkeypatch.setattr(im, "_unit_says", lambda verb, unit: answers[(verb, unit)], raising=False)
    assert e.um.failing_units() == f"{im.NATIVE_UNIT} (activating)"
    answers[("is-active", im.NATIVE_UNIT)] = "active"
    assert e.um.failing_units() == ""


def test_run_clears_previous_before_the_cutover_saves_the_settings(server_env, monkeypatch):
    """R-A1: no stop between the settings save and a later step may leave a native Hub with a pre-0.8 rollback target."""
    e = server_env
    save_settings(e)
    e.updates._write_state(previous="0.7.7", failed="0.8.1")
    seen = []
    monkeypatch.setattr(e.im, "cutover", lambda *a, **kw: seen.append(e.updates._read_state()), raising=False)
    e.um.run(e.um.Flags(), out=lambda t: None)
    assert seen and seen[0].get("previous") is None and seen[0].get("failed") == "0.8.1"      # `failed` is not this run's to clear
    assert e.updates._read_state().get(e.updates.MIGRATED) == "0.7.7"                         # the record, set once the switch is saved
    assert seen[0].get(e.updates.MIGRATED) is None                                            # and not before it


def test_a_failed_capture_keeps_previous_for_the_half_install_line(server_env, monkeypatch):
    e = server_env
    save_settings(e)
    e.updates._write_state(previous="0.7.7")

    def boom(*a, **kw):
        raise e.im.MigrationError("The source changed.")

    monkeypatch.setattr(e.im, "capture", boom)
    with pytest.raises(e.um.UpdateMigrationError):
        e.um.run(e.um.Flags(), out=lambda t: None)
    assert e.updates._read_state().get("previous") == "0.7.7"


def test_finish_writes_the_report_a_cut_left_unwritten_before_it_reads_it(server_env, monkeypatch):
    e = server_env
    order = []
    monkeypatch.setattr(e.im, "write_missing_report", lambda: order.append("write") or True, raising=False)
    monkeypatch.setattr(e.im, "read_report", lambda *a: order.append("read"))
    e.um.finish(out=lambda line: None)
    assert order == ["write", "read"]


def test_the_report_lines_name_counts_anomalies_and_a_source_left_running(server_env):
    ns = argparse.Namespace
    report = ns(counts=ns(vendors=2, filaments=5, spools=9), fields=ns(added=("a",), merged=("b", "c"), conflicts=()),
                anomalies=ns(null_initial_weight=(3,), used_over_initial=(), shared_nfc=((1, 2),)),
                difference="spool count 1 -> 2", identity=ns(kind="url"), printers_pending=("x",))
    text = "\n".join(server_env.um.report_lines(report))
    assert "Moved 2 vendors, 5 filaments and 9 spools." in text and "1 spools without an initial weight" in text
    assert "imported anyway: spool count 1 -> 2" in text and "will diverge from this Hub" in text and "1 printers still need" in text
    managed = ns(**{**vars(report), "identity": ns(kind="managed"), "difference": None})
    assert "diverge" not in "\n".join(server_env.um.report_lines(managed))


def test_recover_sets_a_stray_store_aside_only_while_the_settings_name_spoolman(server_env):
    e = server_env
    save_settings(e)
    out = []
    e.um.recover(out=out.append)
    assert out == ["set a store aside"] and any(c[0] == "cleanup_at_start" for c in e.calls)
    e.calls.clear()
    cfg = e.config.load()
    cfg["inventory_backend"] = "native"
    cfg["spoolman_url"] = "http://127.0.0.1:7913"
    e.config.save(cfg)
    e.um.recover(out=out.append)
    assert not any(c[0] == "cleanup_at_start" for c in e.calls)


def test_every_update_migrate_command_stops_the_demo_first_and_the_help_row_names_each(server_env):
    import inspect
    from spoolwarden.cli import cmd_update_migrate as cmd, help_text

    handlers = [c for c in cmd.COMMANDS if c.handler is not None]
    assert {c.path[-1] for c in handlers} == {"run", "finish", "recover", "failing"}
    for c in handlers:
        body = inspect.getsource(c.handler).split(chr(10))
        first = next(i for i, ln in enumerate(body) if ln.startswith("    ") and not ln.strip().startswith(('"""', "#")) and "def " not in ln)
        assert body[first].strip().startswith("demo.stop()"), c.path
    row = next(r for r in help_text._COMMAND_TABLE if "update-migrate" in r[0])
    assert all(f"`update-migrate {n}`" in row[0] for n in ("run", "finish", "recover", "failing")) and "|" not in row[0]


def test_the_cli_command_prints_the_one_way_back_line_last_when_the_run_fails(server_env, monkeypatch, capsys):
    e = server_env
    save_settings(e)
    monkeypatch.setattr("spoolwarden.inventory_backends.RECOVERY_LINE", OLD_LINE)
    from spoolwarden.cli import cmd_update_migrate as cmd
    paths = {c.path for c in cmd.COMMANDS}
    assert {("update-migrate",), ("update-migrate", "run"), ("update-migrate", "finish"), ("update-migrate", "recover"), ("update-migrate", "failing")} <= paths
    run = next(c for c in cmd.COMMANDS if c.path == ("update-migrate", "run"))
    assert run.requires_root and {a.flags[0] for a in run.args} == {"--import-anyway", "--trust-cert", "--repoint-printers"}

    def boom(*a, **kw):
        raise e.im.MigrationError("The source changed.")

    monkeypatch.setattr(e.im, "capture", boom)
    args = argparse.Namespace(import_anyway=False, trust_cert=None, repoint_printers=False)
    assert run.handler(args) == 1
    captured = capsys.readouterr()
    assert "The source changed." in captured.err and captured.out.strip().splitlines()[-1] == OLD_LINE


# ---------------------------------------------------------------- F-06b-1..4: the update preflight

def test_an_installed_0_7_6_is_named_by_its_version_and_sent_to_0_7_7(hub, source, capsys):
    """F-06b-1: the old dist name is not spoolwarden-*, and the refusal said 'unknown'."""
    point_at(hub, source.url)
    shutil.rmtree(hub.opt / "venv")
    (hub.opt / "venv" / "lib" / "python3.12" / "site-packages" / "filament_kit-0.7.6.dist-info").mkdir(parents=True)
    assert pf.installed_version(hub.opt) == "0.7.6"
    found = run_pf(hub)
    assert names(found) == ["version"] and "unknown" not in found[0].message
    assert found[0].message.startswith("This Hub runs Spoolwarden 0.7.6. Update to 0.7.7 first with: ") and pf.BACK_LINE in found[0].message
    assert pf.main(["version", "--etc", str(hub.etc), "--opt", str(hub.opt)]) == 1
    assert "runs Spoolwarden 0.7.6." in capsys.readouterr().err
    (hub.opt / "venv" / "lib" / "python3.12" / "site-packages" / "spoolwarden-0.7.7.dist-info").mkdir()
    assert pf.installed_version(hub.opt) == "0.7.7"        # both names: the highest counts


SOURCE_CASES = [  # id, saved address (None: no key), saved modules (None: a file from before modules), Hub marker, kind, address read
    ("managed", MANAGED_URL, {"server": True, "spoolman": True}, True, "managed", MANAGED_URL),
    ("managed-trailing-slash", MANAGED_URL + "/", {"server": True, "spoolman": True}, True, "managed", MANAGED_URL),
    ("pre-modules", MANAGED_URL, None, True, "managed", MANAGED_URL),
    ("pre-modules-no-key", None, None, True, "managed", MANAGED_URL),
    ("pre-modules-no-marker", MANAGED_URL, None, False, "url", MANAGED_URL),
    ("foreign-local", MANAGED_URL, {"server": True, "spoolman": False}, False, "url", MANAGED_URL),
    ("foreign-local-module-off-marker", MANAGED_URL, {"server": True, "spoolman": False}, True, "url", MANAGED_URL),
    ("foreign-local-other-port", "http://127.0.0.1:8000", {"server": True, "spoolman": True}, True, "url", "http://127.0.0.1:8000"),
    ("hub-service-off", MANAGED_URL, {"server": False, "spoolman": True}, True, "url", MANAGED_URL),
    ("remote", SEPARATE_URL, {"server": True, "spoolman": False}, False, "url", SEPARATE_URL),
    ("remote-https", "https://spool.example.net/", {"server": True}, False, "url", "https://spool.example.net"),
    ("native-address", "http://127.0.0.1:7913", {"server": True, "spoolman": True}, True, "none", ""),
    ("not-an-address", "spoolman.local:7912", {"server": True}, False, "none", ""),
    ("bad-port", "http://host:99999x", {"server": True}, False, "none", ""),
]


@pytest.mark.parametrize("case", SOURCE_CASES, ids=[c[0] for c in SOURCE_CASES])
def test_the_preflight_and_the_capture_make_one_source_decision(case, server_env, monkeypatch):
    """F-06b-2: one table of cases, run through the preflight's function and the program's: whatever the preflight accepts,
    `update-migrate run` reads (the managed one, a foreign Spoolman on this computer, a remote one), and what it cannot read
    is refused with the same sentence by both."""
    _, url, mods, marker, kind, address = case
    e = server_env
    monkeypatch.setattr(e.im, "SOURCE_MARKER", e.marker if marker else e.tmp / "no-marker")
    pre = pf.choose_source(url, mods or {}, mods is not None, marker)
    prog = e.im.choose_source(url, mods or {}, mods is not None, marker)
    assert (pre.kind, pre.url, pre.why) == (prog.kind, prog.url, prog.why)
    assert (pre.kind, pre.url) == (kind, address)
    raw = {**({} if url is None else {"spoolman_url": url}), **({} if mods is None else {"modules": mods})}
    if kind == "none":
        assert pre.why
        with pytest.raises(e.um.UpdateMigrationError) as exc:
            e.um.pick_source(raw)
        assert str(exc.value) == pre.why
        return
    picked = e.um.pick_source(raw)
    assert (picked.kind, picked.url) == (kind, address)
    if kind == "managed":       # what the capture then demands of a managed source holds too
        assert e.im.eligible({"inventory_backend": "spoolman", "spoolman_url": url or MANAGED_URL,
                              **({} if mods is None else {"modules": mods})})


def test_a_foreign_spoolman_on_this_computer_is_read_by_the_update(server_env, monkeypatch):
    """F-06b-2: local address, module off, no marker: step 5 stopped with 'No Spoolman to read was found'."""
    e = server_env
    e.legacy_spoolman = False
    monkeypatch.setattr(e.im, "SOURCE_MARKER", e.tmp / "no-marker")
    monkeypatch.setattr(e.im, "sources", e.real_sources)      # the real list of the console, which leaves out the default address
    save_settings(e, url=MANAGED_URL, modules={n: n == "server" for n in e.um.modules.MODULES})
    e.um.run(e.um.Flags(), out=lambda t: None)
    source = next(c for c in e.calls if c[0] == "capture")[1][0]
    assert (source.kind, source.url) == ("url", MANAGED_URL)
    assert next(c for c in e.calls if c[0] == "cutover")[2]["policy"] is None


def test_the_preflight_accepts_a_foreign_spoolman_on_this_computer(hub, local_source):
    """F-06b-2: and its checks (the version, the two compared reads) run against that address."""
    point_at(hub, local_source.url, modules={"server": True, "spoolman": False})
    assert pf.classify(pf.read_settings(hub.etc), Path(hub.source_marker_dir)) == "B"
    assert run_pf(hub) == []
    local_source.version = "0.20.0"
    assert names(run_pf(hub)) == ["version-source"]


def test_an_address_the_capture_cannot_read_is_refused_by_the_preflight(hub):
    write_settings(hub.etc, modules={"server": True, "spoolman": True}, url="http://127.0.0.1:7913")
    found = run_pf(hub)
    assert names(found) == ["source"] and found[0].message == pf.choose_source("http://127.0.0.1:7913", {}, True, False).why


def test_the_preflight_makes_the_checks_the_capture_repeats(hub, source, local_source, monkeypatch):
    """F-06b-2: a refused case changes nothing, so the capture's own stops are met here first."""
    point_at(hub, source.url)
    source.no_total = True                      # a listing without a record count
    assert names(run_pf(hub)) == ["read"]
    source.no_total, source.shuffle = False, True      # ids out of order
    assert names(run_pf(hub)) == ["read"]
    source.shuffle, source.name = False, "Spoolwarden inventory"      # this Hub's own inventory
    found = run_pf(hub)
    assert names(found) == ["source"] and "own inventory" in found[0].message
    source.name = ""
    assert run_pf(hub) == []
    point_at(hub, local_source.url, modules={"server": True, "spoolman": True})        # the managed Spoolman, its unit not enabled
    (Path(hub.source_marker_dir) / pf.MARKER_NAME).write_text("")
    import sqlite3
    sqlite3.connect(hub.source_db).close()
    monkeypatch.setattr(pf, "SOURCE_URL", local_source.url)
    assert run_pf(hub) == []
    monkeypatch.setattr(pf, "unit_is_enabled", lambda unit: False)
    found = run_pf(hub)
    assert names(found) == ["freeze"] and "not enabled" in found[0].message


def test_the_preflight_limits_are_the_captures(server_env):
    im = server_env.im
    assert (pf.MAX_ROWS, pf.MAX_PAGE_BYTES, pf.MAX_CAPTURE_BYTES, pf.PAGE) == (im.MAX_ROWS, im.MAX_PAGE_BYTES, im.MAX_CAPTURE_BYTES, im.PAGE)
    assert (pf.SOURCE_URL, pf.NATIVE_URL, pf.SOURCE_UNIT, pf.SUPPORTED_SOURCE_VERSIONS) == (
        im.SOURCE_URL, im.NATIVE_URL, im.SOURCE_UNIT, im.SUPPORTED_VERSIONS)


def _klipper_on_this_hub(monkeypatch, *, server, listener_on):
    """A registered Klipper printer on this host whose Moonraker (a fake) reports to `server`; the listener is on or off."""
    from types import SimpleNamespace
    from spoolwarden import moonraker_takeover as takeover
    from spoolwarden.bridge import registry
    import spoolwarden.bridge.klipper.moonraker as mr
    printers = {"v1": registry.Printer(serial="v1", name="Voron", family="klipper", host="127.0.0.1", configured=True)}
    monkeypatch.setattr(registry, "load", lambda: printers)

    class FakeMoonraker:
        def __init__(self, host, port, key, timeout=4):
            pass

        def server_config(self):
            return {"spoolman": {"server": server}}

    asked = []
    monkeypatch.setattr(mr, "Moonraker", FakeMoonraker)
    monkeypatch.setattr(takeover, "state", lambda cfg: asked.append(1) or SimpleNamespace(on=listener_on))
    return takeover, asked


def test_a_printer_on_this_hubs_7912_with_the_listener_off_is_listed(server_env, monkeypatch):
    """F-06b-3: nothing serves 7912 after a case B import, and the printer's usage goes nowhere."""
    takeover, asked = _klipper_on_this_hub(monkeypatch, server="http://127.0.0.1:7912", listener_on=False)
    off = takeover.printers_off_hub({})
    assert [(o.printer_id, o.name, o.reason) for o in off] == [("v1", "Voron", "listener_off")]
    assert [(o.printer_id, o.reason) for o in server_env.im._printers_pending({})] == [("v1", "listener_off")]    # what the report holds


def test_a_printer_on_this_hubs_7912_with_the_listener_on_is_not_listed(server_env, monkeypatch):
    takeover, asked = _klipper_on_this_hub(monkeypatch, server="http://127.0.0.1:7912", listener_on=True)
    assert takeover.printers_off_hub({}) == []


def test_a_printer_on_another_spoolman_is_elsewhere_whatever_the_listener_does(server_env, monkeypatch):
    takeover, asked = _klipper_on_this_hub(monkeypatch, server="http://192.0.2.9:7912", listener_on=False)
    assert [o.reason for o in takeover.printers_off_hub({})] == ["elsewhere"] and asked == []


def test_the_update_output_names_the_printers_and_the_one_way_to_switch_the_listener_on(server_env, monkeypatch):
    from types import SimpleNamespace
    e = server_env
    monkeypatch.setattr(e.im.takeover, "state", lambda cfg: SimpleNamespace(on=False))      # the report reads the listener as it is now
    off = e.im.takeover.OffHub("v1", "Voron", "127.0.0.1:7912", "listener_off")
    elsewhere = e.im.takeover.OffHub("v2", "Prusa", "192.0.2.9:7912", "elsewhere")
    report = SimpleNamespace(counts=SimpleNamespace(vendors=1, filaments=2, spools=3),
                             fields=SimpleNamespace(added=(), merged=(), conflicts=()),
                             anomalies=SimpleNamespace(null_initial_weight=(), used_over_initial=(), shared_nfc=()),
                             difference=None, identity=SimpleNamespace(kind="url"), printers_pending=(off, elsewhere))
    lines = e.um.report_lines(report)
    text = "\n".join(lines)
    assert "Voron reports to this Hub's port 7912, which nothing serves now" in text and "Prusa" not in text.split("Switch")[0]
    assert e.im.LISTENER_SWITCH in lines and "sudo spoolwarden klipper-compat --follow --yes" in e.im.LISTENER_SWITCH and "--pending" not in e.im.LISTENER_SWITCH
    assert "1 printers still need their Spoolman address set to this Hub." in lines          # the other printer keeps its line
    report.printers_pending = ()
    assert not any("listener" in l for l in e.um.report_lines(report))


def test_the_report_reads_the_listener_as_it_is_when_it_reports_not_as_it_was_at_the_cutover(server_env, monkeypatch):
    """the cutover only installs the listener's unit; `modules apply` starts it. Cutover, then apply, then finish, with
    no fixed `takeover.state`: the finish line, the console's inventory state and the API answer must not warn about a listener
    that is on, and must still warn while it is off."""
    from types import SimpleNamespace
    pytest.importorskip("spoolwarden.api.routes_inventory", reason="the web extras are not installed here")
    from spoolwarden.api import routes_inventory
    from spoolwarden.setup_console import inventory_state
    e = server_env
    from spoolwarden import moonraker_takeover as mt
    port = mt.PORT      # the compatibility listener's port, as the code has it
    takeover, _ = _klipper_on_this_hub(monkeypatch, server=f"http://127.0.0.1:{port}", listener_on=False)
    live = {"on": False}        # the unit's state: only installed after the cutover, enabled by `modules apply`
    monkeypatch.setattr(takeover, "state", lambda cfg: SimpleNamespace(on=live["on"]))
    pending = e.im._printers_pending({})                                        # the cutover records the printers
    assert [(o.printer_id, o.reason) for o in pending] == [("v1", "listener_off")]
    report = SimpleNamespace(counts=SimpleNamespace(vendors=1, filaments=2, spools=3),
                             fields=SimpleNamespace(added=(), merged=(), conflicts=()),
                             anomalies=SimpleNamespace(null_initial_weight=(), used_over_initial=(), shared_nfc=()),
                             difference=None, identity=SimpleNamespace(kind="managed"), printers_pending=pending, notes=())
    e.results["read_report"] = report
    said = []
    e.um.finish(out=said.append)                                                # `modules apply` has not run yet
    assert any(f"Voron reports to this Hub's port {port}" in line for line in said)
    assert [p["reason"] for p in inventory_state.printers_pending(report)] == ["listener_off"]
    live["on"] = True                                                           # `modules apply` started the listener
    said.clear()
    e.um.finish(out=said.append)
    assert not any(str(port) in line or "listener" in line.lower() or "klipper-compat" in line for line in said)
    assert inventory_state.printers_pending(report) == [] and routes_inventory._pending(report) == []
    other = SimpleNamespace(printer_id="v2", name="Prusa", server=f"192.0.2.9:{port}", reason="elsewhere")
    report.printers_pending = (*pending, other)                                 # another printer's own reason is never dropped
    assert [p["printer_id"] for p in inventory_state.printers_pending(report)] == ["v2"]


def _tree(path: Path, size: int) -> None:
    """A sparse file of `size` bytes at `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)


def test_the_disk_need_is_measured_from_the_data_the_release_the_program_and_the_packages(tmp_path):
    """F-06b-4: the basis written beside APT_PACKAGE_MIB, in numbers."""
    M = pf.MIB
    lib, opt, state, rel = tmp_path / "lib", tmp_path / "opt", tmp_path / "state", tmp_path / "rel"
    _tree(lib / "apt" / "lists" / "a", 5 * M)
    _tree(opt / "venv" / "f", 7 * M)
    _tree(state / "x", 2 * M)
    _tree(rel / "w" / "spoolwarden-0.8.0-py3-none-any.whl", 11 * M)
    needs = pf.disk_needs(lib=lib, opt=opt, state=state, db_bytes=3 * M, release_dir=rel, packages=["curl", "ffmpeg"], program=True)
    assert {w: n for w, _, n in needs} == {"the new inventory and the backup": (3 * 3 + 2) * M,
                                           "the program install": (3 * 11 + 2 * 7) * M,
                                           "the packages": (5 + pf.APT_PACKAGE_MIB["curl"] + pf.APT_PACKAGE_MIB["ffmpeg"]) * M}
    after = pf.disk_needs(lib=lib, opt=opt, state=state, db_bytes=3 * M, release_dir=rel, packages=[], program=False)
    assert [w for w, _, _ in after] == ["the new inventory and the backup"]            # after the install only the data is left
    assert pf.missing_packages({"server"}, installed=lambda n: n == "curl") == ["python3-venv", "avahi-daemon", "libnss-mdns"]
    assert "libpq5" in pf.missing_packages({"server", "enterprise"}, installed=lambda n: False)
    assert "ffmpeg" not in pf.missing_packages({"server", "spoolman"}, installed=lambda n: False)


def test_the_package_budgets_cover_every_apt_package_of_the_release(server_env):
    """F-06b-4: the table of budgeted packages fails here when a module's packages change or a new one is added."""
    modules = server_env.um.modules
    found = {}
    for name, m in modules.MODULES.items():
        pkgs = tuple(dict.fromkeys((*m.apt, *m.apt_lean)))
        if pkgs:
            found[name] = pkgs
    assert {k: set(v) for k, v in found.items()} == {k: set(v) for k, v in pf.MODULE_PACKAGES.items()}
    every = {n for v in pf.MODULE_PACKAGES.values() for n in v} | set(pf.BASE_PACKAGES)
    assert every | {"postgresql", "postgresql-client"} == set(pf.APT_PACKAGE_MIB)   # budgets of the versioned ones
    base = re.search(r"apt-get [^\n]*install -y ([^<\n]*?) </dev/null", INSTALL_SH.read_text(encoding="utf-8"))
    assert tuple(base[1].split()) == pf.BASE_PACKAGES


def test_the_disk_check_refuses_at_the_boundary_and_adds_up_what_shares_a_filesystem(tmp_path, monkeypatch):
    usage = namedtuple("usage", "total used free")
    free = {}
    monkeypatch.setattr(pf.shutil, "disk_usage", lambda path: usage(10, 9, free["now"]))
    needs = [("the first", tmp_path, 100), ("the second", tmp_path / "x", 200)]
    free["now"] = 300 + pf.DISK_MARGIN
    assert pf.disk_check(needs) == []
    free["now"] -= 1
    found = pf.disk_check(needs)
    assert names(found) == ["disk"] and "the first and the second" in found[0].message and "MiB" in found[0].message
    other = {str(tmp_path): 1, str(tmp_path / "x"): 2}      # two filesystems: each is checked alone
    monkeypatch.setattr(pf, "_filesystem", lambda path: (other[str(path)], Path(path)))
    free["now"] = 200 + pf.DISK_MARGIN
    assert pf.disk_check(needs) == []
    free["now"] -= 1
    assert len(pf.disk_check(needs)) == 1 and "the second" in pf.disk_check(needs)[0].message


def test_the_program_install_is_counted_in_the_free_space_before_anything_stops(hub, source, monkeypatch):
    """F-06b-4: at 64 MiB beyond the data (the old need) the check passed and apt then ran out of space after the stop."""
    M = pf.MIB
    point_at(hub, source.url)
    hub.release_dir = hub.lib.parent / "release"
    _tree(hub.release_dir / "spoolwarden-0.8.0-py3-none-any.whl", 200 * M)
    db_bytes = pf.digest(pf.read_all(pf.Source(source.url)))["bytes"]
    old_need = 2 * db_bytes + pf.DISK_MARGIN
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(pf.shutil, "disk_usage", lambda path: usage(10, 9, old_need + M))
    found = run_pf(hub)
    assert names(found) == ["disk"] and "the program install" in found[0].message
    monkeypatch.setattr(pf.shutil, "disk_usage", lambda path: usage(10, 9, 3 * db_bytes + 3 * 200 * M + pf.DISK_MARGIN))
    assert run_pf(hub) == []
    hub.after_install = True                                                    # the program is in: only the data is left
    monkeypatch.setattr(pf.shutil, "disk_usage", lambda path: usage(10, 9, old_need + 3 * db_bytes))
    assert run_pf(hub) == []


def test_the_unpack_check_refuses_before_the_copy_is_unpacked(tmp_path, monkeypatch, capsys):
    tb = tmp_path / "r.tar.gz"
    big = tmp_path / "big"
    big.write_bytes(b"\0" * (3 * 2**20))
    with tarfile.open(tb, "w:gz") as tf:
        tf.add(big, arcname="r/big")
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(pf.shutil, "disk_usage", lambda path: usage(10, 9, 3 * 2**20 + pf.DISK_MARGIN))
    assert pf.main(["unpack", "--tarball", str(tb), "--lib", str(tmp_path)]) == 0
    monkeypatch.setattr(pf.shutil, "disk_usage", lambda path: usage(10, 9, 3 * 2**20 + pf.DISK_MARGIN - 1))
    assert pf.main(["unpack", "--tarball", str(tb), "--lib", str(tmp_path)]) == 1
    assert "not enough free space" in capsys.readouterr().err
    assert pf.main(["unpack", "--tarball", str(tmp_path / "missing.tar.gz"), "--lib", str(tmp_path)]) == 1


@unix
def test_migrate_leaves_no_folder_behind_when_the_unpack_fails(box):
    """F-06b-4: a full disk stops tar half way; /var/lib/spoolwarden-migrate must not stay."""
    stub = box.bin / "tar"
    stub.write_text("#!/bin/bash\necho 'tar: No space left on device' >&2\nexit 2\n")
    stub.chmod(0o755)
    rc, out, err = sh(box, "--migrate")
    assert rc == 1 and "could not be unpacked" in err and not box.mroot.exists()
    assert not any(c.startswith("systemd-run") for c in calls(box))


@unix
def test_migrate_checks_the_space_before_it_unpacks(box, monkeypatch):
    """F-06b-4: a refused unpack check starts nothing and creates no folder (the check asks about the kept tarball)."""
    (box.bin / "python3").write_text("#!/bin/bash\necho \"python3 $*\" >> \"$BOX_LOG\"\n"
                                     "[ \"$3\" = unpack ] && { echo 'error: not enough free space' >&2; exit 1; }\nexit 0\n")
    (box.bin / "python3").chmod(0o755)
    rc, out, err = sh(box, "--migrate")
    assert rc == 1 and "not enough free space" in err and not box.mroot.exists()
    assert any(" unpack --tarball " in c and f"--lib {box.lib}" in c for c in calls(box))
    assert not any(c.startswith("systemd-run") for c in calls(box))


# ---------------------------------------------------------------- 28b: the preflight reads a source as the capture does

def _many(source, n=150):
    """A vendor list of `n` rows, so that it takes two pages."""
    source.data["vendor"] = [{"id": i, "name": f"v{i}"} for i in range(1, n + 1)]


def test_a_redirect_is_refused_by_the_preflight_as_by_the_capture(hub, source):
    """P-A1(a): the capture's connection follows no redirect; the preflight's followed them."""
    point_at(hub, source.url)
    source.redirect_paths = {"/api/v1/vendor"}
    found = run_pf(hub)
    assert names(found) == ["read"] and "302" in found[0].message
    source.redirect_paths = {"/api/v1/info"}
    found = run_pf(hub)
    assert names(found) == ["source"] and "redirects" in found[0].message


def test_a_2xx_that_is_not_a_plain_200_is_refused(hub, source):
    point_at(hub, source.url)
    source.status = 203
    found = run_pf(hub)
    assert names(found) == ["read"] and "203" in found[0].message


@pytest.mark.parametrize("what, value", [("field_body", {"not": "a list"}), ("field_body", [1]), ("setting_body", [])])
def test_fields_and_settings_the_capture_cannot_read_are_refused(hub, source, what, value):
    """P-A1(b): the preflight never asked for /field/ or /setting/."""
    point_at(hub, source.url)
    setattr(source, what, value)
    found = run_pf(hub)
    assert names(found) == ["read"] and ("field definitions" in found[0].message or "settings" in found[0].message)


def test_pages_the_capture_stops_on_are_refused(hub, source):
    """P-A1(c): a page longer than asked, a count that changes between pages, a listing that runs dry."""
    point_at(hub, source.url)
    source.oversize = True
    assert names(run_pf(hub)) == ["read"]
    source.oversize = False
    _many(source)
    assert run_pf(hub) == []
    source.count_flip = True
    found = run_pf(hub)
    assert names(found) == ["read"] and "record count" in found[0].message
    hub.import_anyway = True                      # the capture refuses this even with --import-anyway
    assert names(run_pf(hub)) == ["read"]
    source.count_flip, source.short_page = False, True
    assert names(run_pf(hub)) == ["read"]


def test_a_page_over_the_byte_limit_is_refused(hub, source, monkeypatch):
    point_at(hub, source.url)
    monkeypatch.setattr(pf, "MAX_PAGE_BYTES", 22)          # the /info answer is 20 bytes, a listing page 24
    found = run_pf(hub)
    assert names(found) == ["read"] and "too large" in found[0].message


def test_a_setting_that_changes_between_the_two_reads_is_a_writer(hub, source):
    """The capture compares fields and settings between the reads too (`_difference`, `_digest`)."""
    point_at(hub, source.url)
    source.setting_changes = True
    found = run_pf(hub)
    assert names(found) == ["writers"] and "fields or settings changed" in found[0].message
    hub.import_anyway = True
    assert run_pf(hub) == []


def test_a_certificate_other_than_the_confirmed_one_is_refused_even_when_the_system_trusts_it(hub, monkeypatch):
    point_at(hub, "https://127.0.0.2:8443")

    def get(self, path):
        self.last_length = 2
        if path.endswith("/info"):
            return {"version": "0.27.0"}, {}
        return ({} if "setting" in path else []), {"X-Total-Count": "0"}

    monkeypatch.setattr(pf.Source, "get", get)
    monkeypatch.setattr(pf, "fingerprint", lambda host, port: HEX)
    hub.trust_cert = "cd" * 32
    found = run_pf(hub)
    assert names(found) == ["certificate"] and "not the one confirmed" in found[0].message
    hub.trust_cert = HEX
    assert run_pf(hub) == []


def test_a_source_string_is_printable_in_the_message(hub, source):
    point_at(hub, source.url)
    source.version = "0.20.0\x1b[31m\nforged line"
    found = run_pf(hub)
    assert names(found) == ["version-source"] and "\x1b" not in found[0].message and "\n" not in found[0].message


def _managed_hub(hub, local_source, monkeypatch):
    """A managed Spoolman at the fake's address: marker, module on, a database file."""
    point_at(hub, local_source.url, modules={"server": True, "spoolman": True})
    (Path(hub.source_marker_dir) / pf.MARKER_NAME).write_text("")
    import sqlite3
    sqlite3.connect(hub.source_db).close()
    monkeypatch.setattr(pf, "SOURCE_URL", local_source.url)


def test_the_managed_checks_of_the_capture_are_made_by_the_preflight(hub, local_source, monkeypatch, tmp_path):
    """P-A2: the process systemd holds must run and hold the database file; the file is the Hub's own and a plain file."""
    _managed_hub(hub, local_source, monkeypatch)
    assert run_pf(hub) == []
    monkeypatch.setattr(pf, "main_pid", lambda unit: 0)
    found = run_pf(hub)
    assert names(found) == ["freeze"] and "not running" in found[0].message
    monkeypatch.setattr(pf, "main_pid", lambda unit: 4242)
    monkeypatch.setattr(pf, "owns_file", lambda pid, info: False)
    found = run_pf(hub)
    assert names(found) == ["freeze"] and "does not hold" in found[0].message
    monkeypatch.setattr(pf, "owns_file", lambda pid, info: True)
    hub.source_db = str(tmp_path / "a-folder")           # not a regular file
    (tmp_path / "a-folder").mkdir()
    assert names(run_pf(hub)) == ["freeze"]
    if not hasattr(os, "O_NOFOLLOW"):                   # Windows has no O_NOFOLLOW: the link refusal is the Linux Hub's
        return
    link = tmp_path / "link.db"
    link.symlink_to(Path(hub.state) / "x.db")
    (Path(hub.state) / "x.db").write_bytes(b"")
    hub.source_db = str(link)                            # a link is never followed
    assert names(run_pf(hub)) == ["freeze"]


def test_the_managed_database_path_is_the_hubs_own_rule(hub, local_source, monkeypatch, tmp_path):
    _managed_hub(hub, local_source, monkeypatch)
    monkeypatch.delenv("SPOOLWARDEN_SPOOLMAN_DB", raising=False)
    monkeypatch.delenv("FK_SPOOLMAN_DB", raising=False)
    assert pf.default_source_db() == pf.DEFAULT_SOURCE_DB
    monkeypatch.setenv("FK_SPOOLMAN_DB", "/old/name.db")
    assert pf.default_source_db() == "/old/name.db"
    monkeypatch.setenv("SPOOLWARDEN_SPOOLMAN_DB", str(tmp_path / "other.db"))
    assert pf.default_source_db() == str(tmp_path / "other.db")
    hub.source_db = ""                                   # no --source-db: the environment rule decides
    found = run_pf(hub)
    assert names(found) == ["freeze"] and "other.db" in found[0].message


@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="/proc (Linux)")
def test_the_real_owner_check_and_pid_read(monkeypatch, tmp_path):
    import subprocess
    monkeypatch.undo()                                   # the real functions, not the autouse stand-ins
    held = tmp_path / "held.db"
    other = tmp_path / "other.db"
    held.write_bytes(b"x")
    other.write_bytes(b"x")
    with open(held, "rb"):
        assert pf.owns_file(os.getpid(), os.stat(held)) is True
        assert pf.owns_file(os.getpid(), os.stat(other)) is False
    assert pf.owns_file(2**22 + 5, os.stat(held)) is False
    fake = lambda out: (lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=out))
    monkeypatch.setattr(pf.subprocess, "run", fake("1234\n"))
    assert pf.main_pid("spoolman.service") == 1234
    monkeypatch.setattr(pf.subprocess, "run", fake("0\n"))
    assert pf.main_pid("spoolman.service") == 0


def test_a_file_that_vanishes_while_the_tree_is_sized_is_skipped_not_the_tree(tmp_path, monkeypatch):
    (tmp_path / "a").write_bytes(b"x" * 10)
    (tmp_path / "b").write_bytes(b"y" * 5)
    real = Path.is_file

    def is_file(self, *a, **k):
        if self.name == "b":
            raise FileNotFoundError("gone")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "is_file", is_file)
    assert pf.tree_bytes(tmp_path) == 10


def test_the_marker_is_one_name_in_both_copies_and_read_from_disk(server_env, monkeypatch):
    """P-A3: the preflight took any `.*-installed` file, the capture only the Hub's own marker; both read the same folder and
    the same settings files here (json and xml), as install.sh and `update-migrate run` do."""
    e = server_env
    assert e.real_marker.name == pf.MARKER_NAME and e.real_marker.parent == Path(pf.DEFAULT_SOURCE_MARKER_DIR)
    real_config = e.config
    etc = e.tmp / "etc"
    mdir = e.tmp / "marker-dir"
    mdir.mkdir()
    monkeypatch.setattr(e.im, "SOURCE_MARKER", mdir / pf.MARKER_NAME)
    for marker, kind in ((None, "url"), (".x-installed", "url"), (pf.MARKER_NAME, "managed")):
        for xml in (False, True):
            for stale in etc.glob("config.*"):
                stale.unlink()
            for stale in mdir.iterdir():
                stale.unlink()
            if marker:
                (mdir / marker).write_text("")
            write_settings(etc, modules={"server": True, "spoolman": True}, url=MANAGED_URL, xml=xml)
            st = pf.read_settings(etc)
            pre = pf.choose_source(st.url, st.modules, st.has_modules, pf.has_marker(mdir))
            picked = e.um.pick_source(real_config.load_raw())
            assert (pre.kind, picked.kind) == (kind, kind), (marker, xml)
            assert pf.classify(st, mdir) == ("A" if kind == "managed" else "B")


# The capture's refusals, each with the preflight check that raises it first, or the reason it is not a state of the source.
# key: the start of the message in inventory_migration.py; value: (preflight check name, the test that makes it happen, the name in
# install/migrate_preflight.py that makes the check) or
# ("exempt", why).
CAPTURE_REFUSALS = {
    "The inventory service did not return a successful read.": ("read", "test_a_2xx_that_is_not_a_plain_200_is_refused", "_NoRedirect"),
    "The inventory page is too large": ("read", "test_a_page_over_the_byte_limit_is_refused", "SourceAnswer"),
    "Inventory exceeds the migration limits": ("read", "test_the_preflight_makes_the_checks_the_capture_repeats", "read_all"),
    "Inventory changed during capture.": ("read", "test_pages_the_capture_stops_on_are_refused", "read_all"),
    "Spoolman returned an incomplete inventory page.": ("read", "test_pages_the_capture_stops_on_are_refused", "read_all"),
    "Spoolman returned duplicate or out-of-order": ("read", "test_the_preflight_makes_the_checks_the_capture_repeats", "read_all"),
    "systemctl ": ("freeze", "test_the_managed_checks_of_the_capture_are_made_by_the_preflight", "managed_checks"),
    "The managed local Spoolman service is not running.": ("freeze", "test_the_managed_checks_of_the_capture_are_made_by_the_preflight", "main_pid"),
    "Could not verify that the running Spoolman uses": ("freeze", "test_the_managed_checks_of_the_capture_are_made_by_the_preflight", "owns_file"),
    "Give the Spoolman address as http": ("source", "test_the_preflight_and_the_capture_make_one_source_decision", "choose_source"),
    "Plain http is accepted only": ("source", "test_plain_http_to_a_public_address_is_refused", "probe"),
    "The certificate fingerprint must be 64": ("trust-cert", "test_the_check_command_exits_1_with_one_message_per_failed_check", "clean_fingerprint"),
    "The source's certificate changed since you confirmed it.": ("certificate", "test_a_certificate_other_than_the_confirmed_one_is_refused_even_when_the_system_trusts_it", "check_pinned"),
    "The Spoolman address did not return a successful read.": ("read", "test_a_redirect_is_refused_by_the_preflight_as_by_the_capture", "_NoRedirect"),
    "A Spoolman page is too large to import.": ("read", "test_a_page_over_the_byte_limit_is_refused", "SourceAnswer"),
    "The source's certificate is not trusted": ("certificate", "test_a_certificate_that_does_not_verify_is_refused_until_its_fingerprint_is_given", "probe"),
    "The Spoolman address could not be read": ("source", "test_a_source_that_does_not_answer_is_refused", "READ_ERRORS"),
    "The source's field definitions cannot be read.": ("read", "test_fields_and_settings_the_capture_cannot_read_are_refused", "read_extras"),
    "The source's settings cannot be read.": ("read", "test_fields_and_settings_the_capture_cannot_read_are_refused", "read_extras"),
    "That address did not answer like a Spoolman.": ("version-source", "test_an_unsupported_source_version_is_refused", "probe"),
    "That address is this Hub's own inventory, not a Spoolman.": ("source", "test_the_preflight_makes_the_checks_the_capture_repeats", "probe"),
    "Spoolman ": ("version-source", "test_an_unsupported_source_version_is_refused", "probe"),
    "The source changed between two reads": ("writers", "test_a_writer_active_on_a_remote_source_is_refused_and_import_anyway_lets_it_through", "compare_reads"),
    "Automatic migration requires the Hub-managed": ("source", "test_the_preflight_and_the_capture_make_one_source_decision", "choose_source"),
    "The managed Spoolman service must be enabled": ("freeze", "test_the_preflight_makes_the_checks_the_capture_repeats", "managed_checks"),
    "The managed Spoolman SQLite file is unavailable.": ("freeze", "test_the_managed_checks_of_the_capture_are_made_by_the_preflight", "managed_checks"),
    "The Spoolman SQLite file changed before migration.": ("exempt", "a race inside the writer freeze: the file is swapped between the pin and the lock; nothing before the freeze can see it"),
    "Spoolman restarted during the inventory capture.": ("exempt", "a race inside the writer freeze: the process changes while the pages are read; the capture checks it again"),
    "Give the Spoolman address.": ("exempt", "the console's import with no address; the update always has one (the default fills a missing key)"),
    "Upload the Spoolman file first.": ("exempt", "the file source belongs to the console and CLI import, not to the update"),
    "Unknown source.": ("exempt", "an internal kind check; the update builds its source from the decision"),
}
CAPTURE_FUNCTIONS = {"_download", "_capture", "_systemctl", "_source_pid", "_owns_source", "__init__", "get", "_read_api", "_read_extras",
                     "_version_of", "_capture_url", "_capture_managed", "capture"}  # what an address or managed source runs


def _capture_raises():
    """Every `raise MigrationError("...")` message (its first constant part) in the capture path of inventory_migration.py."""
    import ast
    text = (SERVER / "spoolwarden" / "inventory_migration.py").read_text(encoding="utf-8")
    found = []
    for fn in ast.walk(ast.parse(text)):
        if not isinstance(fn, ast.FunctionDef) or fn.name not in CAPTURE_FUNCTIONS:
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and getattr(node.exc.func, "id", "") == "MigrationError":
                arg = node.exc.args[0]
                first = arg.values[0] if isinstance(arg, ast.JoinedStr) else arg
                found.append((fn.name, first.value if isinstance(first, ast.Constant) else ""))
    return found


def test_every_refusal_the_capture_can_raise_has_a_preflight_counterpart():
    """P-A1: a refusal added to the capture without a check here (or a reason it is not the source's state) fails this."""
    raises = _capture_raises()
    assert len(raises) >= 30                                  # the walk found the capture path
    unmapped = [(fn, msg) for fn, msg in raises if not any(msg.startswith(key) for key in CAPTURE_REFUSALS)]
    assert unmapped == []
    assert [k for k in CAPTURE_REFUSALS if not any(msg.startswith(k) for _, msg in raises)] == []        # no stale entry
    for key, (check, why, *attr) in CAPTURE_REFUSALS.items():
        if check == "exempt":
            assert len(why) > 20, key
        else:
            assert callable(globals().get(why)), (key, why)
            assert hasattr(pf, attr[0]), (key, attr[0])        # the preflight code that makes the check
            assert check in {"read", "source", "freeze", "certificate", "version-source", "writers", "trust-cert"}


# ---------------------------------------------------------------- 28c: the managed checks never write, and the lows

def _wal_db(path: Path, *, keep_open: bool):
    """A WAL-mode database with one table; with `keep_open` the connection stays (a live Spoolman: -wal and -shm exist)."""
    import sqlite3
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t (a)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    if keep_open:
        return con
    con.close()
    return None


def _fingerprint(folder: Path, db: Path) -> dict:
    """What a read must leave alone: the folder's file names and each file's size, mtime, owner, mode and inode."""
    return {n: (lambda st: (st.st_size, st.st_mtime_ns, st.st_uid, st.st_mode, st.st_ino))((folder / n).stat())
            for n in sorted(os.listdir(folder))}


class _OpensOnFirstRead(dict):
    """The fake source's records: serving the vendor list is the first database request, and it opens the file then."""

    def __init__(self, rows: dict, path: str, held: list, opens: bool):
        super().__init__(rows)
        self.path = path  # the database file the fake source holds open once it served a read
        self.held = held  # the open file objects (closed by the test)
        self.opens = opens  # False: a source that never opens the file

    def get(self, key, default=None):
        if key == "vendor" and self.opens and not self.held:
            self.held.append(open(self.path, "rb"))
        return super().get(key, default)


_REAL_OWNS_FILE = pf.owns_file  # the /proc check itself, before the autouse fixture replaces it


@pytest.mark.skipif(os.name == "nt", reason="/proc file descriptors (Linux)")
@pytest.mark.parametrize("opens, refused", [(True, False), (False, True)])
def test_a_managed_source_that_opens_its_database_at_the_first_request_passes_the_preflight(hub, local_source, monkeypatch, opens, refused):
    """F-RC-b1: a source that has served nothing holds no file yet; the preflight makes one read, then looks again."""
    _managed_hub(hub, local_source, monkeypatch)
    held: list = []
    local_source.data = _OpensOnFirstRead(local_source.data, hub.source_db, held, opens)
    monkeypatch.setattr(pf, "owns_file", _REAL_OWNS_FILE)
    monkeypatch.setattr(pf, "main_pid", lambda unit: os.getpid())       # this process stands for the source
    try:
        found = run_pf(hub)
    finally:
        for fh in held:
            fh.close()
    assert (names(found) == ["freeze"] and "does not hold" in found[0].message) if refused else found == []


def test_the_managed_checks_open_the_database_read_only_and_last(tmp_path, monkeypatch):
    """PF2-A2: a root connection must not create -wal/-shm files the spoolman user cannot write: no rw open, and no open
    at all unless the process systemd holds is running and holds that file."""
    db = tmp_path / "spoolman.db"
    _wal_db(db, keep_open=False)
    events = []
    real = pf.sqlite3.connect
    monkeypatch.setattr(pf.sqlite3, "connect", lambda target, *a, **k: events.append(target) or real(target, *a, **k))
    monkeypatch.setattr(pf, "main_pid", lambda unit: events.append("main_pid") or 4242)
    monkeypatch.setattr(pf, "owns_file", lambda pid, info: events.append("owns_file") or True)
    size, found = pf.managed_checks(db)
    assert found == [] and len(events) == 3 and events[:2] == ["main_pid", "owns_file"]
    assert events[2] == f"file:{db}?mode=ro&immutable=1" and not any("mode=rw" in str(e) for e in events)
    events.clear()
    monkeypatch.setattr(pf, "owns_file", lambda pid, info: events.append("owns_file") or False)
    assert names(pf.managed_checks(db)[1]) == ["freeze"] and events == ["main_pid", "owns_file"]        # not opened
    events.clear()
    monkeypatch.setattr(pf, "main_pid", lambda unit: events.append("main_pid") or 0)
    assert names(pf.managed_checks(db)[1]) == ["freeze"] and events == ["main_pid"]


@pytest.mark.skipif(os.name == "nt", reason="file owners and modes (Linux)")
@pytest.mark.parametrize("live", [True, False])
def test_the_managed_checks_leave_a_wal_database_and_its_folder_unchanged(tmp_path, live):
    """No -wal/-shm/-journal appears, and no file's size, mtime, owner, mode or inode changes (run as the test user)."""
    db = tmp_path / "spoolman.db"
    holder = _wal_db(db, keep_open=live)
    before = _fingerprint(tmp_path, db)
    assert ("spoolman.db-wal" in before) is live
    size, found = pf.managed_checks(db)
    assert found == [] and size >= db.stat().st_size
    assert _fingerprint(tmp_path, db) == before
    assert not [n for n in os.listdir(tmp_path) if n.endswith(("-wal", "-shm", "-journal")) and not live]
    if holder:
        holder.close()


def test_the_managed_extras_are_refused_not_crashed_on(server_env):
    """PF2-A1: a field list or setting of the wrong shape was a TypeError or KeyError on the managed path."""
    im = server_env.im

    def serving(fields, settings):
        return lambda path: ((fields if "/field/" in path else settings), None, 1)

    with pytest.raises(im.MigrationError, match="field definitions"):
        im._read_extras(serving({"not": "a list"}, {}))
    with pytest.raises(im.MigrationError, match="field definitions"):
        im._read_extras(serving([1], {}))
    with pytest.raises(im.MigrationError, match="settings cannot be read"):
        im._read_extras(serving([], []))
    fields, settings = im._read_extras(serving([], {"a": {"is_set": True}, "b": {"is_set": True, "value": 5},
                                                    "c": {"is_set": True, "value": "x"}, "d": {"is_set": False, "value": "y"}}))
    assert fields == [] and settings == {"c": "x"}                      # an entry with no (or no text) value is skipped
    import inspect
    assert "_read_extras(" in inspect.getsource(im._capture_managed) and "_read_extras(" in inspect.getsource(im._read_api)


def test_only_the_update_runs_the_cutover_that_leaves_a_pending_report():
    """RR2-A2: `_run_apply` marks the Hub as migrated by the update when it finds a pending report; that is right only
    while the update's `run` is the one caller of `cutover`."""
    callers = sorted(p.name for p in (SERVER / "spoolwarden").rglob("*.py") if ".cutover(" in p.read_text(encoding="utf-8"))
    assert callers == ["update_migration.py"]
