"""Systemd unit, drop-in, and permission tables/helpers."""
from __future__ import annotations

import ipaddress
import os
import re
import subprocess
import sys
from pathlib import Path

from .. import config, envnames, hostlayout, hubport, modules
from ..core.constants import FileMode
from ..modules import ModuleError
from ..station import voice

UNIT_FILE_MODES: dict[str, FileMode] = {
    "unit": FileMode.PUBLIC_FILE,
    "dropin": FileMode.PUBLIC_FILE,
    "secret": FileMode.SECRET_FILE,
    "script": FileMode.PUBLIC_DIR,
    "tls_dir": FileMode.GROUP_DIR,
    "private_dir": FileMode.PRIVATE_DIR,
}

SPOOLMAN_INFO = "http://127.0.0.1:7912/api/v1/info"
STATION_UNIT = "filament-kit-station.service"
WEB_UNIT = "filament-kit-web.service"
# the setup page's run folder exists from boot (the helper socket and the apply log live there), 750 root:filament-kit
SETUP_TMPFILES = "/etc/tmpfiles.d/filament-kit-setup.conf"
SETUP_TMPFILES_TEXT = "d /run/filament-kit-setup 0750 root filament-kit -\n"
DROPIN = "/etc/systemd/system/filament-kit-station.service.d/kit.conf"
SPOOLMAN_DROPIN = "/etc/systemd/system/spoolman.service.d/kit.conf"
ENTERPRISE_EGRESS_DROPIN = "/etc/systemd/system/filament-kit.service.d/20-enterprise-egress.conf"
# the root LDAP sync unit (filament-kit-ldap-sync.service): the directory's addresses only (I8)
LDAP_SYNC_EGRESS_DROPIN = "/etc/systemd/system/filament-kit-ldap-sync.service.d/20-enterprise-egress.conf"
# I13 (F-052): every unit that reads or writes enterprise secrets loads the master key as the encrypted credential
# (enterprise/secrets_store.py) through this drop-in; the backup unit no longer reads the master key (design §11.1),
# and the root command line decrypts it itself (systemd-creds)
ENTERPRISE_KEY_UNITS = ("filament-kit.service", "filament-kit-setup@.service", "filament-kit-setup-job@.service")
_RETIRED_ENTERPRISE_KEY_UNITS = ("filament-kit-backup.service",)
ENTERPRISE_KEY_DROPIN = "/etc/systemd/system/{unit}.d/30-enterprise-master-key.conf"
ENTERPRISE_DB_UNITS = ("filament-kit.service", "filament-kit-web.service", "filament-kit-setup@.service")
ENTERPRISE_DB_DROPIN = "/etc/systemd/system/{unit}.d/40-enterprise-db.conf"
ENTERPRISE_DB_REMOTE_DROPIN = "/etc/systemd/system/{unit}.d/41-enterprise-db-remote.conf"
POSTGRES_CORE_DROPIN = "/etc/systemd/system/postgresql@{major}-spoolwarden.service.d/40-spoolwarden.conf"
_ENTERPRISE_EGRESS_TOGGLES = ("oidc_sso", "acme_enabled", "ldap_sso", "siem_forwarding")
# station.page_from: which addresses the station's unit admits for its page, besides station.allow

UDEV_RULE = "/etc/udev/rules.d/99-zz-filament-kit-station.rules"
OLD_UDEV_RULE = "/etc/udev/rules.d/99-filament-kit-station.rules"
UDEV_TEXT = (
    "# DYMO scale: let the station user read it without being root\n"
    'SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0922", GROUP="filament-kit-station", MODE="0640"\n'
)
# A timer/path unit starts its companion service; both files must be installed.
_COMPANION = {
    "filament-kit-build.path": "filament-kit-build.service",
    "filament-kit-library.timer": "filament-kit-library.service",
    "filament-kit-backup.timer": "filament-kit-backup.service",
    "filament-kit-update.timer": "filament-kit-update.service",
    # Enterprise: the egress drop-in rewritten hourly from the endpoints' current addresses (refresh_enterprise_egress)
    "filament-kit-egress.timer": "filament-kit-egress.service",
    # Enterprise: database maintenance every 15 minutes (spool drain, partitions, retention, cleanup, drill)
    "filament-kit-db-maint.timer": "filament-kit-db-maint.service",
    # Enterprise: the hourly LDAP sync pass, as root (account changes are the helper role's, not the kit service's)
    "filament-kit-ldap-sync.timer": "filament-kit-ldap-sync.service",
    # reverse pairing: the root side that saves a pairing the station received
    "filament-kit-station-pair.path": "filament-kit-station-pair.service",
    # the setup page's root helper: one instance per request, and the page's background jobs
    "filament-kit-setup.socket": ("filament-kit-setup@.service", "filament-kit-setup-job@.service"),
}


