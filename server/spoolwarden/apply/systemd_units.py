"""Systemd unit, drop-in, and permission tables/helpers."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

from .. import backup_io, config, envnames, hostaddr, hostlayout, hubport, safe_fs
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

STATION_UNIT = "filament-kit-station.service"
WEB_UNIT = "filament-kit-web.service"
# the setup page's run folder exists from boot (the helper socket and the apply log live there), 750 root:filament-kit
SETUP_TMPFILES = "/etc/tmpfiles.d/filament-kit-setup.conf"
SETUP_TMPFILES_TEXT = "d /run/filament-kit-setup 0750 root filament-kit -\n"
DROPIN = "/etc/systemd/system/filament-kit-station.service.d/kit.conf"
SPOOLMAN_DROPIN = "/etc/systemd/system/spoolman.service.d/kit.conf"
HUB_OPEN_DROPIN = hostlayout.unit_dropin(hostlayout.HUB_UNIT, hostlayout.HUB_OPEN_DROPIN_NAME)  # the Hub may reach any address
ENTERPRISE_EGRESS_DROPIN = "/etc/systemd/system/filament-kit.service.d/20-enterprise-egress.conf"
# the root LDAP sync unit (filament-kit-ldap-sync.service): the directory's addresses only (I8)
LDAP_SYNC_EGRESS_DROPIN = "/etc/systemd/system/filament-kit-ldap-sync.service.d/20-enterprise-egress.conf"
# I13 (F-052): every unit that reads or writes enterprise secrets loads the master key as the encrypted credential
# (enterprise/secrets_store.py) through this drop-in; the backup unit no longer reads the master key (design §11.1),
# and the root command line decrypts it itself (systemd-creds). The preset build opens the printers' stored access codes;
# the library job, open to the internet, never gets the key (it asks the Hub for the token)
ENTERPRISE_KEY_UNITS = ("filament-kit.service", "filament-kit-setup@.service", "filament-kit-setup-job@.service",
                        hostlayout.BUILD_UNIT)
_RETIRED_ENTERPRISE_KEY_UNITS = ("filament-kit-backup.service",)
ENTERPRISE_KEY_DROPIN = "/etc/systemd/system/{unit}.d/30-enterprise-master-key.conf"
# The jobs under the service account: they read and write what the Hub keeps in the database, as the Hub does (F100).
HUB_JOB_DB_UNITS = ("filament-kit-build.service", "filament-kit-library.service")
# Every unit but the inventory ones that gets the database drop-in.
ENTERPRISE_DB_UNITS = ("filament-kit.service", "filament-kit-web.service", "filament-kit-setup@.service",
                       *HUB_JOB_DB_UNITS)
# The inventory units: their own drop-ins, beside the tuple above (that one also tells whether Enterprise was on).
INVENTORY_DB_UNITS = (hostlayout.INVENTORY_UNIT, hostlayout.MOONRAKER_INVENTORY_UNIT)
ENTERPRISE_DB_DROPIN = "/etc/systemd/system/{unit}.d/40-enterprise-db.conf"
ENTERPRISE_DB_REMOTE_DROPIN = "/etc/systemd/system/{unit}.d/41-enterprise-db-remote.conf"
DATASTORE_CHECK_REMOTE_DROPIN = ENTERPRISE_DB_REMOTE_DROPIN.format(
    unit=hostlayout.DATASTORE_CHECK_UNIT)    # the mode check's network lines, remote layouts only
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
    hostlayout.ARCHIVE_EXPIRE_TIMER: hostlayout.ARCHIVE_EXPIRE_UNIT,     # no module's: a converted Hub keeps its date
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
    # the station's remote update and restart: the root side that does what the station asked for
    hostlayout.STATION_OTA_PATH: hostlayout.STATION_OTA_UNIT,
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


# Until the listener (moonraker_takeover) and the status page stop asking: what Spoolman's old unit drop-in said.
SPOOLMAN_HOST_DEFAULT = "0.0.0.0"  # the address the retired Spoolman unit listened on without a drop-in
SPOOLMAN_LOCAL_HOST = "127.0.0.1"  # the one value that kept it to this machine
UNIT_ROOT = Path("/")       # where spoolman_bind reads the unit files (tests point it at a folder)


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
    "apt": "check the network and run `sudo apt-get update`; `apt-get -s install <arg>` says which package apt cannot "
           f"find; then {_AGAIN}",
    "apt_lean": f"check the network and run `sudo apt-get update`, then {_AGAIN}",
    "user": f"see the useradd message above, then {_AGAIN}",
    "apply_lock": "another Spoolwarden apply, update or migration is running and nothing was changed; wait until it "
                  f"ends, then {_AGAIN}",
    "datastore_record": "a leftover record: `sudo spoolwarden datastore verify`, then `sudo spoolwarden datastore "
                        f"clear`; a write failure: check /etc/spoolwarden-authority is writable, then {_AGAIN}",
    "datastore_check_enable": f"see: systemctl status {hostlayout.DATASTORE_CHECK_UNIT}, then {_AGAIN}",
    "datastore_recompute": "`sudo spoolwarden datastore verify` shows the facts; check /etc/spoolwarden-authority "
                           f"is writable, then {_AGAIN}",
    "native_init": f"check /var/lib/spoolwarden-inventory is writable and its disk is not full, then {_AGAIN}",
    "native_meta_init": f"check /var/lib/spoolwarden-inventory is writable and its disk is not full, then {_AGAIN}",
    "retire_spoolman": f"see the messages above, then {_AGAIN}",
    "install_unit": f"run the install command again: {config.INSTALL_AGAIN} (the unit files live in {hostlayout.OPT_RESOURCES_DIR})",
    "install_file": f"check the disk is writable, then {_AGAIN}",
    "station_pairing_owner": f"check the station's user exists (id {hostlayout.STATION_USER}), then {_AGAIN}",
    "remove_file": "remove it by hand: sudo rm <arg>",
    "enable": "see: journalctl -u <arg>",
    "daemon_reload": "see: journalctl -b",
    "udev_reload": "see: journalctl -b -u systemd-udevd",
    "remove_pkg": "remove it by hand: sudo apt-get remove <arg>",
    "disable_ext": "disable it by hand: sudo systemctl disable --now <arg>",
    "mask_sleep": "mask them by hand: sudo systemctl mask " + " ".join(SLEEP_TARGETS),
    "wait_http": "a service did not answer in time; see: journalctl -b",
    "remote_install": f"see the messages above (nginx -t shows config errors), then {_AGAIN}",
    "remote_route": "see: nginx -t and journalctl -u nginx; list routes with: sudo /usr/local/sbin/mcp-route ls",
    "remote_unpin": "remove it by hand: sudo rm /etc/systemd/system/certbot.timer.d/acme-window.conf",
    "remote_off": ("remove the kit's files by hand: sudo /usr/local/sbin/mcp-route rm <arg>; sudo rm "
                   "/etc/nginx/conf.d/filament-kit-router.conf /etc/letsencrypt/renewal-hooks/deploy/filament-kit"),
    "ensure_fields": "check the inventory answers, then: sudo spoolwarden ensure-fields",
    "enterprise_db_prep": f"check /etc/postgresql-common/createcluster.d is writable, then {_AGAIN}",
    "enterprise_key_mode": f"do what the message above says, then {_AGAIN}",
    "enterprise_db": f"check the database service with `sudo spoolwarden enterprise db status`, then {_AGAIN}",
}


SERVER_WAIT_TERMINAL = 30          # seconds
SERVER_WAIT_NO_TERMINAL = 120      # a small machine just after a package install; running out fails the apply


class ApplyError(Exception):
    """A step failed; the `FAIL` and `fix:` lines are already printed. `fix` is the error's own remedy, printed as
    the `fix:` line in place of the step's general one."""

    def __init__(self, message: str, *, fix: str = "") -> None:
        super().__init__(message)
        self.fix = fix  # what mends this error, empty when the step's hint does


