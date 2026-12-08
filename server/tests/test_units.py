"""Static checks on the systemd units and install scripts (Task 8, stage 4)."""
import configparser
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
INSTALL = ROOT / "install"
UNITS = INSTALL / "systemd"
NEW_UNITS = ["filament-kit-library.service", "filament-kit-library.timer",
             "filament-kit-build.service", "filament-kit-build.path"]


def _unit(name: str) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read_string((UNITS / name).read_text(encoding="utf-8"))
    return cp


def _text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


HARDENING = {"User": "filament-kit", "Group": "filament-kit", "ProtectSystem": "strict",
             "ReadWritePaths": "/var/lib/filament-kit", "NoNewPrivileges": "yes",
             "PrivateTmp": "yes", "ProtectHome": "yes"}


@pytest.mark.parametrize("name", ["filament-kit-build.service", "filament-kit-library.service"])
def test_oneshot_services_hardened(name):
    svc = _unit(name)["Service"]
    assert svc["Type"] == "oneshot"
    for k, v in HARDENING.items():
        assert svc[k] == v, k


def test_build_service():
    svc = _unit("filament-kit-build.service")["Service"]
    assert svc["ExecStart"] == "/opt/filament-kit/venv/bin/filament-kit profiles build"
    assert svc["IPAddressDeny"] == "any"
    # final review: a LAN spoolman_url must work in builds too; the same allowlist as the main service
    main = _unit("filament-kit.service")["Service"]
    assert svc["IPAddressAllow"] == main["IPAddressAllow"]
    assert "192.168.0.0/16" in svc["IPAddressAllow"].split() and "localhost" in svc["IPAddressAllow"].split()


def test_library_service_has_no_ip_lines():
    svc = _unit("filament-kit-library.service")["Service"]
    assert svc["ExecStart"] == "/opt/filament-kit/venv/bin/filament-kit library update --scheduled"
    assert "IPAddressDeny" not in svc and "IPAddressAllow" not in svc


def test_library_timer():
    cp = _unit("filament-kit-library.timer")
    assert cp["Timer"]["OnCalendar"] == "daily"
    assert cp["Timer"]["RandomizedDelaySec"] == "1h"
    assert cp["Timer"]["Persistent"] == "true"
    assert cp["Install"]["WantedBy"] == "timers.target"


def test_build_path_unit():
    cp = _unit("filament-kit-build.path")
    assert cp["Path"]["PathModified"] == "/var/lib/filament-kit/profiles/rebuild-request"
    assert cp["Path"]["Unit"] == "filament-kit-build.service"
    assert cp["Install"]["WantedBy"] == "multi-user.target"


def test_install_ships_units_and_state_dirs():
    """install.sh copies the units as resources; `modules apply` installs and enables them (apply.plan)."""
    text = _text(INSTALL / "install.sh")
    assert 'cp -R "$RES/systemd" "$RES/avahi" "$RES/remote" "$OPT/resources/"' in text
    assert ('install -d -m 750 -o filament-kit -g filament-kit '
            '"$STATE/profiles" "$STATE/library" "$STATE/library-local"') in text


def test_install_copies_the_printer_station_firmware_pair_as_a_resource():
    text = _text(INSTALL / "install.sh")
    assert '"$OPT/resources/reader/"' in text and "printer-station.bin" in text
    assert "reader/firmware/printer-station.bin" in _text(INSTALL.parent / "tools" / "make_release.sh")
    fw = INSTALL.parent / "reader" / "firmware"
    assert (fw / "printer-station.bin").read_bytes()[:1] == b"\xe9"          # an ESP32 image starts 0xE9
    assert (fw / "VERSION").read_text().strip().isdigit()


def test_install_copies_the_panel_firmware_pair_as_a_resource():
    text = _text(INSTALL / "install.sh")
    assert '"$OPT/resources/panel/"' in text and "intake-panel.bin" in text and "VERSION" in text
    rel = _text(INSTALL.parent / "tools" / "make_release.sh")
    assert "station/panel/firmware/intake-panel.bin" in rel
    fw = INSTALL.parent / "station" / "panel" / "firmware"
    assert (fw / "intake-panel.bin").read_bytes()[:1] == b"\xe9"  # a C3 merged image, untouched by line-ending rules
    assert (fw / "VERSION").read_text().strip().isdigit()
    assert "intake-panel-program.bin" in text and "intake-panel-program.bin" in rel
    assert (fw / "intake-panel-program.bin").read_bytes()[:1] == b"\xe9"
    assert "firmware/*.bin binary" in _text(INSTALL.parent / ".gitattributes")