def _uniq(items) -> list[str]:
    out: list[str] = []
    for i in items:
        if i not in out:
            out.append(i)
    return out


def _env_assign(a: str) -> str:
    """systemd splits Environment= on spaces; quote a whole assignment that has any."""
    if "\n" in a or "\r" in a:
        raise ModuleError(f"a line break in a station setting ({a.split('=')[0]}); fix: put the value on one line")
    a = a.replace("%", "%%")  # systemd expands %-specifiers in Environment=
    if any(c in a for c in ' 	"'):
        return '"' + a.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return a


def _voice_path(name: str | None) -> str:
    """The Piper model the station loads: station.voice from the voice table (station/voice.py), else its DEFAULT."""
    try:
        return voice.model_path(config.paths().opt.as_posix() + "/resources/voice", name)
    except ValueError as e:
        raise ModuleError(f"station.voice: {e}; fix: pick one of those, or unset it for the default") from None


SPOOLMAN_HOST_DEFAULT = "0.0.0.0"
# the one value that keeps Spoolman to this machine: apply accepts only it besides the default, and the status warning
# (spoolman_open) treats only it as closed, read back from the unit apply wrote (spoolman_bind)
SPOOLMAN_LOCAL_HOST = "127.0.0.1"
SPOOLMAN_HOSTS = (SPOOLMAN_HOST_DEFAULT, SPOOLMAN_LOCAL_HOST)
SPOOLMAN_EXEC = "/opt/spoolman/venv/bin/python -m uvicorn spoolman.main:app --host {host} --port 7912"
UNIT_ROOT = Path("/")       # where spoolman_bind reads the unit files (tests point it at a folder)


def spoolman_host(cfg: dict) -> str:
    """`spoolman.host`, else SPOOLMAN_HOST_DEFAULT; refuses any other value (the Hub calls Spoolman on 127.0.0.1)."""
    host = (cfg.get("spoolman") or {}).get("host")
    if host is None:
        return SPOOLMAN_HOST_DEFAULT
    if host not in SPOOLMAN_HOSTS:
        raise modules.ModuleError(f"spoolman.host: {host!r} is not one of {', '.join(SPOOLMAN_HOSTS)} "
                                  "(0.0.0.0: every address; 127.0.0.1: this machine only)")
    return host


def _spoolman_local(cfg: dict) -> bool:
    """spoolman.host keeps Spoolman to this machine."""
    return (cfg.get("spoolman") or {}).get("host") == SPOOLMAN_LOCAL_HOST


def spoolman_bind() -> str:
    """The address Spoolman listens on as its unit stands now: the --host of the last ExecStart in the kit's drop-in
    (what apply wrote), else the unit's own 0.0.0.0. Not the setting: a value apply refused, or one not applied yet,
    does not count."""
    text = _read_text(_under(UNIT_ROOT, SPOOLMAN_DROPIN)) or ""
    starts = [ln[len("ExecStart="):] for ln in text.splitlines() if ln.startswith("ExecStart=")]
    found = re.search(r"--host (\S+)", starts[-1]) if starts and starts[-1] else None
    return found[1] if found else SPOOLMAN_HOST_DEFAULT


def spoolman_open() -> bool:
    """Spoolman answers beyond this machine: the status warning's one rule."""
    return spoolman_bind() != SPOOLMAN_LOCAL_HOST


def spoolman_dropin(cfg: dict) -> str:
    """Spoolman's listener has no sign-in, so the unit answers only these. The same rule covers what Spoolman sends, so
    its external filament database (not used by the kit) needs its address in `spoolman.allow`. A spoolman.host other
    than the unit's own 0.0.0.0 replaces the unit's listen address."""
    text = f"[Service]\nIPAddressDeny=any\nIPAddressAllow={' '.join(['localhost', *spoolman_allow(cfg)])}\n"
    host = spoolman_host(cfg)
    if host != SPOOLMAN_HOST_DEFAULT:
        text += f"Environment=SPOOLMAN_HOST={host}\nExecStart=\nExecStart={SPOOLMAN_EXEC.format(host=host)}\n"
    _check_unit_text(text)
    return text


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _unit_files(unit: str) -> list[str]:
    extra = _COMPANION.get(unit, ())
    return [unit, *((extra,) if isinstance(extra, str) else extra)]


