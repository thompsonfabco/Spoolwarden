"""The Hub's host names in one place: systemd units, users and groups, and the paths under /etc, /var, /run and /opt.

These are the version 1 names, the ones the installed Hub uses today, and nothing else. Part 1 of the rename to
Spoolwarden changes no host name, so every value here is the value the unit files, `install.sh` and the code already use. Code that
prints or acts on a host name takes it from here instead of writing the literal, so one later change reaches every
consumer. There is no layout switch, no second set of names and no marker file.

The unit files under install/systemd/ are not generated from this module; the tests in
server/tests/test_hostlayout.py compare each value with the file or source line it came from, so the two cannot drift.
"""
from __future__ import annotations

# ---- users and groups ----
HUB_USER = "filament-kit"                    # the Hub service's user and group (filament-kit.service, install.sh)
HUB_GROUP = "filament-kit"                   # group of the Hub's files; also owns the setup socket and run folder
WEB_USER = "filament-kit-web"                # the web unit's own user and group
STATION_USER = "filament-kit-station"        # the station's user and group
INVENTORY_USER = "spoolwarden-inventory"     # the inventory services' user and group

# ---- systemd units (file names under install/systemd/) ----
UNIT_PREFIX = "filament-kit"                     # legacy Hub unit prefix for rollback; the database check has its own name
HUB_UNIT = "filament-kit.service"                # the Hub
WEB_UNIT = "filament-kit-web.service"            # the web unit
STATION_UNIT = "filament-kit-station.service"    # the Weigh Station
STATION_PAIR_UNIT = "filament-kit-station-pair.service"      # applies a station pairing
STATION_PAIR_PATH = "filament-kit-station-pair.path"         # starts the pairing unit when the pairing file appears
STATION_STATE = "/var/lib/filament-kit-station"            # the station's own state folder (its StateDirectory)
STATION_OTA_UNIT = "filament-kit-station-ota.service"        # does the update or restart the station asked for
STATION_OTA_PATH = "filament-kit-station-ota.path"           # starts that unit when the station's request file appears
INVENTORY_UNIT = "filament-kit-inventory.service"            # the native inventory service
MOONRAKER_INVENTORY_UNIT = "filament-kit-moonraker-inventory.service"    # the inventory service fed by Moonraker
BACKUP_UNIT = "filament-kit-backup.service"      # scheduled backup
BACKUP_TIMER = "filament-kit-backup.timer"       # starts the backup unit
BUILD_UNIT = "filament-kit-build.service"        # profile build
BUILD_PATH = "filament-kit-build.path"           # starts the build unit
DB_MAINT_UNIT = "filament-kit-db-maint.service"  # Enterprise database maintenance
DB_MAINT_TIMER = "filament-kit-db-maint.timer"   # starts the maintenance unit
EGRESS_UNIT = "filament-kit-egress.service"      # Enterprise egress refresh
EGRESS_TIMER = "filament-kit-egress.timer"       # starts the egress unit
LDAP_SYNC_UNIT = "filament-kit-ldap-sync.service"    # Enterprise directory sync
LDAP_SYNC_TIMER = "filament-kit-ldap-sync.timer"     # starts the directory sync unit
LIBRARY_UNIT = "filament-kit-library.service"    # filament library update
LIBRARY_TIMER = "filament-kit-library.timer"     # starts the library unit
UPDATE_UNIT = "filament-kit-update.service"      # scheduled update
UPDATE_TIMER = "filament-kit-update.timer"       # starts the update unit
ARCHIVE_EXPIRE_UNIT = "spoolwarden-archive-expire.service"  # removes old conversion archives
ARCHIVE_EXPIRE_TIMER = "spoolwarden-archive-expire.timer"   # starts it once a day
SETUP_SOCKET_UNIT = "filament-kit-setup.socket"  # the setup helper's socket
DATASTORE_CHECK_UNIT = "spoolwarden-datastore-check.service"   # root oneshot before the writers
UNIT_START_TIMEOUT_S = 360   # wait for a unit ordered after the check: longer than the check unit's TimeoutStartSec
SETUP_TEMPLATE_UNIT = "filament-kit-setup@.service"          # the setup helper, one instance per connection
SETUP_JOB_TEMPLATE_UNIT = "filament-kit-setup-job@.service"  # a setup job, one instance per job name
UNIT_FILES = (                                   # every unit file the install ships, in install/systemd/
    HUB_UNIT, WEB_UNIT, STATION_UNIT, STATION_PAIR_UNIT, STATION_PAIR_PATH, STATION_OTA_UNIT, STATION_OTA_PATH, INVENTORY_UNIT, MOONRAKER_INVENTORY_UNIT,
    BACKUP_UNIT, BACKUP_TIMER, BUILD_UNIT, BUILD_PATH, DB_MAINT_UNIT, DB_MAINT_TIMER, EGRESS_UNIT, EGRESS_TIMER,
    LDAP_SYNC_UNIT, LDAP_SYNC_TIMER, LIBRARY_UNIT, LIBRARY_TIMER, UPDATE_UNIT, UPDATE_TIMER, SETUP_SOCKET_UNIT,
    DATASTORE_CHECK_UNIT, ARCHIVE_EXPIRE_UNIT, ARCHIVE_EXPIRE_TIMER,
    SETUP_TEMPLATE_UNIT, SETUP_JOB_TEMPLATE_UNIT,
)
OLD_SETUP_APPLY_UNIT = "filament-kit-setup-apply.service"    # a retired unit that install.sh still removes