_UNIT_LINE = re.compile(r"[\x20-\x7e]*")


def _check_unit_text(text: str) -> None:
    """A drop-in apply writes holds printable ASCII lines only (no NUL, CR or other control character a value could
    smuggle a directive with); anything else is refused."""
    for line in text.split("\n"):
        if not _UNIT_LINE.fullmatch(line):
            raise ApplyError(f"refused to write a unit line with a control character: {line[:60]!r}")


def run_checked(cmd: list[str], *, check: bool = True, capture_output: bool = False, text: bool = True,
                input: str | None = None) -> subprocess.CompletedProcess:  # noqa: A002 - subprocess.run's name
    """Run `cmd`; its output goes to the install log unless `capture_output` is set. The keywords are what the
    Enterprise database code (enterprise/store/cluster.py) asks of a runner: it reads `pg_lsclusters` and feeds
    PostgreSQL its SQL, so a runner that cannot capture output or take input would make it see no cluster."""
    # apt never reads the terminal: a question would wait for nobody, and a background job reading it stops
    stdin = subprocess.DEVNULL if cmd and (cmd[0] == "apt-get" or "--configure" in cmd) else None
    return subprocess.run(cmd, check=check, stdin=None if input is not None else stdin, capture_output=capture_output,
                          text=text, input=input, env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))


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
        self.ran_before: list[str] = []    # units running when the apply began, started again after a late refusal
        self.web_stopped = False           # the web app ran and web_state stopped it: a failed apply starts it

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
        new_folder = not path.parent.is_dir()   # its own entry has to reach the disk too
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.name.endswith(".d"):
            os.chmod(path.parent, int(FileMode.PUBLIC_DIR))     # one an earlier run made under a strict umask
        safe_fs.write_durable(path, data, mode)     # a unit file left empty by a power cut would take the Hub down
        os.chmod(path, mode)
        if new_folder:
            safe_fs.fsync_dir(path.parent.parent)
        if owner:
            self.cmd(["chown", owner, str(path)])
            if not self.dry and path.is_file():
                backup_io.sync_file(path)           # the owner is as needed after a restart as the content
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