WRAPPER = "/usr/local/bin/spoolwarden"
AVAHI_FILE = "/etc/avahi/services/filament-kit.service"
SLEEP_TARGETS = ["sleep.target", "suspend.target", "hibernate.target", "hybrid-sleep.target"]
ALSA_CONTROLS = ("Master", "Headphone", "Speaker", "PCM")
_AGAIN = "run `sudo spoolwarden modules apply` again"
# Wait for the dpkg lock instead of failing at once: on a fresh Ubuntu, unattended-upgrades often holds it.
APT = ["apt-get", "-o", "DPkg::Lock::Timeout=300"]

# What to try when a step fails; printed after `FAIL <step>`. <arg> is the action's argument.
_HINTS = {
    "apt": f"check the network and run `sudo apt-get update`, then {_AGAIN}",
    "apt_lean": f"check the network and run `sudo apt-get update`, then {_AGAIN}",
    "user": f"see the useradd message above, then {_AGAIN}",
    "spoolman_fetch": f"see the Spoolman messages above, then {_AGAIN}",
    "spoolman_allow": f"check the disk is writable, then {_AGAIN}",
    "install_unit": f"run the install command again: {config.GET_COMMAND} (the unit files live in {hostlayout.OPT_RESOURCES_DIR})",
    "install_file": f"check the disk is writable, then {_AGAIN}",
    "station_pairing_owner": f"check the station's user exists (id {hostlayout.STATION_USER}), then {_AGAIN}",
    "remove_file": "remove it by hand: sudo rm <arg>",
    "enable": "see: journalctl -u <arg>",
    "daemon_reload": "see: journalctl -b",
    "udev_reload": "see: journalctl -b -u systemd-udevd",
    "remove_pkg": "remove it by hand: sudo apt-get remove <arg>",
    "disable_ext": "disable it by hand: sudo systemctl disable --now <arg>",
    "mask_sleep": "mask them by hand: sudo systemctl mask " + " ".join(SLEEP_TARGETS),
    "wait_http": "Spoolman did not answer on port 7912; see: journalctl -u spoolman",
    "remote_install": f"see the messages above (nginx -t shows config errors), then {_AGAIN}",
    "remote_route": "see: nginx -t and journalctl -u nginx; list routes with: sudo /usr/local/sbin/mcp-route ls",
    "remote_unpin": "remove it by hand: sudo rm /etc/systemd/system/certbot.timer.d/acme-window.conf",
    "remote_off": ("remove the kit's files by hand: sudo /usr/local/sbin/mcp-route rm <arg>; sudo rm "
                   "/etc/nginx/conf.d/filament-kit-router.conf /etc/letsencrypt/renewal-hooks/deploy/filament-kit"),
    "ensure_fields": "check Spoolman answers, then: sudo spoolwarden ensure-fields",
    "enterprise_db_prep": f"check /etc/postgresql-common/createcluster.d is writable, then {_AGAIN}",
    "enterprise_db": f"check the database service with `sudo spoolwarden enterprise db status`, then {_AGAIN}",
}


SERVER_WAIT_TERMINAL = 30          # seconds
SERVER_WAIT_NO_TERMINAL = 120      # a small machine just after a package install; running out fails the apply


class ApplyError(Exception):
    """A step failed; the `FAIL` and `fix:` lines are already printed."""


_UNIT_LINE = re.compile(r"[\x20-\x7e]*")


def _check_unit_text(text: str) -> None:
    """A drop-in apply writes holds printable ASCII lines only (no NUL, CR or other control character a value could
    smuggle a directive with); anything else is refused."""
    for line in text.split("\n"):
        if not _UNIT_LINE.fullmatch(line):
            raise ApplyError(f"refused to write a unit line with a control character: {line[:60]!r}")


def spoolman_allow(cfg: dict) -> list[str]:
    """The networks that may reach the spoolman module's listener: `spoolman.allow` (a list of networks, for a Docker,
    Tailscale or other range), else `web.lan`. Refuses a bad entry, and "every address": the listener has no sign-in."""
    own = (cfg.get("spoolman") or {}).get("allow")
    nets = own if own is not None else config._merge(config.DEFAULTS["web"], cfg.get("web") or {}).get("lan")
    key = "spoolman.allow" if own is not None else "web.lan"
    if not isinstance(nets, list):
        raise modules.ModuleError(f"{key} must be a list of networks")
    out = []
    for n in nets:
        try:
            net = ipaddress.ip_network(str(n).strip(), strict=False)
        except ValueError:
            raise modules.ModuleError(f"{key}: {n!r} is not a network") from None
        if net.prefixlen == 0:
            raise modules.ModuleError(f"{key}: {n!r} is every address; the listener has no sign-in")
        out.append(str(net))
    return _uniq(out)


