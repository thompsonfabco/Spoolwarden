"""hostlayout.py holds the host names the code and the unit files use today. Each constant is compared with the file or
source line it came from, so the module cannot drift from them."""
from pathlib import Path

import pytest

from spoolwarden import hostlayout as hl

ROOT = Path(__file__).resolve().parents[2]             # the repository root
PKG = "server/spoolwarden/"                           # the program's folder, relative to the root
UNIT_DIR = ROOT / "install" / "systemd"                # where the unit files are kept


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _unit(name: str) -> str:
    return (UNIT_DIR / name).read_text(encoding="utf-8")


# (constant, file the same text is in, text to find there; "" = the value itself, put in quotes in a .py file)
SOURCES = [
    ("ETC_DIR", PKG + "config.py", ""),
    ("STATE_DIR", PKG + "config.py", ""),
    ("BACKUPS_DIR", PKG + "config.py", ""),
    ("OPT_DIR", PKG + "config.py", ""),
    ("WEB_STATE_DIR", PKG + "config.py", ""),
    ("OPT_DIR", "install/install.sh", "OPT=/opt/filament-kit"),
    ("ETC_DIR", "install/install.sh", "ETC=/etc/filament-kit"),
    ("STATE_DIR", "install/install.sh", "STATE=/var/lib/filament-kit"),
    ("BACKUPS_DIR", "install/install.sh", "/var/backups/filament-kit"),
    ("OPT_RELEASES_DIR", "get.sh", "--keep /opt/filament-kit/releases"),
    ("STATION_ETC_DIR", "install/spoolwarden-cli.sh", "STATION_DIR=/etc/filament-kit-station"),
    ("STATION_ETC_DIR", PKG + "apply/station_sync.py", "/etc/filament-kit-station"),
    ("SETUP_RUN_DIR", PKG + "helper/_jobs.py", ""),
    ("SETUP_SOCKET_PATH", "install/systemd/filament-kit-setup.socket", "ListenStream=/run/filament-kit-setup/setup.sock"),
    ("SYSTEMD_DIR", PKG + "updates.py", 'UNIT_DIR = "/etc/systemd/system"'),
    ("SYSTEMD_DIR", "install/install.sh", "${FK_SYSTEMD_DIR:-/etc/systemd/system}"),
    ("VENV_SCRIPT", "install/spoolwarden-cli.sh", "BIN=/opt/filament-kit/venv/bin/filament-kit"),
    ("WRAPPER_PATH", "install/install.sh", "/usr/local/bin/filament-kit"),
    ("CLI_PATH", PKG + "apply/systemd_units.py", 'WRAPPER = "/usr/local/bin/spoolwarden"'),
    ("ACME_HOOK_PATH", PKG + "remote.py", ""),
    ("SETUP_TMPFILES", PKG + "apply/systemd_units.py", ""),
    ("STATION_DROPIN", PKG + "apply/systemd_units.py", ""),
    ("HUB_EGRESS_DROPIN", PKG + "apply/systemd_units.py", ""),
    ("LDAP_SYNC_EGRESS_DROPIN", PKG + "apply/systemd_units.py", ""),
    ("UDEV_RULE", PKG + "apply/systemd_units.py", ""),
    ("OLD_UDEV_RULE", PKG + "apply/systemd_units.py", ""),
    ("AVAHI_FILE", PKG + "apply/systemd_units.py", ""),
    ("ROUTER_CONF", PKG + "remote.py", ""),
    ("NGINX_DROPIN", PKG + "remote.py", ""),
    ("DEPLOY_HOOK_FILE", PKG + "remote.py", ""),
    ("MOONRAKER_POLICY_FILE", "install/systemd/filament-kit-moonraker-inventory.service", "--legacy-policy /etc/filament-kit-moonraker-inventory.json"),
    ("OLD_SETUP_APPLY_UNIT", "install/install.sh", "filament-kit-setup-apply.service"),
    ("FAILED_DIR", "install/systemd/filament-kit-web.service", "Environment=FK_FAILED_DIR=/var/lib/filament-kit-web/failed"),
    ("INVENTORY_STATE_DIR", "install/systemd/filament-kit-inventory.service", "/var/lib/spoolwarden-inventory/inventory.db"),
    ("HUB_USER", "install/systemd/filament-kit.service", "User=filament-kit\n"),
    ("HUB_GROUP", "install/systemd/filament-kit.service", "Group=filament-kit\n"),
    ("HUB_GROUP", "install/systemd/filament-kit-setup.socket", "SocketGroup=filament-kit\n"),
    ("WEB_USER", "install/systemd/filament-kit-web.service", "User=filament-kit-web\n"),
    ("WEB_USER", "install/systemd/filament-kit-web.service", "Group=filament-kit-web\n"),
    ("STATION_USER", "install/systemd/filament-kit-station.service", "User=filament-kit-station\n"),
    ("STATION_USER", "install/systemd/filament-kit-station.service", "Group=filament-kit-station\n"),
    ("INVENTORY_USER", "install/systemd/filament-kit-inventory.service", "User=spoolwarden-inventory\n"),
    ("INVENTORY_USER", "install/systemd/filament-kit-inventory.service", "Group=spoolwarden-inventory\n"),
    ("UNIT_PREFIX", PKG + "updates.py", 'u.startswith(("filament-kit", "spoolwarden-"))'),
]