def write_hub_open_dropin(ex: _Exec) -> None:
    """The Hub unit's any-address drop-in: written while `hostaddr.hub_open`, removed in every other case, so the
    packaged unit's address filter stands. Takes effect at the next daemon-reload."""
    if hostaddr.hub_open(config.load()):
        ex.write(HUB_OPEN_DROPIN, b"[Service]\nIPAddressAllow=any\n", int(FileMode.PUBLIC_FILE), "")
    else:
        remove_hub_open_dropin(_under(ex.root, HUB_OPEN_DROPIN))


def remove_hub_open_dropin(path: Path) -> None:
    """Remove the any-address drop-in at `path`, and its folder when nothing else is in it."""
    if not path.exists():
        return
    path.unlink()
    safe_fs.fsync_dir(path.parent)     # a power cut must not open the Hub again
    try:
        path.parent.rmdir()
    except OSError:
        pass                           # another drop-in, the administrator's own included


def mdns_on(cfg: dict) -> bool:
    """`security.mdns`: only a saved false switches the network advert off."""
    block = cfg.get("security")
    return not (isinstance(block, dict) and block.get("mdns") is False)


def write_avahi(ex: _Exec, port: int) -> None:
    """The network advert with the Hub's real port, or no advert while `security.mdns` is off, then avahi reloaded
    (restarted when it will not reload). avahi-daemon stays on either way: it also answers for `<hub>.local`."""
    if mdns_on(config.load()):
        text = (ex.resources / "avahi" / "filament-kit.service").read_text(encoding="utf-8")
        ex.write(AVAHI_FILE, text.replace("<port>8710</port>", f"<port>{port}</port>").encode("utf-8"),
                 int(FileMode.PUBLIC_FILE))
    else:
        f = _under(ex.root, AVAHI_FILE)
        if f.exists():
            f.unlink()
            safe_fs.fsync_dir(f.parent)     # a power cut must not bring the advert back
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


def web_key_dropin_text() -> str | None:
    """The drop-in that gives the web unit its own key (D456.2), None when there is no key to give."""
    from ..enterprise import secrets_store
    head = "# Written by spoolwarden modules apply: the key of the web unit's sealed secrets, never the master key\n[Service]\n"
    name = secrets_store.WEB_CREDENTIAL_NAME
    if os.path.lexists(secrets_store.web_credential_path()):
        text = (f"{head}LoadCredentialEncrypted={name}:{secrets_store.web_credential_path()}\n"
                f"Environment={secrets_store.MODE_ENV}=credential\n")
    elif os.path.lexists(secrets_store.web_key_path()):
        text = f"{head}LoadCredential={name}:{secrets_store.web_key_path()}\n"
    else:
        return None
    _check_unit_text(text)
    return text