def run_checked(cmd: list[str]) -> None:
    # apt never reads the terminal: a question would wait for nobody, and a background job reading it stops
    stdin = subprocess.DEVNULL if cmd and cmd[0] == "apt-get" else None
    subprocess.run(cmd, check=True, stdin=stdin, env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))


def _no_systemd() -> bool:
    return envnames.env_for_old("FK_NO_SYSTEMD") == "1"


def _under(root: Path, path: str | Path) -> Path:
    return root / Path(path).as_posix().lstrip("/\\")


class _Exec:
    """Runs commands (or, with FK_NO_SYSTEMD=1, prints them) and writes files under `root`."""

    def __init__(self, run, resources: Path, root: Path):
        self.dry = _no_systemd()
        self._run = run
        self.resources = resources
        self.root = root
        self.pg_prep: dict = {}

    def cmd(self, cmd: list[str]) -> None:
        if self.dry:
            print("would run: " + " ".join(cmd))
            return
        # stdout is block-buffered when piped to a log: our "==>" lines must come before the command's output
        sys.stdout.flush()
        self._run(cmd)

    def ok(self, cmd: list[str]) -> bool:
        """Run a command whose failure is harmless (or is the answer, for a probe)."""
        try:
            self.cmd(cmd)
            return True
        except (subprocess.CalledProcessError, OSError):
            return False

    def probe(self, cmd: list[str]) -> bool:
        """A command whose exit status is the answer; its output (a uid, a package status, `no such user`) would
        only look like an error in the install log, so it goes nowhere."""
        if self.dry:
            return True
        try:
            if self._run is run_checked:
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                self._run(cmd)
            return True
        except (subprocess.CalledProcessError, OSError):
            return False

    def write(self, dest: str, data: bytes, mode: int, owner: str = "") -> Path:
        path = _under(self.root, dest)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        os.chmod(path, mode)
        if owner:
            self.cmd(["chown", owner, str(path)])
        return path


def write_hub_dropin(ex: _Exec, port: int) -> None:
    """The Hub unit's capability drop-in (hubport.dropin_text): written for a port below 1024, removed for any other,
    so a Hub on 8710 runs with the empty capability sets of its unit file. Takes effect at the next daemon-reload."""
    text = hubport.dropin_text(port)
    if text is None:
        f = _under(ex.root, hubport.HUB_DROPIN)
        if f.exists():
            f.unlink()
            try:
                f.parent.rmdir()
            except OSError:
                pass
        return
    ex.write(hubport.HUB_DROPIN, text.encode("utf-8"), int(FileMode.PUBLIC_FILE), "")


def write_avahi(ex: _Exec, port: int) -> None:
    """The network advert with the Hub's real port, then avahi reloaded (restarted when it will not reload)."""
    text = (ex.resources / "avahi" / "filament-kit.service").read_text(encoding="utf-8")
    ex.write(AVAHI_FILE, text.replace("<port>8710</port>", f"<port>{port}</port>").encode("utf-8"), int(FileMode.PUBLIC_FILE))
    ex.cmd(["systemctl", "enable", "--now", "avahi-daemon"])
    if not ex.ok(["systemctl", "reload", "avahi-daemon"]):
        ex.cmd(["systemctl", "restart", "avahi-daemon"])


def enterprise_key_dropin_text() -> str:
    """The drop-in that gives a unit the master key as the encrypted credential (I13)."""
    from ..enterprise import secrets_store
    text = ("# Written by spoolwarden modules apply: the enterprise master key as an encrypted systemd credential\n"
            "# (sudo spoolwarden enterprise key-mode file turns it back into the key file)\n"
            "[Service]\n"
            f"LoadCredentialEncrypted={secrets_store.CREDENTIAL_NAME}:{secrets_store.credential_path()}\n"
            f"Environment={secrets_store.MODE_ENV}=credential\n")
    _check_unit_text(text)
    return text