@pytest.mark.parametrize("name,rel,needle", SOURCES, ids=[f"{n}@{r}" for n, r, _ in SOURCES])
def test_constant_matches_its_source(name, rel, needle):
    value = getattr(hl, name)
    if not needle:
        needle = f'"{value}"' if rel.endswith(".py") else value
    assert value in needle           # the text searched for is the value, not something near it
    assert needle in _text(rel)


def test_venv_names_are_built_from_the_opt_folder():
    assert hl.OPT_VENV_DIR == hl.OPT_DIR + "/venv"
    assert hl.VENV_SCRIPT == hl.OPT_VENV_DIR + "/bin/filament-kit"
    assert 'VENV="$OPT/venv"' in _text("install/install.sh")
    assert 'BIN=/opt/filament-kit/venv/bin/filament-kit' in _text("install/spoolwarden-cli.sh")
    assert '"venv" / "bin" / "filament-kit"' in _text(PKG + "updates.py")


def test_resources_folder_is_the_one_the_installer_fills():
    assert hl.OPT_RESOURCES_DIR == hl.OPT_DIR + "/resources"
    assert 'install -d -m 755 "$OPT/resources"' in _text("install/install.sh")


def test_unit_files_are_exactly_the_install_folder():
    assert sorted(hl.UNIT_FILES) == sorted(p.name for p in UNIT_DIR.iterdir() if p.is_file())
    assert len(set(hl.UNIT_FILES)) == len(hl.UNIT_FILES)


def test_unit_files_all_start_with_the_prefix_and_none_is_spoolman():
    assert hl.DATASTORE_CHECK_UNIT == "spoolwarden-datastore-check.service"
    assert [u for u in hl.UNIT_FILES if not u.startswith(hl.UNIT_PREFIX)] == [
        hl.DATASTORE_CHECK_UNIT, hl.ARCHIVE_EXPIRE_UNIT, hl.ARCHIVE_EXPIRE_TIMER]      # the newer names
    assert not any("spoolman" in u for u in hl.UNIT_FILES)
    assert not (UNIT_DIR / "spoolman.service").exists()


def test_unit_constants_are_in_the_list():
    units = {k: v for k, v in vars(hl).items() if k.endswith(("_UNIT", "_TIMER", "_PATH")) and k != "UNIT_PREFIX" and not k.startswith("OLD_")
             and isinstance(v, str) and v.startswith("filament-kit") and "." in v}
    assert units and set(units.values()) <= set(hl.UNIT_FILES)