def _write_web_key_dropin(ex: _Exec, on: bool) -> bool:
    """The web unit's key drop-in written or removed; True when it changed."""
    dest = ENTERPRISE_KEY_DROPIN.format(unit=WEB_UNIT)
    f = _under(ex.root, dest)
    old = _read_text(f)
    text = web_key_dropin_text() if on else None
    if text is not None and old != text:
        ex.write(dest, text.encode("utf-8"), int(FileMode.PUBLIC_FILE))
        return True
    if text is None and old is not None and not ex.dry:
        f.unlink()
        return True
    return False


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
    elif unit in ("filament-kit.service", "filament-kit-web.service", *HUB_JOB_DB_UNITS):
        pg_unit = f"postgresql@{int(major or 16)}-spoolwarden.service"
        # the two jobs only come after the database: a timer or a PC's request must not start one stopped by hand
        wants = "" if unit in HUB_JOB_DB_UNITS else f"Wants={pg_unit}\n"
        text = (
            "[Unit]\n"
            f"{wants}"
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


def inventory_db_dropin_text(*, local: bool, source_exists: Callable[[str], bool]) -> str:
    """Render 40-enterprise-db.conf for an inventory unit: the database socket's group and `database.xml`.

    No Wants= or After= on the cluster: the inventory uses its own file until the move to PostgreSQL and starts
    without a database."""
    from ..enterprise.store import cluster, conninfo

    text = "[Service]\n" + ("SupplementaryGroups=spoolwarden-db\n" if local else "") + "LimitCORE=0\n"
    # ENTERPRISE_PG: the writer locks of the inventory services, shared by both and kept when one of them stops
    text += "RuntimeDirectory=spoolwarden-inventory\nRuntimeDirectoryPreserve=yes\n"
    lines = conninfo.inventory_credential_lines(conninfo.DATABASE_XML_CREDENTIAL, cluster.database_xml_path().as_posix(),
                                                source_exists)
    text += "".join(f"{line}\n" for line in lines)
    _check_unit_text(text)
    return text


def inventory_remote_dropins(ex: _Exec, cfg: dict) -> dict[Path, str]:
    """The inventory units' 41-enterprise-db-remote.conf, with the credential files that exist now."""
    from ..enterprise.store import remote

    render = getattr(remote, "render_inventory_dropins", None)    # absent in test doubles
    return {} if render is None else render(cfg, INVENTORY_DB_UNITS, lambda src: _under(ex.root, src).is_file())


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
        inv_text = inventory_db_dropin_text(local=local, source_exists=lambda src: _under(ex.root, src).is_file())
        for unit in INVENTORY_DB_UNITS:
            dest = ENTERPRISE_DB_DROPIN.format(unit=unit)
            if _read_text(_under(ex.root, dest)) != inv_text:
                ex.write(dest, inv_text.encode("utf-8"), int(FileMode.PUBLIC_FILE))
                changed = True
        if local and major is not None:
            pg_dest = POSTGRES_CORE_DROPIN.format(major=int(major))
            pg_text = postgres_core_dropin_text()
            if _read_text(_under(ex.root, pg_dest)) != pg_text:
                ex.write(pg_dest, pg_text.encode("utf-8"), int(FileMode.PUBLIC_FILE))
                changed = True
            for dest in (*(ENTERPRISE_DB_REMOTE_DROPIN.format(unit=unit) for unit in (*ENTERPRISE_DB_UNITS, *INVENTORY_DB_UNITS)),
                         DATASTORE_CHECK_REMOTE_DROPIN):
                rf = _under(ex.root, dest)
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

    for unit in (*ENTERPRISE_DB_UNITS, *INVENTORY_DB_UNITS):
        for tmpl in (ENTERPRISE_DB_DROPIN, ENTERPRISE_DB_REMOTE_DROPIN):
            f = _under(ex.root, tmpl.format(unit=unit))
            if f.exists() and not ex.dry:
                f.unlink()
                changed = True
    f = _under(ex.root, DATASTORE_CHECK_REMOTE_DROPIN)          # the mode check's network lines go with them
    if f.exists() and not ex.dry:
        f.unlink()
        changed = True
    sysd = _under(ex.root, "/etc/systemd/system")
    if sysd.is_dir() and not ex.dry:
        for pg_drop in sysd.glob("postgresql@*-spoolwarden.service.d/40-spoolwarden.conf"):
            pg_drop.unlink()
            changed = True
    return changed