def test_station_extra_has_esptool():
    assert "esptool==5.6.0" in _text(INSTALL.parent / "server" / "pyproject.toml")


def test_uninstall_fallback_lists_every_unit():
    units_line = next(ln for ln in _text(INSTALL / "uninstall.sh").splitlines()
                      if ln.strip().startswith('UNITS="filament-kit'))
    for name in NEW_UNITS + ["filament-kit-station.service", "spoolman.service", "filament-kit.service"]:
        assert name in units_line, name


STATION = {"User": "filament-kit-station", "Group": "filament-kit-station",
           "SupplementaryGroups": "dialout audio video",
           "ExecStart": "/opt/filament-kit/venv/bin/python -I -m spoolwarden.station",
           "Restart": "always", "ProtectSystem": "strict", "ProtectHome": "yes", "PrivateTmp": "yes",
           "NoNewPrivileges": "yes", "CapabilityBoundingSet": "", "IPAddressDeny": "any"}


def test_station_service():
    cp = _unit("filament-kit-station.service")
    svc = cp["Service"]
    for k, v in STATION.items():
        assert svc[k] == v, k
    assert "IPAddressAllow" not in svc  # only in the drop-in apply writes
    assert cp["Install"]["WantedBy"] == "multi-user.target"


def test_backup_excludes():
    # the nightly is written by spoolwarden/backup.py (nightly-tar), with the zip's own exclusion list (F-098, F-099)
    from spoolwarden import backup
    text = _text(INSTALL / "backup.sh")
    assert "spoolwarden.backup nightly-tar" in text and "--exclude" not in text
    for root, rel in (("var/lib/filament-kit", "profiles/live/system"), ("var/lib/filament-kit", "library/versions"),
                      ("var/lib/filament-kit", "profiles/builds/b1.tmp")):
        assert backup._excluded(root, rel), rel


def test_cli_wrapper_library_add_uses_stdin():
    text = _text(INSTALL / "spoolwarden-cli.sh")
    assert 'add ${rest[@]+"${rest[@]}"} - < "$file"' in text  # root opens the file; the service user reads it on stdin
    # the new name and the old spelling both read from stdin
    assert '{ [ "${1:-}" = catalog ] || [ "${1:-}" = library ]; } && [ "${2:-}" = add ]' in text
    assert 'run_as_user() { exec runuser -u filament-kit -- "$BIN" ' in text
    assert '[ ! -f "$file" ] || [ ! -r "$file" ]' in text  # a missing file is refused with a message
    refusal = text[text.index('[ ! -f "$file" ] || [ ! -r "$file" ]'):text.index('add ${rest[@]+"${rest[@]}"} - < "$file"')]
    assert "exit 2" in refusal                                # a usage error


def test_release_packages_path_units_and_keeps_library_out_of_the_wheel():
    text = _text(ROOT / "tools" / "make_release.sh")
    assert "install/systemd/*.path" in text
    assert "spoolwarden/library_data/index.json" not in text     # no bundled-index check any more
    assert "spoolwarden/library_data/library/" in text           # the wheel must not carry entries
    assert "build_library_asset.py" in text


def test_readme_final_review_points():
    """Final review: the user guide (moved out of the README by F2) documents restore-deleted, the real pairing
    order, that devices forget covers the PC, and that a catalog rollback is undone by the next scheduled update unless
    updates are off."""
    readme = _text(ROOT / "docs" / "user-guide.md")
    assert "sudo spoolwarden presets restore-deleted" in readme
    pair = readme[readme.index("## Pair your PC"):readme.index("## Everyday commands")]
    assert pair.index("Finish") < pair.index("paste the link")
    assert "Pair this PC with the Hub now" in pair
    row = next(line for line in readme.splitlines() if line.startswith("| `devices forget <device>`"))
    assert "Unpair a device" in row
    assert "sudo spoolwarden devices forget <device>" in pair  # the PC is removed with the same command
    lib = readme[readme.index("## Filament Catalog updates"):readme.index("## Troubleshooting")]
    assert '"schedule": "off"' in lib and "rollback" in lib and "next" in lib


def test_server_unit_does_not_name_spoolman():
    # the built-in inventory is the only backend: the Hub unit neither pulls in nor orders itself after spoolman.service
    unit = _unit("filament-kit.service")["Unit"]
    assert "spoolman.service" not in unit.get("Wants", "").split()
    assert "spoolman.service" not in unit.get("After", "").split()