# ---- folders ----
ETC_DIR = "/etc/filament-kit"                    # settings and the certificate (root-owned)
STATE_DIR = "/var/lib/filament-kit"              # the Hub's state
WEB_STATE_DIR = "/var/lib/filament-kit-web"      # the web unit's state
FAILED_DIR = "/var/lib/filament-kit-web/failed"  # the web unit's failed-request folder (FK_FAILED_DIR in its unit)
BACKUPS_DIR = "/var/backups/filament-kit"        # backups, root-owned
OPT_DIR = "/opt/filament-kit"                    # the installed program, releases and resources
OPT_VENV_DIR = "/opt/filament-kit/venv"          # the program's virtual environment
OPT_RELEASES_DIR = "/opt/filament-kit/releases"  # kept releases, one folder per version
OPT_RESOURCES_DIR = "/opt/filament-kit/resources"    # the unit files and other files the install keeps
STATION_ETC_DIR = "/etc/filament-kit-station"    # the station's pairing files
INVENTORY_STATE_DIR = "/var/lib/spoolwarden-inventory"   # the inventory services' state
SETUP_RUN_DIR = "/run/filament-kit-setup"        # the setup helper's run folder (socket and apply log)
SETUP_SOCKET_PATH = "/run/filament-kit-setup/setup.sock"     # the setup helper's socket
SYSTEMD_DIR = "/etc/systemd/system"              # where the units are installed

# ---- commands ----
VENV_SCRIPT = "/opt/filament-kit/venv/bin/filament-kit"      # the console script the units and the updater run
WRAPPER_PATH = "/usr/local/bin/filament-kit"     # the command on the PATH under its old name
CLI_PATH = "/usr/local/bin/spoolwarden"          # the command on the PATH
ACME_HOOK_PATH = "/usr/local/sbin/filament-kit-acme-hook"    # the certbot hook; certbot stores this path

# ---- drop-ins and files outside the product folders ----
SETUP_TMPFILES = "/etc/tmpfiles.d/filament-kit-setup.conf"   # creates the setup run folder at boot
STATION_DROPIN = "/etc/systemd/system/filament-kit-station.service.d/kit.conf"   # the station's network allow-list
HUB_EGRESS_DROPIN = "/etc/systemd/system/filament-kit.service.d/20-enterprise-egress.conf"   # Hub egress allow-list
LDAP_SYNC_EGRESS_DROPIN = "/etc/systemd/system/filament-kit-ldap-sync.service.d/20-enterprise-egress.conf"   # sync egress
UNIT_DROPIN_TEMPLATE = "/etc/systemd/system/{unit}.d/{name}"     # a drop-in of any unit, by unit and file name
HUB_OPEN_DROPIN_NAME = "15-any-address.conf"         # drop-in file name: the Hub may reach any address
KEY_DROPIN_NAME = "30-enterprise-master-key.conf"    # drop-in file name: the Enterprise master key credential
DB_DROPIN_NAME = "40-enterprise-db.conf"             # drop-in file name: the Enterprise database settings
DB_REMOTE_DROPIN_NAME = "41-enterprise-db-remote.conf"   # drop-in file name: a remote Enterprise database
UDEV_RULE = "/etc/udev/rules.d/99-zz-filament-kit-station.rules"     # lets the station user read the scale
OLD_UDEV_RULE = "/etc/udev/rules.d/99-filament-kit-station.rules"    # the earlier name of that rule
AVAHI_FILE = "/etc/avahi/services/filament-kit.service"      # the mDNS advertisement
ROUTER_CONF = "/etc/nginx/conf.d/filament-kit-router.conf"   # the Remote nginx router
NGINX_DROPIN = "/etc/systemd/system/nginx.service.d/filament-kit-pair.conf"  # checks certificate and key at nginx start
DEPLOY_HOOK_FILE = "/etc/letsencrypt/renewal-hooks/deploy/filament-kit"      # certbot deploy hook
MOONRAKER_POLICY_FILE = "/etc/filament-kit-moonraker-inventory.json"         # the Moonraker inventory legacy policy


def still_starting(units: str) -> str:
    """What to say when a wait of UNIT_START_TIMEOUT_S ran out: systemd goes on starting, nothing has failed."""
    return f"{units} is still starting. Check with: systemctl status {units}"


def setup_unit(instance: str) -> str:
    """The setup helper unit for one instance, e.g. `filament-kit-setup@rollback.service` for `rollback`."""
    return SETUP_TEMPLATE_UNIT.replace("@.", f"@{instance}.")


def setup_job_unit(job: str) -> str:
    """The setup job unit for one job name, e.g. `filament-kit-setup-job@update.service` for `update`."""
    return SETUP_JOB_TEMPLATE_UNIT.replace("@.", f"@{job}.")


def unit_dropin(unit: str, name: str) -> str:
    """The path of drop-in file `name` for `unit`, e.g. `/etc/systemd/system/filament-kit.service.d/<name>`."""
    return UNIT_DROPIN_TEMPLATE.format(unit=unit, name=name)