def _write_enterprise_key_dropins(ex: _Exec, on: bool) -> bool:
    """Each ENTERPRISE_KEY_UNITS drop-in written (`on`) or removed; True when one changed. Also removes any stale
    master-key drop-in left on retired units such as filament-kit-backup.service."""
    changed = False
    text = enterprise_key_dropin_text() if on else None
    for unit in ENTERPRISE_KEY_UNITS:
        dest = ENTERPRISE_KEY_DROPIN.format(unit=unit)
        f = _under(ex.root, dest)
        old = _read_text(f)
        if text is not None and old != text:
            ex.write(dest, text.encode("utf-8"), int(FileMode.PUBLIC_FILE))
            changed = True
        elif text is None and old is not None and not ex.dry:
            f.unlink()
            changed = True
    for unit in _RETIRED_ENTERPRISE_KEY_UNITS:
        f = _under(ex.root, ENTERPRISE_KEY_DROPIN.format(unit=unit))
        if f.exists() and not ex.dry:
            f.unlink()
            changed = True
    return changed


def enterprise_db_dropin_text(unit: str, *, major: int | None = 16, local: bool = True) -> str:
    """Render 40-enterprise-db.conf for a Hub unit (design §7.1, §7.5, §13.3)."""
    if not local:
        text = "[Service]\nLimitCORE=0\n"
    elif unit in ("filament-kit.service", "filament-kit-web.service"):
        pg_unit = f"postgresql@{int(major or 16)}-spoolwarden.service"
        text = (
            "[Unit]\n"
            f"Wants={pg_unit}\n"
            f"After={pg_unit}\n"
            "[Service]\n"
            "SupplementaryGroups=spoolwarden-db\n"
            "LimitCORE=0\n"
        )
    elif unit == "filament-kit-setup@.service":
        pg_unit = f"postgresql@{int(major or 16)}-spoolwarden.service"
        text = (
            "[Unit]\n"
            f"After={pg_unit}\n"
            "[Service]\n"
            "LimitCORE=0\n"
        )
    else:
        text = "[Service]\nLimitCORE=0\n"
    _check_unit_text(text)
    return text


def postgres_core_dropin_text() -> str:
    """Render 40-spoolwarden.conf disabling core dumps on the local PostgreSQL cluster (design §7.1, §13.3)."""
    text = "[Service]\nLimitCORE=0\n"
    _check_unit_text(text)
    return text


def _write_enterprise_db_dropins(
    ex: _Exec,
    *,
    on: bool,
    major: int | None = None,
    local: bool = True,
    remote_dropins: dict[Path, str] | None = None,
) -> bool:
    """Write or remove 40-enterprise-db.conf, 40-spoolwarden.conf, and 41-enterprise-db-remote.conf drop-ins."""
    changed = False
    if on:
        for unit in ENTERPRISE_DB_UNITS:
            dest = ENTERPRISE_DB_DROPIN.format(unit=unit)
            text = enterprise_db_dropin_text(unit, major=major, local=local)
            if _read_text(_under(ex.root, dest)) != text:
                ex.write(dest, text.encode("utf-8"), int(FileMode.PUBLIC_FILE))
                changed = True
        if local and major is not None:
            pg_dest = POSTGRES_CORE_DROPIN.format(major=int(major))
            pg_text = postgres_core_dropin_text()
            if _read_text(_under(ex.root, pg_dest)) != pg_text:
                ex.write(pg_dest, pg_text.encode("utf-8"), int(FileMode.PUBLIC_FILE))
                changed = True
            for unit in ENTERPRISE_DB_UNITS:
                rf = _under(ex.root, ENTERPRISE_DB_REMOTE_DROPIN.format(unit=unit))
                if rf.exists() and not ex.dry:
                    rf.unlink()
                    changed = True
        elif not local and remote_dropins:
            for dest_path, content in remote_dropins.items():
                _check_unit_text(content)
                dest = str(dest_path)
                if _read_text(_under(ex.root, dest)) != content:
                    ex.write(dest, content.encode("utf-8"), int(FileMode.PUBLIC_FILE))
                    changed = True
        return changed

    for unit in ENTERPRISE_DB_UNITS:
        for tmpl in (ENTERPRISE_DB_DROPIN, ENTERPRISE_DB_REMOTE_DROPIN):
            f = _under(ex.root, tmpl.format(unit=unit))
            if f.exists() and not ex.dry:
                f.unlink()
                changed = True
    sysd = _under(ex.root, "/etc/systemd/system")
    if sysd.is_dir() and not ex.dry:
        for pg_drop in sysd.glob("postgresql@*-spoolwarden.service.d/40-spoolwarden.conf"):
            pg_drop.unlink()
            changed = True
    return changed