def test_unit_names_the_code_uses_are_the_constants():
    systemd_units = _text(PKG + "apply/systemd_units.py")
    assert f'STATION_UNIT = "{hl.STATION_UNIT}"' in systemd_units
    assert f'WEB_UNIT = "{hl.WEB_UNIT}"' in systemd_units
    assert f'"{hl.SETUP_SOCKET_UNIT}": ("{hl.SETUP_TEMPLATE_UNIT}", "{hl.SETUP_JOB_TEMPLATE_UNIT}")' in systemd_units
    plan = _text(PKG + "apply/plan.py")
    assert f'A("enable", "{hl.SETUP_SOCKET_UNIT}")' in plan
    for timer, service in ((hl.BUILD_PATH, hl.BUILD_UNIT), (hl.LIBRARY_TIMER, hl.LIBRARY_UNIT),
                           (hl.BACKUP_TIMER, hl.BACKUP_UNIT), (hl.UPDATE_TIMER, hl.UPDATE_UNIT)):
        assert f'"{timer}": "{service}"' in systemd_units


def test_unit_files_start_what_the_constants_say():
    assert f"ExecStart={hl.VENV_SCRIPT} update --scheduled" in _unit(hl.UPDATE_UNIT)
    assert f"ExecStart={hl.OPT_VENV_DIR}/bin/python -I -m spoolwarden.station" in _unit(hl.STATION_UNIT)
    assert hl.OPT_RESOURCES_DIR.startswith(hl.OPT_DIR + "/")
    assert hl.VENV_SCRIPT.startswith(hl.OPT_VENV_DIR + "/bin/")
    assert hl.SETUP_SOCKET_PATH.startswith(hl.SETUP_RUN_DIR + "/")


def test_setup_unit_names_fill_the_template():
    assert hl.setup_unit("rollback") == "filament-kit-setup@rollback.service"
    assert hl.setup_job_unit("update") == "filament-kit-setup-job@update.service"
    assert "filament-kit-setup-job@rollback.service" in _text("install/spoolwarden-cli.sh")
    assert "filament-kit-setup-job@update.service" in _text("install/spoolwarden-cli.sh")
    assert hl.setup_unit("x") != hl.setup_job_unit("x")


def test_dropin_paths_match_the_code():
    systemd_units = _text(PKG + "apply/systemd_units.py")
    key = hl.UNIT_DROPIN_TEMPLATE.format(unit="{unit}", name=hl.KEY_DROPIN_NAME)
    assert f'"{key}"' in systemd_units
    assert f'"{hl.UNIT_DROPIN_TEMPLATE.format(unit="{unit}", name=hl.DB_DROPIN_NAME)}"' in systemd_units
    assert f'"{hl.UNIT_DROPIN_TEMPLATE.format(unit="{unit}", name=hl.DB_REMOTE_DROPIN_NAME)}"' in systemd_units
    assert "hostlayout.unit_dropin(hostlayout.HUB_UNIT, hostlayout.HUB_OPEN_DROPIN_NAME)" in systemd_units
    assert hl.unit_dropin(hl.HUB_UNIT, "20-enterprise-egress.conf") == hl.HUB_EGRESS_DROPIN
    assert hl.unit_dropin(hl.LDAP_SYNC_UNIT, "20-enterprise-egress.conf") == hl.LDAP_SYNC_EGRESS_DROPIN
    assert hl.unit_dropin(hl.STATION_UNIT, "kit.conf") == hl.STATION_DROPIN
    assert hl.unit_dropin(hl.BACKUP_UNIT, hl.KEY_DROPIN_NAME) in _text("install/install.sh").replace(
        "$SYSTEMD_DIR", hl.SYSTEMD_DIR)


def test_the_module_has_only_v1_names():
    values = [v for k, v in vars(hl).items() if k.isupper() and isinstance(v, str)]
    # The new datastore check and archive-expire units have no previously installed unit name to preserve.
    allowed = (hl.CLI_PATH, hl.INVENTORY_USER, hl.INVENTORY_STATE_DIR, hl.DATASTORE_CHECK_UNIT,
               hl.ARCHIVE_EXPIRE_UNIT, hl.ARCHIVE_EXPIRE_TIMER)
    assert values and all("spoolwarden" not in v or v in allowed for v in values)
