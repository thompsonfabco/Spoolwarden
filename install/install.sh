#!/usr/bin/env bash
# Spoolwarden installer for Ubuntu 24.04 or newer.
# Run as root: sudo ./install.sh [--mode MODE | --modules a,b,c [--set KEY=VALUE]...] [--server NAME-OR-IP]
#                                [--restore BACKUP.zip|.enc] [--password-file FILE] [--key-file FILE] [--with-host-files]
# MODE: server (default), station, all-in-one. A first install at a terminal asks first whether to finish in the
# browser (Guided Setup: the usual choices, no other question), else for the mode (and offers custom). A first install
# of the Hub takes port 443 when it is free; when it is not (or Remote access, which uses 443, is chosen) the terminal
# is asked, and without one the Hub takes 8710 (or the next free port). --server gives a station the kit server's address without a terminal;
# station mode needs it (or a terminal to ask at). Safe to run again: an existing install is upgraded and keeps its data,
# settings, modules, key and certificate; without --mode an upgrade asks nothing and changes no module.
# This script installs the program; `spoolwarden modules apply` (run at the end) sets up the
# modules that are on, the same code path `sudo spoolwarden config` uses later.
set -euo pipefail


# ---- Configuration ----
ETC=/etc/filament-kit
STATE=/var/lib/filament-kit
OPT=/opt/filament-kit
VENV="$OPT/venv"
SYSTEMD_DIR="${SPOOLWARDEN_SYSTEMD_DIR:-${FK_SYSTEMD_DIR:-/etc/systemd/system}}"
SERVICE_USER=filament-kit
DEFAULT_HUB_PORT=443
LOCAL_STATION_URL="http://127.0.0.1:5003"
MIN_UBUNTU_MAJOR=24
DPKG_LOCK_TIMEOUT=300
ENTERPRISE_MIN_MEM_KB=1800000
ENTERPRISE_MIN_DISK_KB=2097152
OLD_BACKUP_KEY_DROPIN="$SYSTEMD_DIR/filament-kit-backup.service.d/30-enterprise-master-key.conf"

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
# get.sh deletes its unpacked folder, so telling people to rerun this script would point at nothing
AGAIN='curl -fsSLO https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh'
usage() { echo "usage: sudo ./install.sh [--mode server|station|all-in-one | --modules a,b,c [--set KEY=VALUE]...] [--server NAME-OR-IP] [--restore BACKUP.zip|.enc [--password-file FILE] [--key-file FILE] [--with-host-files]]" >&2; echo "       sudo ./install.sh --migrate [--import-anyway] [--trust-cert SHA256] [--repoint-printers]" >&2; exit 2; }
# one host name or address: station.allow never takes a range
bad_addr() { case "$1" in "" | */* | *"*"* | *" "*) return 0 ;; esac; return 1; }
# The once-only line: printed at the end of an install that replaces a release still called
# filament-kit. 0.6.1 was the first one called Spoolwarden and the first with the `spoolwarden` command, so a host that has
# the old command and not the new one is such a host. Only text: the old command and every unit, path and key stay.
from_old_name() { [ -e "$1/filament-kit" ] && [ ! -e "$1/spoolwarden" ]; }
renamed_note() { printf '\nfilament-kit is now called Spoolwarden. The command is spoolwarden; filament-kit still works for now.\n'; }

# The program's pip steps (the venv exists; WHEEL and STUB_WHEEL are set). A two-wheel release (STUB_WHEEL set) installs
# both wheels with ONE pip command: pip resolves and downloads everything before it removes anything, upgrades the
# old `filament-kit` dist in place, and puts a requirement's old files back if that requirement fails to install, so a
# pip or network failure leaves the old program. No separate `pip uninstall`. The stub dist owns BOTH console
# scripts: the old dist's RECORD lists their paths and pip deletes them when it replaces that dist, and the
# replacing dist (the stub) writes them in the same step. Last, both scripts must exist: a missing one fails the
# install loudly (the updater runs `filament-kit` after every install).
#
# The base install is held (-c) to the versions the Enterprise lock pins: the lock is hashed and exact, and `modules
# apply` refuses to downgrade a package the base install already has, so a base install that took the newest
# cryptography, cffi or certifi would make every later Enterprise install fail. A wheel without the lock adds no pins.
# The Enterprise lock's pins in the program wheel, one requirement per line, written to file $2 by python $1 (the pins
# the base install is held to; `install_program` and the migration's download probe both read them here).
program_pins() {
    "$1" - "$WHEEL" "$2" <<'PY'
import re, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as z:
    name = next((n for n in z.namelist() if n.endswith("/enterprise-requirements.txt")), None)
    text = z.read(name).decode("utf-8") if name else ""
pins = re.findall(r"^([A-Za-z0-9][A-Za-z0-9._-]*==[^\s;\\]+(?:\s*;[^\\\n]*)?)", text, re.M)
open(sys.argv[2], "w", encoding="utf-8").write("\n".join(pins) + "\n")
PY
}

install_program() {
    local py="$VENV/bin/python" script cons
    cons=$(mktemp)
    if ! program_pins "$py" "$cons"
    then
        # No pins: the base install would take the newest shared packages, and the Enterprise install would refuse them.
        rm -f "$cons"
        case ",${CUSTOM:-}," in
            *,enterprise,*) die "could not read the Enterprise dependency pins from $WHEEL, and the Enterprise module needs the base install held to them; run the install command again: $AGAIN" ;;
        esac
        echo "warning: could not read the Enterprise dependency pins from $WHEEL; the base install takes the newest versions, and switching the Enterprise module on later may need a reinstall" >&2
        cons=$(mktemp)
    fi
    if [ -n "$STUB_WHEEL" ]; then
        # [station,web]: any module can be switched on later without the tarball
        "$py" -m pip install -q --upgrade -c "$cons" "${WHEEL}[station,web]" "$STUB_WHEEL" || { rm -f "$cons"; return 1; }
        # Same version number on a rebuild: make sure the new code is in place.
        "$py" -m pip install -q --force-reinstall --no-deps "$WHEEL" "$STUB_WHEEL" || { rm -f "$cons"; return 1; }
    else
        "$py" -m pip install -q --upgrade -c "$cons" "${WHEEL}[station,web]" || { rm -f "$cons"; return 1; }
        "$py" -m pip install -q --force-reinstall --no-deps "$WHEEL" || { rm -f "$cons"; return 1; }
    fi
    rm -f "$cons"
    for script in filament-kit spoolwarden; do
        [ -x "$VENV/bin/$script" ] || die "the install finished without $VENV/bin/$script; run the install command again: $AGAIN"
    done
}

# --set KEY=VALUE: a setting a chosen module needs, the ones the module menu asks for (repeatable)
add_set() {
    case "$1" in
        web.public_url=* | orders.file=* | station.allow=*) ;;
        *) die "--set takes web.public_url=URL, orders.file=PATH or station.allow=ADDRESS (got '$1')" ;;
    esac
    SETS="$SETS${SETS:+
}set $1"
}

AUTHORITY_DIR=/etc/spoolwarden-authority
pf_check() {               # the preflight of plan 2.7 step 1 (after the program install: without the version check)
    python3 -I "$MIGRATE_PREFLIGHT" check --etc "$SAVED_ETC" --state "$STATE_DIR" --opt "$OPT_DIR" --lib "$LIB_DIR" "$@" ${MIGRATE_FLAGS[@]+"${MIGRATE_FLAGS[@]}"}
}
migrate_phase() { printf '%s\n' "$1" > "$SELF_DIR/.phase"; }   # the last step the run started; read by the failure rule
# `--migrate-steps` after the program install (steps 5 to 7): checks again, capture, stage, cutover, apply, report.
migrate_finish() {
    migrate_phase 5
    say "Checking again before the switch"
    pf_check --after-install || die "the update was refused after the program install"
    say "Reading the inventory and switching to the built-in one"
    request_phase switch "${MIGRATE_FLAGS[@]}"
    migrate_phase 6
    say "Finishing the switch"
    request_phase apply
    "$HUB_CLI" update-migrate finish || echo "note: the updater's rollback state could not be cleared"
    request_phase finished
    exit 0
}
# Service accounts need to traverse the program and read its modules even when
# root starts the installer with 0077. Read the mask without forking a shell
# holding the transition lock. Keep the caller's mask for all other work.
begin_program_files() {
    local key value
    while read -r key value; do
        if [[ $key == Umask: && $value == 0[0-7][0-7][0-7] ]]; then
            PROGRAM_UMASK=$value
            trap 'umask "$PROGRAM_UMASK"' EXIT
            umask 0022
            return
        fi
    done < /proc/self/status
    die "could not read the installer's file creation mask"
}
end_program_files() {
    umask "$PROGRAM_UMASK"
    trap - EXIT
    # timers this run stopped are still its to start, however it ends
    [ -z "${HELD_TIMERS[0]:-}${PROGRAM_KEPT:-}" ] || trap timers_on_the_way_out EXIT
}

# Only the clean side makes requests. The two pipes are opened by one builtin
# at a time. No ordinary executable inherits a standing coordination endpoint.
request_phase() {
    local ack
    printf '%s\0' "$@" '' > "$REQUEST_PIPE" || die "installer owner unavailable"
    IFS= read -r -N 1 ack < "$REPLY_PIPE" || die "installer owner unavailable"
    case $ack in
        +) return 0 ;;
        -) exit 1 ;;  # The named command has already reported its failure.
        *) die "installer phase refused" ;;
    esac
}

preparation_done() {
    if [[ $INSTALL_ROLE == early ]]; then request_phase complete; fi
}

# Only these parsed values cross the late standalone handoff, as separate
# arguments. The phase protocol never accepts a command or a shell expression.
INSTALL_FIELDS=(SELF_DIR MIGRATE_PREFLIGHT SAVED_ETC STATE_DIR OPT_DIR LIB_DIR HUB_CLI MIGRATE
                MODE CUSTOM SERVER_ADDR SETS RESTORE PASSWORD_FILE KEY_FILE WITH_HOST_FILES GUIDED GUIDED_DEFAULT ASKED
                HUB_PORT STATION_PORT SAVED_DIR HERE RES WHEEL STUB_WHEEL FIRST_INSTALL
                PYVER FK_MARKER MARKER OLD_NAME)

# The one refusal gone past (D936): an earlier build held a Hub with Enterprise off because its database, which is off,
# was not asked. Only this release's program ends that hold, so it has to get in. Its own rules say which hold that is,
# and that it can be ended: the databases are asked now, while the installed venv still has the driver.
held_for_an_unasked_database() {
    [ ! -e "$AUTHORITY_DIR/restore-journal.xml" ] && [ ! -e "$AUTHORITY_DIR/restore-files" ] || return 1
    # D1106: with Enterprise on and no driver nothing can be asked and nothing is ended. The hold of a first start, or no
    # record, lets this release in: it installs the driver, and its boot check then asks the database.
    "$VENV/bin/python" -I -c 'import sys, tempfile, zipfile
from pathlib import Path
with tempfile.TemporaryDirectory() as new:    # this release, not yet installed; parts of it read files beside them
    zipfile.ZipFile(sys.argv[1]).extractall(new)
    sys.path.insert(0, new)
    from spoolwarden import config, datastore_mode as dm
    try:
        import psycopg
    except ImportError:
        psycopg = None
    dm.AUTHORITY_DIR = Path(sys.argv[2])
    record = dm.read_mode().record
    if psycopg is None and not config.files_say_enterprise_off():
        goes = dm._enterprise_installed() and (dm.unasked_hold(record) or dm.read_mode().reason == "record_missing")
    else:    # without the driver a database reads as not asked, which would end a hold over a mark; but a cut run that
        goes = ((psycopg is not None or Path(sys.argv[3]).is_file()) and config.files_say_enterprise_off()    # got
                and dm._unasked_end(dm.record_path(), record, None, None) is not None)    # past here asks again
sys.exit(not goes)' "$WHEEL" "$AUTHORITY_DIR" "$OPT/installing-release" 2>/dev/null
}

# The installed program's Python is gone or changed (a newer Ubuntu), so it cannot start: this release is set up in a folder of its
# own, with the database driver, to be asked instead. Nothing of the installed program or the Hub is touched.
ask_with_this_release() {
    (    # $1: the empty folder to set it up in; a subshell, so that `set -e` holds inside it
        set -e
        VENV="$1/venv"
        python3 -m venv "$VENV"
        install_program || exit 1
        "$VENV/bin/python" -I -c 'import subprocess, sys
from spoolwarden.apply import egress
sys.exit(subprocess.run(egress.enterprise_pip_command()).returncode)'
    ) >&2
}

# An unfinished database restore holds the Hub: nothing is installed over it (the words of datastore_mode).
refuse_held_restore() {
    local traces="" words="" record="$AUTHORITY_DIR/datastore-mode.xml"
    local unsure='It cannot be told whether a database restore is unfinished, so nothing is installed: run `sudo spoolwarden datastore verify`'
    [ -z "${OPT:-}" ] || rm -rf "$OPT"/.asking.*    # left by a run that was killed while it asked (up to 100 MB)
    [ ! -e "$AUTHORITY_DIR/restore-journal.xml" ] && [ ! -d "$AUTHORITY_DIR/restore-files" ] || traces=1
    grep -qs '<reason>restore_interrupted</reason>' "$record" && traces=1
    # the installed program knows which word goes on, and asks the databases
    if [ -x "$VENV/bin/python" ] || compgen -G "$VENV/lib/python*/site-packages/spoolwarden/datastore_mode.py" >/dev/null; then
        local asks="$VENV/bin/python" made="" python_now="" answered=1 past=1
        local folder="${asks%/bin/python}"
        # its Python now, "gone" when none is left; the program lies under the number it was installed with
        if compgen -G "$folder/lib/python*/site-packages/spoolwarden/datastore_mode.py" >/dev/null; then
            if [ ! -x "$asks" ]; then
                python_now=gone
            else
                python_now=$("$asks" -I -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null) || python_now=""
            fi
        fi
        if [ -n "$python_now" ] && [ ! -f "$folder/lib/python$python_now/site-packages/spoolwarden/datastore_mode.py" ]; then
            # Set up only where an unfinished restore could be: a trace of one, or a record that is of a database Hub or
            # cannot be read. Any other Hub needs no network and no packages here.
            [ -n "$traces" ] || { [ -e "$record" ] && ! grep -qsE '<mode>(HOME|LEGACY_SPLIT|MIGRATING)</mode>' "$record"; } \
                || return 0
            made=$(mktemp -d "$OPT/.asking.XXXXXX") || die "no scratch folder could be made; nothing was changed"
            set +e
            ask_with_this_release "$made"
            answered=$?
            set -e
            if [ "$answered" -ne 0 ]; then
                rm -rf "$made"
                die "Ubuntu's Python changed, so the installed program no longer starts, and the program that asks about an unfinished restore could not be set up (the reason is above); nothing was changed. It needs a network and the package python3-venv. Then run the install command again: $AGAIN"
            fi
            asks="$made/venv/bin/python"
        fi
        answered=1
        words=$("$asks" -I -c 'from spoolwarden import datastore_mode as d; print(getattr(d, "restore_held_text", str)())' 2>/dev/null) && answered=0
        [ "$answered" -ne 0 ] || [ -z "$words" ] || { VENV="${asks%/bin/python}" held_for_an_unasked_database && past=0; }
        [ -z "$made" ] || rm -rf "$made"
        if [ "$answered" -eq 0 ]; then
            # where the installed program cannot start, the words name none of its commands: only the first sentence stays
            [ -z "$words" ] || [ "$past" -eq 0 ] || [ -z "$made" ] || words="${words%%.*}. The installed program no longer starts with this Python, so no spoolwarden command runs here. Put this computer back as it was before Ubuntu was upgraded (its snapshot or full backup), finish the restore there, then upgrade again. Nothing was installed or changed."
            [ -z "$words" ] || [ "$past" -eq 0 ] || die "$words"
            return 0
        fi
        [ -z "$made" ] || die "It cannot be told whether a database restore is unfinished, so nothing is installed or changed: the program of this release could not answer. Put right what stops it (df -h, journalctl -p err), then run the install command again: $AGAIN"
        ! grep -qsE 'ENTERPRISE_PG|RECOVERY_REQUIRED' "$record" || traces=1
    fi
    # A release from before the database (no datastore_mode) put over such a Hub, as its get.sh does without refusing.
    if [ ! -e "$AUTHORITY_DIR/restore-journal.xml" ] && [ ! -d "$AUTHORITY_DIR/restore-files" ] && [ ! -f "$OPT/installing-release" ] \
            && grep -qs '<mode>ENTERPRISE_PG</mode>' "$record" \
            && compgen -G "$VENV/lib/python*/site-packages/spoolwarden-*.dist-info" >/dev/null \
            && ! compgen -G "$VENV/lib/python*/site-packages/spoolwarden/datastore_mode.py" >/dev/null; then
        die "an older Spoolwarden, which does not know this Hub's database, was installed over it, so nothing is installed. To go back, run \`sudo spoolwarden uninstall\` (without --purge), then \`sudo ./install.sh\` in the folder this build was unpacked in. The database is kept; what was entered under the older release is not in it"
    fi
    # A cut install: the program cannot answer, and $OPT/installing-release is written only by a run that got past here.
    if [ ! -e "$AUTHORITY_DIR/restore-journal.xml" ] && [ ! -d "$AUTHORITY_DIR/restore-files" ] && [ -f "$OPT/installing-release" ]; then
        return 0
    fi
    [ -z "$traces" ] || die "$unsure"
}

# A Hub whose data is in its database refuses a release older than the oldest that database allows, when this
# script is run directly (the updater checks before it hands over). The same check is in get.sh.
refuse_older_release() {
    [[ ${INSTALL_ROLE:-} != early ]] || return 0      # the updater holds the lock and has checked
    local record="$AUTHORITY_DIR/datastore-mode.xml" version="${WHEEL##*/}"
    [ -e "$record" ] || [ -L "$record" ] || return 0
    command -v python3 >/dev/null 2>&1 || die "python3 is missing, so the database mode cannot be checked; nothing was changed"
    version=${version#*-}
    local VENV="$VENV" unknown=unknown-goes-on    # the folder to ask; only this function's
    # After `uninstall` there is no program to ask: the removal script kept what the database answered, beside the record.
    if [ ! -e "$VENV/bin/python" ] && [ ! -e "${VENV%/*}/oldest-release" ] && [ -f "$AUTHORITY_DIR/oldest-release" ]; then
        VENV="$AUTHORITY_DIR/venv" unknown=""    # holds no program, so the check reads the answer kept in this folder
    fi
    python3 -I - "$record" "$VENV" "${version%%-*}" "$unknown" <<'SW_MINIMUM_PY'
import glob
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

record, venv, target = sys.argv[1:4]
unknown_goes_on = sys.argv[4:] == ["unknown-goes-on"]


def refuse(why):
    sys.exit(f"error: {why}; nothing was changed")


def number(text):
    found = re.match(r"(\d+)\.(\d+)\.(\d+)", text)
    return tuple(map(int, found.groups())) if found else None


wanted = number(target)
if wanted is None:
    sys.exit(0)  # the release lookup reports a malformed version itself
try:
    with open(record, "rb") as handle:
        data = handle.read(65537)
except FileNotFoundError:
    sys.exit(0)
except OSError as exc:
    refuse(f"the database mode record cannot be read ({exc})")
try:
    if len(data) > 65536 or b"<!DOCTYPE" in data:
        raise ValueError("not a mode record")
    root = ET.fromstring(data)
    modes = root.findall("mode")
    if root.tag != "datastore-mode" or len(modes) != 1:
        raise ValueError("not a mode record")
    mode = (modes[0].text or "").strip()
    if mode not in ("HOME", "LEGACY_SPLIT", "MIGRATING", "ENTERPRISE_PG", "RECOVERY_REQUIRED"):
        raise ValueError(f"unknown mode {mode!r}")
except (ET.ParseError, ValueError, LookupError) as exc:
    refuse(f"the database mode record cannot be read ({exc})")
if mode in ("HOME", "LEGACY_SPLIT"):
    sys.exit(0)
found = glob.glob(venv + "/lib/python*/site-packages/spoolwarden-*.dist-info")
installed = [number(os.path.basename(path)[len("spoolwarden-"):]) for path in found]
if not installed:  # a half-finished install: install.sh writes the release down before it touches the venv
    try:
        with open(os.path.join(os.path.dirname(venv), "installed-release"), encoding="ascii") as handle:
            installed = [number(handle.read(64).strip())]
    except (OSError, ValueError):
        pass
newest = max(filter(None, installed), default=None)
if newest and newest[2] >= 90 and wanted[2] < 90 and wanted < newest:  # a build from unstable keeps an older minimum
    refuse(f"Spoolwarden {target} is older than {'.'.join(map(str, newest))}, the installed build from unstable")
if unknown_goes_on and not any(installed):
    sys.exit(0)  # nothing to compare with: the repair of a half-finished install must not be stopped
if installed and all(installed) and wanted >= max(installed):
    sys.exit(0)  # the installed release runs on this database, so the oldest it allows is not above it
query = "from spoolwarden.enterprise.store import migrate\nprint(migrate.read_minimum_release() or '')\n"
minimum = ""
if not os.path.exists(os.path.join(os.path.dirname(venv), ".fk-installed")):
    try:  # a half-written program is not run: install.sh kept what it answered while it was whole
        with open(os.path.join(os.path.dirname(venv), "oldest-release"), encoding="ascii") as handle:
            minimum = handle.read(64).strip()
    except (OSError, ValueError):
        pass
if number(minimum) is None:
    try:
        done = subprocess.run([venv + "/bin/python", "-I", "-c", query], capture_output=True, text=True, timeout=60,
                              check=False)
        problem = "" if done.returncode == 0 else (done.stderr.strip().splitlines() or ["no reason given"])[-1]
    except (OSError, subprocess.SubprocessError) as exc:
        problem = str(exc)
    if problem:
        refuse(f"cannot read the oldest release this Hub's database allows ({problem}), "
               f"so Spoolwarden {target} cannot be checked")
    minimum = done.stdout.strip()
if number(minimum) is None:
    refuse(f"this Hub's database names no oldest release it allows, so Spoolwarden {target}, which is not "
           "newer than the installed one, is not installed")
if wanted < number(minimum):
    refuse(f"Spoolwarden {target} is older than {minimum}, the oldest release this Hub's database allows")
SW_MINIMUM_PY
}

# A Hub on its owner's database server, newer than the pg_dump here: the backup before the migration would fail with the
# program already replaced, so it is refused now (D1117). This release's program asks, over the installed venv's driver.
refuse_old_dump_client() {
    local why=""
    [ -x "$VENV/bin/python" ] && [ -f "$WHEEL" ] || return 0
    why=$("$VENV/bin/python" -I -c 'import sys, tempfile, zipfile
with tempfile.TemporaryDirectory() as new:    # this release, not yet installed
    zipfile.ZipFile(sys.argv[1]).extractall(new)
    sys.path.insert(0, new)
    from spoolwarden.enterprise.store.restore import models
    print(models.newer_server_refusal())' "$WHEEL" 2>/dev/null) || {
        why=""
        echo "note: whether the database server is newer than this computer's pg_dump could not be checked; going on" >&2
    }
    [ -z "$why" ] || die "$why. Nothing was changed"
}

# Out here, not in prepare_install: the worker calls it too, and a late worker never runs that function (D1106).
# The installed marker names this system Python: the venv is kept, not made again.
venv_stays() {
    [ -f "$FK_MARKER" ] && grep -qxF "$PYVER" "$FK_MARKER"
}

prepare_install() {
# ---- the update-time migration (plan 2.7): the refusal comes first, then the pieces of `--migrate` ----
SELF_DIR=$(cd "$(dirname "$0")" && pwd)
if [ -f "$SELF_DIR/install/migrate_preflight.py" ]; then MIGRATE_PREFLIGHT="$SELF_DIR/install/migrate_preflight.py"; else MIGRATE_PREFLIGHT="$SELF_DIR/migrate_preflight.py"; fi
SAVED_ETC="${SPOOLWARDEN_ETC:-$ETC}"                        # the settings folder the migration reads
STATE_DIR="${SPOOLWARDEN_STATE:-$STATE}"                    # the Hub's data folder
OPT_DIR="${SPOOLWARDEN_OPT:-$OPT}"                          # the program folder (releases/ holds the kept tarball)
LIB_DIR="${SPOOLWARDEN_LIB:-/var/lib}"                      # the folder whose free space the preflight checks
MIGRATE_ROOT="${SPOOLWARDEN_MIGRATE_ROOT:-/var/lib/spoolwarden-migrate}"   # where the run unpacks its own copy
MIGRATE_UNIT=spoolwarden-migrate                            # the transient unit that does the work
MIGRATE_POLL="${SPOOLWARDEN_MIGRATE_POLL:-2}"                # seconds between looks at the unit while following it
MIGRATE_LOG="${SPOOLWARDEN_MIGRATE_LOG:-/var/log/spoolwarden-migrate.log}" # its last line is the outcome and the next command
HUB_CLI="${SPOOLWARDEN_CLI:-/usr/local/bin/spoolwarden}"      # the command the migration steps run (the installed program)
MIGRATE_OK="Migration finished"                             # the log's last line starts with this when the run worked
MIGRATE=0                  # 1: --migrate (start it), 2: --migrate-run (the unit), 3: --migrate-steps (the work)
MIGRATE_FLAGS=()           # the owner's answers, passed on to every stage
# The shell check below is the fallback when the preflight cannot answer (not shipped, no python3, or it crashed): the
# refusal fails closed, so the 0.7.x timer never installs 0.8.0 on a Hub that has not moved. Returns 0 (and prints the line) to refuse.
shell_refuses() {
    local f="" backend
    [ -f "$SAVED_ETC/config.xml" ] && f="$SAVED_ETC/config.xml"
    if [ -f "$SAVED_ETC/config.json" ] && { [ -z "$f" ] || [ "$SAVED_ETC/config.json" -nt "$f" ]; }; then f="$SAVED_ETC/config.json"; fi
    [ -n "$f" ] || return 1                                 # no settings yet: a first install
    # the value of inventory_backend (config.json) or inventory-backend (config.xml), whichever form the file has
    backend=$(tr '\n' ' ' < "$f" 2>/dev/null | grep -Eo 'inventory[-_]backend"?[[:space:]]*[=:][[:space:]]*"[^"]*"' | head -n 1 | sed 's/.*"\([^"]*\)"$/\1/') || backend=""
    [ -r "$f" ] || backend=""                               # cannot be read: refuse
    [ -s "$f" ] || return 1                                 # an empty file: a first install
    case "$backend" in "" | spoolman) ;; *) return 1 ;; esac    # no key: the old default
    printf '%s\n' "This update moves the Hub from Spoolman to the built-in inventory. Run it yourself: curl -fsSL https://github.com/thompsonfabco/Spoolwarden/releases/download/v0.8.0/get.sh | sudo bash -s -- --version 0.8.0 --migrate" >&2
    return 0
}
# This update moves a Hub off Spoolman and cannot run unattended: on such a Hub, with or without arguments (the 0.7.x
# updater passes none; --mode and --modules would otherwise switch the settings to an empty inventory), it refuses before
# anything else happens and prints the line to run by hand. Only --migrate and its two inner steps go on; a host with no
# saved settings is a first install and is never refused.
migrating=0
for a in "$@"; do case "$a" in --migrate | --migrate-run | --migrate-steps) migrating=1 ;; esac; done
if [ "$migrating" -eq 0 ]; then
    refused=-1                                              # -1: the preflight did not run
    if [ -f "$MIGRATE_PREFLIGHT" ] && command -v python3 >/dev/null 2>&1; then
        refused=0
        python3 -I "$MIGRATE_PREFLIGHT" refuse --etc "$SAVED_ETC" || refused=$?
    fi
    case "$refused" in
        0) ;;
        10) exit 1 ;;
        *) ! shell_refuses || exit 1 ;;
    esac
fi
# output on a terminal that may have hung up must never end the script (set -e would make a failed echo fatal)
tell() { printf '%s\n' "$*" 2>/dev/null || true; }
add_trust() {
    local v="${1//:/}"
    v=$(printf '%s' "$v" | tr 'A-F' 'a-f')
    case "$v" in *[!0-9a-f]* | "") die "--trust-cert takes the 64 hex digits of the certificate's SHA-256 fingerprint" ;; esac
    [ "${#v}" -eq 64 ] || die "--trust-cert takes the 64 hex digits of the certificate's SHA-256 fingerprint"
    MIGRATE_FLAGS+=(--trust-cert "$v")
}
# Room for the new program, asked before the download: the disk of the installed one must hold one more copy of it and
# the updater's 64 MB reserve (pip keeps old and new files side by side).
program_space_check() {
    local used free need
    [ -d "$VENV" ] || return 0
    used=$(du -sk "$VENV" 2>/dev/null | cut -f1) || used=""
    free=$(df -Pk "$VENV" 2>/dev/null | awk 'NR == 2 { print $4 }') || free=""
    case "$used:$free" in
        *[!0-9:]* | :* | *:) echo "the free space for the new program in $VENV could not be read; not checked"; return 0 ;;
    esac
    need=$((used + 65536))
    [ ! -f "${MARKER:-}" ] || need=$((need + used))    # a whole program is kept beside the new one until the end
    [ "$free" -ge "$need" ] || die "not enough free space for the new program on the disk of $VENV: $((free / 1024)) MB free, $(((need + 1023) / 1024)) MB needed; nothing was changed"
}

# With `--migrate`, and over a whole program unless the updater asked already, before anything of it is touched: download the program wheel and
# everything `install_program` installs with it (the same extras, the same Enterprise-lock pins, the second wheel of a
# two-wheel release) into a scratch folder, with a pip of a scratch venv. With the package index out of reach pip fails
# here and the run ends as "nothing was changed" (the units it stopped are started again) instead of after the program
# was replaced. Without `--migrate` a failed download is passed when the venv stays (same system Python) and a dry run
# without the index finds every package in it. The folder is removed on a pass, a failure and a kill.
migrate_pip_probe() {
    local probe py
    probe=$(mkdir -p "$OPT_DIR" && mktemp -d "$OPT_DIR/.probe.XXXXXX") || die "no scratch folder could be made; nothing was changed"
    trap 'rm -rf "$probe"' EXIT
    trap 'exit 143' TERM HUP INT
    program_pins python3 "$probe/pins" || : > "$probe/pins"         # no pins: install_program says so and goes on
    py="$probe/venv/bin/python"
    python3 -m venv "$probe/venv" || die "no scratch venv could be made; nothing was changed"
    "$py" -m pip download -q -d "$probe/files" -c "$probe/pins" "${WHEEL}[station,web]" ${STUB_WHEEL:+"$STUB_WHEEL"} || {
        { [ "${MIGRATE:-0}" -ne 3 ] && venv_stays 2>/dev/null &&
            "$VENV/bin/python" -m pip install --dry-run --no-index --upgrade -q --disable-pip-version-check \
                -c "$probe/pins" "${WHEEL}[station,web]" ${STUB_WHEEL:+"$STUB_WHEEL"} >/dev/null 2>&1; } ||
            die "pip could not download the program and its packages from the package index (is the network up?); nothing was changed"
        echo "the packages could not be downloaded, and every one of them is already installed; going on"
    }
    trap - EXIT TERM HUP INT
    rm -rf "$probe"
}

# `--migrate`, the terminal side: unpack the kept tarball into a folder of its own (get.sh deletes its own when the
# terminal hangs up), start the unit without --pipe or --wait, and only follow its journal.
migrate_start() {
    local bn ver kept want have dest before start state last jpid
    bn=${WHEEL##*/}; ver=${bn#spoolwarden-}; ver=${ver%%-*}
    kept="$OPT_DIR/releases/$ver"
    [ -f "$kept/spoolwarden-$ver.tar.gz" ] || die "the kept copy of this release is missing ($kept); run the update line again"
    # get.sh verified the signature and the hash a moment ago; the hash is checked again on the copy that is unpacked
    want=$(awk -v n="spoolwarden-$ver.tar.gz" '$2 == n || $2 == "*" n {print $1; exit}' "$kept/SHA256SUMS" 2>/dev/null || true)
    have=$(sha256sum "$kept/spoolwarden-$ver.tar.gz" | awk '{print $1}')
    [ -n "$want" ] && [ "$want" = "$have" ] || die "the kept copy of this release does not match its signed hash; run the update line again"
    python3 -I "$MIGRATE_PREFLIGHT" version --etc "$SAVED_ETC" --opt "$OPT_DIR" || exit 1
    if systemctl is-active --quiet "$MIGRATE_UNIT" 2>/dev/null; then
        die "an update is already running in the background; follow it with: journalctl -fu $MIGRATE_UNIT"
    fi
    rm -rf "$MIGRATE_ROOT"                                  # left by a run that was cut off
    python3 -I "$MIGRATE_PREFLIGHT" unpack --tarball "$kept/spoolwarden-$ver.tar.gz" --lib "$LIB_DIR" || exit 1   # F-06b-4: space for the copy
    dest="$MIGRATE_ROOT/$ver"
    # a failed unpack leaves nothing behind: the folder is removed (F-06b-4)
    if ! { install -d -m 700 -o root -g root "$dest" && tar -xzf "$kept/spoolwarden-$ver.tar.gz" -C "$dest" --strip-components=1 --no-same-owner; }; then
        rm -rf "$MIGRATE_ROOT"
        die "the kept copy of this release could not be unpacked (is the disk full?); nothing was changed"
    fi
    [ -f "$dest/install.sh" ] || { rm -rf "$MIGRATE_ROOT"; die "the kept copy of this release has no install.sh"; }
    before=$({ wc -l < "$MIGRATE_LOG"; } 2>/dev/null || echo 0)
    start=$(date '+%Y-%m-%d %H:%M:%S')
    systemd-run --unit="$MIGRATE_UNIT" --collect --quiet -p KillMode=mixed /bin/bash "$dest/install.sh" --migrate-run ${MIGRATE_FLAGS[@]+"${MIGRATE_FLAGS[@]}"} \
        || die "could not start the update in the background"
    tell "The update runs in the background (unit $MIGRATE_UNIT) and goes on if this terminal is lost; follow it with: journalctl -fu $MIGRATE_UNIT"
    journalctl -fu "$MIGRATE_UNIT" --no-pager -o cat --since "$start" 2>/dev/null &
    jpid=$!
    while :; do
        state=$(systemctl is-active "$MIGRATE_UNIT" 2>/dev/null || true)
        case "$state" in active | activating | deactivating | reloading) sleep "$MIGRATE_POLL" ;; *) break ;; esac
    done
    sleep 1
    kill "$jpid" 2>/dev/null || true
    wait "$jpid" 2>/dev/null || true
    last=""
    if [ -f "$MIGRATE_LOG" ] && [ "$(wc -l < "$MIGRATE_LOG")" -gt "$before" ]; then last=$(tail -n 1 "$MIGRATE_LOG"); fi
    if [ -z "$last" ]; then
        tell "The update ended without writing an outcome. See: journalctl -u $MIGRATE_UNIT"
        exit 1
    fi
    tell "$last"
    case "$last" in "$MIGRATE_OK"*) preparation_done; exit 0 ;; esac
    exit 1
}

# ends a process and everything it started (the steps run `systemctl`, the backup and the importers as children)
migrate_kill_tree() {
    local c
    for c in $(pgrep -P "$1" 2>/dev/null || true); do migrate_kill_tree "$c"; done
    kill -TERM "$1" 2>/dev/null || true
}

# `--migrate-run`, the unit: the work (`--migrate-steps`) runs as a child of this one, its output goes to the journal and
# to the log; the end result is read from the settings on disk, never from the step reached (plan 2.7, failure rule).
# The unit is started with KillMode=mixed, so a stop, a shutdown or a hang-up sends SIGTERM to this script alone: the trap
# ends the steps, and the failure rule below then restarts the units or runs `recover`, and writes the outcome line.
migrate_run() {
    local rc phase final finished u child="" teepid fifo failing
    case "$SELF_DIR/" in "$MIGRATE_ROOT"/*) ;; *) die "this is started by: install.sh --migrate" ;; esac
    install -d -m 755 "$(dirname "$MIGRATE_LOG")" 2>/dev/null || true
    fifo="$SELF_DIR/.output"
    mkfifo "$fifo"
    set +e
    trap '[ -z "$child" ] || migrate_kill_tree "$child"' TERM HUP INT
    tee -a "$MIGRATE_LOG" < "$fifo" &
    teepid=$!
    bash "$0" --migrate-steps ${MIGRATE_FLAGS[@]+"${MIGRATE_FLAGS[@]}"} > "$fifo" 2>&1 &
    child=$!
    while :; do                                             # `wait` returns early when a trapped signal arrives
        wait "$child"
        rc=$?
        kill -0 "$child" 2>/dev/null || break
    done
    trap '' TERM HUP INT                                    # the restart below is not interrupted
    wait "$teepid" 2>/dev/null
    rm -f "$fifo"
    set -e
    phase=$(cat "$SELF_DIR/.phase" 2>/dev/null || echo 0)
    if [ "$rc" -ne 0 ] && [ "$phase" -lt 4 ]; then
        # the program install had not begun: the services this run stopped are started again (services first, then timers)
        for u in $(cat "$SELF_DIR/.stopped-services" "$SELF_DIR/.stopped-timers" 2>/dev/null); do systemctl start "$u" || true; done
    elif [ "$rc" -ne 0 ]; then
        # the new program is in: a store renamed in before the commit is set aside so the retry is accepted
        "$HUB_CLI" update-migrate recover 2>&1 | tee -a "$MIGRATE_LOG" || true
    fi
    set +e
    failing=""
    [ "$rc" -eq 0 ] || [ "$phase" -lt 4 ] || failing=$("$HUB_CLI" update-migrate failing 2>/dev/null) || failing=""   # the units that did not start
    final=$(python3 -I "$MIGRATE_PREFLIGHT" outcome --etc "$SAVED_ETC" --phase "$phase" --rc "$rc" --failing "$failing")
    finished=$?
    set -e
    printf '%s\n' "$final" | tee -a "$MIGRATE_LOG"    # the log's last line: the outcome and the next command, if any
    rm -rf "$SELF_DIR"
    rmdir "$MIGRATE_ROOT" 2>/dev/null || true
    if (( finished == 0 )); then preparation_done; fi
    exit "$finished"
}

# `--migrate-steps` before the program install (plan 2.7 steps 1 to 3): checks, the backup by the installed program, stop.
migrate_before_install() {
    local units
    migrate_phase 1
    say "Checking that the update can succeed"
    pf_check --release-dir "$SELF_DIR" || die "the update was refused; nothing was changed"
    migrate_phase 2
    say "Making a backup with the installed program"
    "$HUB_CLI" backup create || die "the backup failed; nothing was changed"
    migrate_phase 3
    say "Stopping the Hub's services (Spoolman keeps running for the copy)"
    units=$("$VENV/bin/python" -I -c '
from spoolwarden import config, updates
services, timers = updates._units(config.load())
for u in services:
    if u != "spoolman.service":
        print("service " + u)
for u in timers:
    print("timer " + u)
') || die "the services could not be listed; nothing was changed"
    printf '%s\n' "$units" | sed -n 's/^service //p' > "$SELF_DIR/.stopped-services"
    printf '%s\n' "$units" | sed -n 's/^timer //p' > "$SELF_DIR/.stopped-timers"
    # a Hub with no timer or no service to stop (an empty list) runs no bare `systemctl stop`, which systemd refuses
    units=$(cat "$SELF_DIR/.stopped-timers")
    # shellcheck disable=SC2086
    [ -z "$units" ] || systemctl stop $units 2>/dev/null || true
    units=$(cat "$SELF_DIR/.stopped-services")
    # shellcheck disable=SC2086
    [ -z "$units" ] || systemctl stop $units || die "the Hub's services could not be stopped; they are started again"
    # the installed version is the way back, written before the program install so a cut in it prints the repair line
    # with `--version <it>` (the wrapper and `updates.half_install` read `previous`); `update-migrate run` clears it before
    # the settings are saved, and `update-migrate finish` clears it again
    "$VENV/bin/python" -I -c 'from spoolwarden import updates; updates._write_state(previous=updates.current_version())' \
        || die "the installed version could not be recorded; the Hub's services are started again"
    # phase 4 is written later, just before the first step that replaces program files (the venv rebuild below): a failure
    # in the package install (dpkg lock, network) ends as "nothing was changed" and starts the stopped units again
}


MODE=""
CUSTOM=""
CUSTOM_SET=0
SETS=""
SERVER_ADDR=""
RESTORE=""
PASSWORD_FILE=""
KEY_FILE=""                # --key-file: a `enterprise key-export` file, imported between the set-up and the restore
WITH_HOST_FILES=""         # --with-host-files: handed to the restore of --restore
GUIDED=0                   # 1: the first question was answered Yes
GUIDED_DEFAULT=y           # open point 5: the answer Enter gives (y or n)
ASKED=""                   # the first-run marks this run earns by asking (firstrun.py): features
HUB_PORT=""                # a first install's port, written to the config; empty: the code's 8710 stays
STATION_PORT=""            # a new station install's port
while [ $# -gt 0 ]; do
    case "$1" in
        --mode) [ $# -ge 2 ] || usage; MODE="$2"; shift 2 ;;
        --mode=*) MODE="${1#--mode=}"; shift ;;
        --modules) [ $# -ge 2 ] || usage; CUSTOM="$2"; CUSTOM_SET=1; shift 2 ;;
        --modules=*) CUSTOM="${1#--modules=}"; CUSTOM_SET=1; shift ;;
        --set) [ $# -ge 2 ] || usage; add_set "$2"; shift 2 ;;
        --set=*) add_set "${1#--set=}"; shift ;;
        --server) [ $# -ge 2 ] || usage; SERVER_ADDR="$2"; shift 2 ;;
        --server=*) SERVER_ADDR="${1#--server=}"; shift ;;
        --hub) [ $# -ge 2 ] || usage; SERVER_ADDR="$2"; shift 2 ;;
        --hub=*) SERVER_ADDR="${1#--hub=}"; shift ;;
        --restore) [ $# -ge 2 ] || usage; RESTORE="$2"; shift 2 ;;
        --restore=*) RESTORE="${1#--restore=}"; shift ;;
        --password-file) [ $# -ge 2 ] || usage; PASSWORD_FILE="$2"; shift 2 ;;
        --password-file=*) PASSWORD_FILE="${1#--password-file=}"; shift ;;
        --key-file) [ $# -ge 2 ] || usage; KEY_FILE="$2"; shift 2 ;;
        --key-file=*) KEY_FILE="${1#--key-file=}"; shift ;;
        --with-host-files) WITH_HOST_FILES=1; shift ;;
        --migrate) MIGRATE=1; shift ;;
        --migrate-run) MIGRATE=2; shift ;;         # started by --migrate, as the unit
        --migrate-steps) MIGRATE=3; shift ;;       # started by --migrate-run: the work itself
        --import-anyway | --repoint-printers) MIGRATE_FLAGS+=("$1"); shift ;;
        --trust-cert) [ $# -ge 2 ] || usage; add_trust "$2"; shift 2 ;;
        --trust-cert=*) add_trust "${1#--trust-cert=}"; shift ;;
        *) usage ;;
    esac
done
if [ "$MIGRATE" -eq 0 ]; then
    [ "${#MIGRATE_FLAGS[@]}" -eq 0 ] || die "--import-anyway, --trust-cert and --repoint-printers go with --migrate"
elif [ -n "$MODE$CUSTOM$SERVER_ADDR$RESTORE$PASSWORD_FILE$WITH_HOST_FILES" ] || [ "$CUSTOM_SET" -eq 1 ]; then
    die "--migrate takes no other install option than --import-anyway, --trust-cert and --repoint-printers"
fi
if [ -n "$RESTORE" ]; then
    [ -f "$RESTORE" ] || die "$RESTORE: no such file (give the backup .zip or .enc from the Hub page or spoolwarden backup create)"
    RESTORE="$(cd "$(dirname "$RESTORE")" && pwd)/$(basename "$RESTORE")"
fi
if [ -n "$PASSWORD_FILE" ]; then
    [ -n "$RESTORE" ] || die "--password-file requires --restore"
    [ -f "$PASSWORD_FILE" ] || die "$PASSWORD_FILE: no such password file"
    PASSWORD_FILE="$(cd "$(dirname "$PASSWORD_FILE")" && pwd)/$(basename "$PASSWORD_FILE")"
fi
[ -z "$WITH_HOST_FILES" ] || [ -n "$RESTORE" ] || die "--with-host-files requires --restore"
if [ -n "$KEY_FILE" ]; then   # refused here, before anything is set up
    case ",$CUSTOM," in
        *,enterprise,*) [ -n "$RESTORE" ] || die "--key-file requires --restore" ;;
        *) die "--key-file goes with --restore and --modules ...,enterprise" ;;
    esac
    [ -f "$KEY_FILE" ] || die "$KEY_FILE: no such key file"
    [ -t 0 ] || die "--key-file asks for the key file's passphrase: run this at a terminal"
    KEY_FILE="$(cd "$(dirname "$KEY_FILE")" && pwd)/$(basename "$KEY_FILE")"
fi
case "$MODE" in            # the Hub's setup names are the old words under new names
    hub) MODE=server ;;
    weigh-station) MODE=station ;;
    hub-with-weigh-station) MODE=all-in-one ;;
esac
case "$MODE" in
    "" | server | station | all-in-one) ;;
    *) die "unknown mode '$MODE' (use server, station or all-in-one; to choose single features use --modules a,b,c)" ;;
esac
if [ "$CUSTOM_SET" -eq 1 ]; then
    [ -z "$MODE" ] || die "use --mode or --modules, not both"
    MODE=custom                # internal: reached only through --modules or the installer's menu
    CUSTOM=",$CUSTOM"          # names are checked and what they need is added just before the address check
fi
if [ -n "$SETS" ]; then
    [ "$MODE" = custom ] || die "--set goes with --modules (a custom feature list)"
    FLAG_ADDR=$(printf '%s\n' "$SETS" | sed -n 's/^set station\.allow=//p' | head -n 1)
    [ -z "$SERVER_ADDR" ] && SERVER_ADDR="$FLAG_ADDR"
fi
if [ -n "$SERVER_ADDR" ] && bad_addr "$SERVER_ADDR"; then
    die "--server takes one name or address, e.g. kit.example.lan or 192.0.2.10"
fi
# A station re-run without --server and without a terminal (the updater, get.sh piped to bash) keeps the server
# address the station already has: the first non-local station.allow entry of its config. At a terminal the
# custom menu or the "Server address" prompt below decide. FK_ETC: tests only, as in the program.
SAVED_DIR="${SPOOLWARDEN_ETC:-${FK_ETC:-$ETC}}"
# The first lines of the address pick, for both readers below: the first non-local station.allow entry.
PICK='print(next((str(a).strip() for a in allow if str(a).strip() not in ("127.0.0.1", "localhost", "::1")), ""))'
if [ -z "$SERVER_ADDR" ] && ! [ -t 0 ] && { [ "$MODE" = station ] || [ "$MODE" = custom ]; } \
        && { [ -f "$SAVED_DIR/config.xml" ] || [ -f "$SAVED_DIR/config.json" ]; }; then
    SAVED_ADDR=""
    # The settings are read by the Hub's own Python (config.xml or config.json, whichever the program reads).
    if [ -x "$VENV/bin/python" ]; then
        SAVED_ADDR=$(FK_ETC="$SAVED_DIR" SPOOLWARDEN_ETC="$SAVED_DIR" "$VENV/bin/python" -I -c "
try:
    from spoolwarden import config
except ImportError:
    from filament_kit import config
allow = (config.load_raw().get('station') or {}).get('allow') or []
$PICK" 2>/dev/null) || SAVED_ADDR=""
    fi
    # No Hub Python yet, or it cannot read the settings (damaged config.xml): the config.json form, with plain JSON.
    if [ -z "$SAVED_ADDR" ] && [ -f "$SAVED_DIR/config.json" ] && command -v python3 >/dev/null 2>&1; then
        SAVED_ADDR=$(python3 -I -c "
import json, sys
try:
    with open(sys.argv[1], encoding='utf-8') as fh:
        allow = (json.load(fh).get('station') or {}).get('allow') or []
except (OSError, ValueError, AttributeError):
    allow = []
$PICK" "$SAVED_DIR/config.json" 2>/dev/null) || SAVED_ADDR=""
    fi
    SAVED_ADDR=$(printf '%s' "$SAVED_ADDR" | tr -d '\r')
    if [ -n "$SAVED_ADDR" ] && ! bad_addr "$SAVED_ADDR"; then
        SERVER_ADDR="$SAVED_ADDR"
        echo "using the station's saved server address $SAVED_ADDR (--server changes it)" >&2
    fi
fi
# Checked before anything is installed: a station without the server's address would answer nobody.
if [ "$MODE" = station ] && [ -z "$SERVER_ADDR" ] && ! [ -t 0 ]; then
    die "station mode needs the Hub's address: run again with --server <name-or-IP>"
fi

# Files sit next to this script in the release tarball (install/...), or in the
# same directory when run from a source checkout (install/install.sh).
HERE=$(cd "$(dirname "$0")" && pwd)
if [ -d "$HERE/install/systemd" ]; then
    RES="$HERE/install"
else
    RES="$HERE"
fi
WHEEL=""                   # the program wheel: spoolwarden-*.whl in a two-wheel release, else filament_kit-*.whl
STUB_WHEEL=""              # the stub dist's filament_kit-*.whl (two-wheel release only; it owns both console scripts)
for w in "$HERE"/spoolwarden-*.whl; do
    if [ -f "$w" ]; then
        WHEEL="$w"
    fi
done
TWO_WHEELS=0
[ -z "$WHEEL" ] || TWO_WHEELS=1
for w in "$HERE"/filament_kit-*.whl; do
    if [ -f "$w" ]; then
        if [ "$TWO_WHEELS" -eq 1 ]; then STUB_WHEEL="$w"; else WHEEL="$w"; fi
    fi
done
# A build from unstable (last part 90 or higher) was never published: get.sh would fetch another release.
case "${WHEEL##*/}" in *-*.*.9[0-9]-*) AGAIN='sudo ./install.sh, in the folder it was unpacked in' ;; esac

# ---------- 0. checks ----------
[ "$(id -u)" -eq 0 ] || die "run as root: sudo ./install.sh"
# BEGIN unfinished purge
# A full removal that was cut off is finished first: installing over it could leave a machine that does neither.
PURGE_MARK="${EXPORT_TRUST_DIR:-/etc/spoolwarden-export-trust}/database-removed"
if [ -e "$PURGE_MARK" ] || [ -L "$PURGE_MARK" ]; then
    finish=$(sed -n 's/^finish with: //p' "$PURGE_MARK" 2>/dev/null | tail -n 1) || finish=""
    die "a full removal of Spoolwarden did not finish on this machine; nothing was changed. Finish it with: ${finish:-sudo $HERE/uninstall.sh --purge}"
fi
# one cut before it marked anything may still hold units down
if [ -f "${PURGE_RUN_DIR:-/run/spoolwarden-purge}/release.sh" ]; then bash "${PURGE_RUN_DIR:-/run/spoolwarden-purge}/release.sh"; fi
# END unfinished purge
[ -n "$WHEEL" ] || die "no spoolwarden-*.whl or filament_kit-*.whl found next to install.sh"
case "${WHEEL##*/}" in
    spoolwarden-*) [ -n "$STUB_WHEEL" ] || die "spoolwarden-*.whl needs the stub filament_kit-*.whl next to install.sh" ;;
esac
[ -r /etc/os-release ] || die "cannot read /etc/os-release"
# shellcheck disable=SC1091
. /etc/os-release
major=${VERSION_ID%%.*}
if [ "${ID:-}" != ubuntu ] || ! [ "$major" -ge "$MIN_UBUNTU_MAJOR" ] 2>/dev/null; then
    die "Ubuntu 24.04 or newer is required (found ${PRETTY_NAME:-unknown})"
fi
if [ "${SPOOLWARDEN_NO_SYSTEMD:-${FK_NO_SYSTEMD:-}}" != 1 ] && [ ! -d /run/systemd/system ]; then
    die "systemd is not running on this computer, and Spoolwarden runs as systemd services"
fi
if grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then
    echo "note: this is WSL, which is not a supported server: a phone on your network cannot reach a server inside it."
fi
refuse_held_restore
refuse_older_release || exit 1
refuse_old_dump_client
[ "$MIGRATE" -ne 1 ] || migrate_start
[ "$MIGRATE" -ne 2 ] || migrate_run

# --modules names are checked now, before any package or venv work, against the module registry inside the
# wheel (a wheel is a zip file; the names come from spoolwarden/modules.py and spoolwarden/plugins/).
if [ "$MODE" = custom ]; then
    python3 -I - "$WHEEL" "$CUSTOM" <<'PYEOF' || exit 1
import ast, re, sys, zipfile, zlib

def _read_bounded(z, name, limit=1024 * 1024):
    with z.open(name) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{name} exceeds {limit} bytes")
    return data.decode("utf-8")

try:
    zctx = zipfile.ZipFile(sys.argv[1])
except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as e:
    sys.exit(f"error: cannot read wheel: {e}")

with zctx as z:
    try:
        text = _read_bounded(z, "spoolwarden/modules.py")
    except (KeyError, OSError, zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, NotImplementedError, ValueError, UnicodeDecodeError, zlib.error, EOFError) as e:
        sys.exit(f"error: invalid wheel ({e})")
    known = list(dict.fromkeys(re.findall(r'_m\(\s*[\'"]([a-z0-9_]+)[\'"]', text)))
    for info in sorted(z.namelist()):
        if info == "spoolwarden/plugins/__init__.py" or not re.fullmatch(r"spoolwarden/plugins/([a-z0-9_]+)(?:/(?:plugin|__init__))?\.py", info):
            continue
        try:
            tree = ast.parse(_read_bounded(z, info), filename=info)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if not ((isinstance(fn, ast.Name) and fn.id == "ModuleMeta")
                        or (isinstance(fn, ast.Attribute) and fn.attr == "ModuleMeta")):
                    continue
                val = None
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    val = node.args[0].value
                else:
                    for kw in node.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                            val = kw.value.value
                            break
                if val and re.fullmatch(r"[a-z0-9_]+", val) and val not in known:
                    known.append(val)
        except (KeyError, OSError, zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, NotImplementedError, ValueError, UnicodeDecodeError, SyntaxError, RecursionError, zlib.error, EOFError):
            continue

req = [n.strip() for n in sys.argv[2].split(",") if n.strip()]
if not req:
    sys.exit("error: no features selected\nfix: use feature names from: %s" % ", ".join(known))
bad = [n for n in req if n not in known]
if bad:
    sys.exit("error: unknown feature %s\nfix: use feature names from: %s" % (", ".join(bad), ", ".join(known)))
PYEOF
fi

FIRST_INSTALL=1
{ [ -f "$SAVED_DIR/config.xml" ] || [ -f "$SAVED_DIR/config.json" ]; } && FIRST_INSTALL=0
# read by `modules apply`: a release put over an installed Hub never stops to ask for the Label Reader's key
[ "$FIRST_INSTALL" -eq 1 ] || export SPOOLWARDEN_UPDATE=1
# no marker: this run mends a program left half in place, and its `modules apply` ends what the cut one left recorded
[ -f "$OPT/.fk-installed" ] || export SPOOLWARDEN_REPAIR=1
# not the updater's run (it unpacks under releases/.work): its `modules apply` ends an earlier failed update of this version
case "$SELF_DIR/" in "$OPT_DIR"/releases/.work/*) ;; *) export SPOOLWARDEN_HAND_INSTALL=1 ;; esac
[ "$MIGRATE" -ne 3 ] || migrate_before_install

if [ -n "${RESTORE:-}" ]; then   # said before anything is set up or restored
    echo "If this backup comes from another Hub that is still running: switch that Hub off now and leave it off."
    echo "Two Hubs would both send work to the same printers, and what is written on the old one after its backup is lost."
fi

# ---------- 1. packages (each module's packages come with `modules apply`) ----------
say "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
# wait for the dpkg lock: on a fresh Ubuntu, unattended-upgrades often holds it for a few minutes. stdin from
# /dev/null: apt never reads the terminal (the questions of this script do)
APT_FAILED="the package manager could not download; check the network and run the same command again"
apt-get -o DPkg::Lock::Timeout="$DPKG_LOCK_TIMEOUT" update -q </dev/null || die "$APT_FAILED"
apt-get -o DPkg::Lock::Timeout="$DPKG_LOCK_TIMEOUT" install -y python3-venv curl </dev/null || die "$APT_FAILED"

# ---------- 2. user and folders (the spoolman and filament-kit-station users: created by apply) ----------
say "Creating the service user"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin "$SERVICE_USER"
fi

install -d -m 750 -o filament-kit -g filament-kit "$STATE"
# presets (live upload, builds), the updated library, and local library additions
install -d -m 750 -o filament-kit -g filament-kit "$STATE/profiles" "$STATE/library" "$STATE/library-local"
# setgid: files the CLI later writes here as root (config.xml, config.json, key) keep the
# filament-kit group, so the service can still read them.
install -d -m 2750 -o root -g "$SERVICE_USER" "$ETC"
# root's backups (a restore's pinned upload too): the setup page's helper may write here, so it must exist before it runs
install -d -m 700 -o root -g root /var/backups/filament-kit

# ---------- 3. Spoolwarden ----------
# The marker is removed before and written after the venv work, so a failed
# install leaves no marker and the next run rebuilds the venv from scratch.
# Both reach the disk in that order, so a reset never leaves a marker over empty or missing files.
# It carries the system Python version, so a distro Python upgrade rebuilds the venv.
PYVER=$(python3 --version 2>&1)
FK_MARKER="$OPT/.fk-installed"; MARKER=$FK_MARKER    # written when the program is whole
OLD_NAME=0                 # asked before the new command is installed below
if from_old_name /usr/local/bin; then OLD_NAME=1; fi
say "Installing Spoolwarden ($(basename "$WHEEL"))"
begin_program_files
mkdir -p "$OPT"
end_program_files
# before phase 4 and before the old venv or marker is touched; a first install and a repair (no marker: SPOOLWARDEN_REPAIR
# was set above) are not asked
if [ "$MIGRATE" -eq 3 ] || { [ -z "${SPOOLWARDEN_REPAIR:-}" ] && [ "${SPOOLWARDEN_PROGRAM_CHECKED:-}" != 1 ]; }; then
    program_space_check
    migrate_pip_probe
fi
}

# BEGIN INSTALLER OWNER
# The owner keeps this PID. Only the named bootstrap is born with an inherited
# lock. Ordinary Bash starts after the owner has acknowledged complete closure.
installer_owner() {
    local owner
    IFS= read -r -d '' owner <<'PY_OWNER' || :
import ctypes
import errno
import fcntl
import os
import select
import signal
import stat
import subprocess
import sys
import time

declaration = "SPOOLWARDEN_TRANSITION_LOCK_FD"
script, snapshot, authority, etc, *arguments = sys.argv[1:]
lock = authority + "/transition.lock"
cli = "/usr/local/bin/spoolwarden"
hub = os.environ.get("SPOOLWARDEN_CLI") or cli
libc = ctypes.CDLL(None, use_errno=True)


def require(ok, message="installer coordination failed"):
    if not ok:
        raise SystemExit("error: " + message)


def prctl(option, value):
    require(libc.prctl(option, value, 0, 0, 0) == 0, "cannot supervise installer processes")


def aliases():
    try:
        target = os.lstat(lock)
    except FileNotFoundError:
        return set()
    require(stat.S_ISREG(target.st_mode), "invalid inherited transition lock")
    result = set()
    for entry in os.listdir("/proc/self/fd"):
        try:
            if os.path.samestat(os.fstat(int(entry)), target):
                result.add(int(entry))
        except OSError as exc:
            if exc.errno != errno.EBADF:  # directory descriptor closed by listdir
                raise
    require(not result.intersection({0, 1, 2}), "transition lock on standard input or output")
    return result


def validate(fd):
    require(fd in aliases(), "invalid inherited transition lock")
    with open(f"/proc/self/fdinfo/{fd}") as info:
        require(any(line.startswith("lock:") and " FLOCK " in line and " WRITE " in line
                    for line in info), "unlocked or shared inherited transition lock")


def current_record(path):
    # The new package is not installed yet. Match datastore_mode._record_bytes
    # here, including one retry for atomic replacement and the oversize byte.
    limit = 64 * 1024
    for attempt in range(2):
        try:
            record_fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            require(not attempt, "mode record disappeared during replacement")
            return None
        try:
            before = os.fstat(record_fd)
            require(stat.S_ISREG(before.st_mode), "invalid mode record")
            data = bytearray()
            while len(data) <= limit:
                chunk = os.read(record_fd, limit + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            after = os.fstat(record_fd)
            current = os.stat(path, follow_symlinks=False)
            if not os.path.samestat(after, current):
                continue
            require(len(data) <= limit, "mode record exceeds 64 KiB")
            stamp = (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            require(len(data) == before.st_size and all(
                (s.st_size, s.st_mtime_ns, s.st_ctime_ns) == stamp for s in (after, current)
            ), "mode record changed while reading")
            return bytes(data)
        finally:
            os.close(record_fd)
    raise SystemExit("error: mode record replaced twice while reading")


def refuse_migration():
    # Preserve first install and the separate leftover-record check. A failed
    # lookup other than absence must not silently disable the precheck.
    import xml.etree.ElementTree as ET
    try:
        try:
            os.stat(etc + "/enterprise/database.xml")
        except FileNotFoundError:
            return
        data = current_record(authority + "/datastore-mode.xml")
        if data is None:
            return
        require(b"<!DOCTYPE" not in data and b"\0" not in data, "invalid mode record")
        root = ET.fromstring(data)
    except (OSError, ET.ParseError, LookupError, ValueError) as exc:
        raise SystemExit("error: cannot read mode record; nothing was changed") from exc
    # Full record and checksum validation belongs to datastore establish.
    modes = root.findall("mode")
    require(root.tag == "datastore-mode" and len(modes) == 1 and not len(modes[0]), "invalid mode record")
    mode = (modes[0].text or "").strip()
    require(mode != "MIGRATING" and b"<mode>MIGRATING</mode>" not in data,
            "a database migration has this Hub (the mode record says MIGRATING); nothing was changed")
    require(mode in ("HOME", "LEGACY_SPLIT", "ENTERPRISE_PG", "RECOVERY_REQUIRED"), "invalid mode record")


def inherited_lock():
    raw = os.environ.pop(declaration, None)
    if raw is None:
        require(not aliases(), "undeclared transition lock")
        return None
    require(raw.isascii() and raw.isdecimal() and not raw.startswith("0") and len(raw) <= 10,
            "invalid inherited transition lock")
    fd = int(raw)
    validate(fd)
    for alias in aliases() - {fd}:
        os.close(alias)
    refuse_migration()
    return fd


def gate(fd):
    refuse_migration()
    if fd is None:
        old = os.umask(0o077)
        try:
            fd = os.open(lock, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        finally:
            os.umask(old)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"error: a database migration holds the transition lock ({lock}); nothing was changed")
    validate(fd)
    require(aliases() == {fd})
    return fd


def bootstrap(fd, parent, source):
    # No shell hooks, lookup, fork or ordinary work during this role.
    if fd is not None:
        validate(fd)
        os.close(fd)
    require(declaration not in os.environ and not aliases(), "installer bootstrap retained lock")
    prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    require(os.getppid() == parent)
    os.close(request)
    os.close(reply)
    os.write(send, b"clean\0\0")
    require(os.read(receive, 1) == b"+")
    os.close(send)
    os.close(receive)
    for sig in watched:
        signal.signal(sig, signal.SIG_DFL)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_SETMASK, original)
    # Reopen only for a single builtin read or printf. Ordinary programs and
    # their descendants cannot keep the coordination pipes open across exec.
    proc = f"/proc/{parent}/fd"
    os.execv("/bin/bash", ["bash", "-c", source, script, f"{proc}/{send}",
                           f"{proc}/{receive}", "early" if fd is not None else "late", *arguments])


class WorkerExited(Exception):
    """Collect the shell's actual status before deciding whether the exit is an error."""


def monitor(request, reply, lifetime):
    channel = select.poll()
    channel.register(request, select.POLLIN)
    channel.register(reply, 0)  # POLLERR, POLLHUP or POLLNVAL only
    channel.register(lifetime, select.POLLIN)
    return channel


def check_cancelled():
    if interrupted:
        raise SystemExit(128 + interrupted)


def check_peer(events):
    # A buffered frame can outlive the shell that sent it. A successful write
    # cannot prove receipt either, since the owner holds both pipe ends.
    if events.get(lifetime) == select.POLLIN:
        raise WorkerExited
    check_cancelled()
    require(all(number == request and flags == select.POLLIN for number, flags in events.items()),
            "installer coordination transport failed")


def before_action():
    events = dict(channel.poll(0))
    check_peer(events)
    require(not events, "unexpected request before installer acknowledgement")
    check_cancelled()


def acknowledge(answer=b"+"):
    before_action()
    require(os.write(reply, answer) == 1, "installer acknowledgement failed")


def next_frame(starting=False):
    data = bytearray()
    while True:
        ready = dict(channel.poll(10000 if starting or data else None))
        check_peer(ready)
        require(ready, "installer bootstrap or frame timed out")
        require(request in ready, "installer coordination transport failed")
        chunk = os.read(request, 4096)
        require(chunk, "truncated installer request")
        data.extend(chunk)
        require(len(data) <= 131072, "oversized installer request")
        if data.endswith(b"\0\0"):
            return [os.fsdecode(x) for x in bytes(data[:-2]).split(b"\0")]


def migration_flags(flags):
    rest = iter(flags)
    for name in rest:
        if name == "--trust-cert":
            digest = next(rest, "")
            require(len(digest) == 64 and all(c in "0123456789abcdef" for c in digest))
        else:
            require(name in ("--import-anyway", "--repoint-printers"))
    return flags


def named(fd, args):
    global running
    validate(fd)
    before_action()
    child = subprocess.Popen([hub, *args], env=dict(os.environ, **{declaration: str(fd)}), pass_fds=(fd,))
    child_handle = os.pidfd_open(child.pid)
    running = child_handle
    try:
        if interrupted:
            child.send_signal(interrupted)
        while child.poll() is None:
            events = dict(channel.poll(100))
            check_peer(events)
            require(not events, "unexpected request during named handoff")
        # The forwarded signal may have ended the child before the first poll.
        check_cancelled()
        return child.returncode
    finally:
        running = lifetime
        os.close(child_handle)
        if child.poll() is None:
            if not interrupted:
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def supervise(fd):
    require(next_frame(True) == ["clean"], "installer bootstrap did not confirm closure")
    acknowledge()
    phase = "prepare"
    while True:
        fields = next_frame()
        before_action()
        if phase == "prepare" and fd is not None and fields == ["complete"]:
            return fd, fields
        if phase == "prepare" and fields == ["gate"]:
            fd = gate(fd)
            os.environ["DEBIAN_FRONTEND"] = "noninteractive"
            phase = "install"
        elif phase == "install" and fields[0] == "switch":
            if named(fd, ["update-migrate", "run", *migration_flags(fields[1:])]):
                return fd, ["failed"]
            phase = "switched"
        elif (phase, fields) in (("switched", ["apply"]), ("install", ["enterprise"])):
            # "enterprise": a restore onto a new machine sets Enterprise up first, and activates nothing fresh in it.
            setup = phase == "install"
            if setup:
                os.environ["SPOOLWARDEN_NO_FRESH_ACTIVATION"] = "1"
            if named(fd, ["modules", "apply", *(["--no-pair"] if setup else [])]):
                return fd, ["failed"]
            phase = "set-up" if setup else "applied"
        elif phase == "set-up" and len(fields) == 2 and fields[0] == "key-import" and os.path.isabs(fields[1]):
            # --key-file: the command asks for the passphrase and the confirmation itself; neither is in argv.
            if named(fd, ["enterprise", "key-import", fields[1]]):
                return fd, ["failed"]
        elif phase == "applied" and fields == ["finished"]:
            return fd, fields
        elif ((phase == "install" and fields in (["modules"], ["guided"])) or
              (phase in ("install", "set-up") and fields[0] == "restore"
               and len(paths := [x for x in fields[1:] if x != "--with-host-files"]) in (1, 2)
               and all(os.path.isabs(x) for x in paths))):
            return fd, fields
        else:
            raise SystemExit("error: unexpected installer phase")
        acknowledge()


def forward(sig, frame):
    global interrupted
    interrupted = interrupted or sig
    if running is None:
        return
    try:
        signal.pidfd_send_signal(running, sig)
    except ProcessLookupError:
        pass


def still_runs(pid):
    """Whether `pid` still runs: a child that ended and only waits to be collected is no work left running."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as state:
            return state.read().rpartition(b")")[2].split()[0] not in (b"Z", b"X")
    except (FileNotFoundError, ProcessLookupError):
        return False


def reap():
    # Reap only this process's children. Never signal the caller's process
    # group. Direct descendants of an interrupted command may be adopted
    # later. They must also exit before we release the original description.
    deadline = time.monotonic() + 5
    signalled = set()
    unexpected = False
    while True:
        try:
            if os.waitpid(-1, os.WNOHANG)[0]:
                continue
        except ChildProcessError:
            return unexpected
        sig = signal.SIGKILL if time.monotonic() >= deadline else signal.SIGTERM
        with open(f"/proc/self/task/{parent}/children") as children:
            for raw in children.read().split():
                pid = int(raw)
                if (pid, sig) not in signalled and still_runs(pid):
                    unexpected = True
                    try:
                        os.kill(pid, sig)
                    except ProcessLookupError:
                        pass
                    signalled.add((pid, sig))
        time.sleep(0.05)


fd = inherited_lock()
with os.fdopen(int(snapshot), "rb") as install:
    text = install.read()
prefix, boundary, tail = text.partition(b"\n# BEGIN INSTALLER OWNER\n")
_, end, ordinary = tail.partition(b"\n# END INSTALLER OWNER\n")
require(boundary and end, "missing installer role boundaries")
source = os.fsdecode(prefix + b"\n" + ordinary)
prctl(36, 1)  # PR_SET_CHILD_SUBREAPER
request, send = os.pipe()
receive, reply = os.pipe()
watched = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
original = signal.pthread_sigmask(signal.SIG_BLOCK, watched)
interrupted = 0
parent = os.getpid()
for pending in watched:
    if pending in signal.sigpending():
        raise SystemExit(128 + pending)
worker = os.fork()
if worker == 0:
    try:
        bootstrap(fd, parent, source)
    finally:
        os._exit(1)
running = None
try:
    lifetime = os.pidfd_open(worker)
    running = lifetime
    channel = monitor(request, reply, lifetime)
    for sig in watched:
        signal.signal(sig, forward)
    signal.pthread_sigmask(signal.SIG_SETMASK, original)
    try:
        result = supervise(fd)
        acknowledge(b"-" if result[1] == ["failed"] else b"+")
        events = dict(channel.poll(10000))
        if lifetime not in events:
            check_cancelled()
            raise SystemExit("error: installer did not retire after its terminal phase")
    except WorkerExited:
        result = None
    _, status = os.waitpid(worker, 0)
    running = None
    rc = os.waitstatus_to_exitcode(status)
    if rc:
        raise SystemExit(rc if rc > 0 else 128 - rc)
    check_cancelled()
    require(result is not None, "installer exited without a terminal phase")
    require(events == {lifetime: select.POLLIN}, "unexpected terminal coordination event")
    if result[1] == ["failed"]:
        raise SystemExit(1)
finally:
    for number in (request, send, receive, reply):
        os.close(number)
    running = None
    unexpected = reap()

fd, terminal = result
require(not unexpected, "installer left work running at handoff")
check_cancelled()
validate(fd)
check_cancelled()
if terminal[0] in ("finished", "complete"):
    sys.exit(0)
for sig in (*watched, signal.SIGPIPE):
    signal.signal(sig, signal.SIG_DFL)
check_cancelled()
if terminal[0] == "restore":
    # Release this owner's last reference before restore, even if exec fails.
    # An upstream updater may independently still hold the original lock.
    os.close(fd)
    require(not aliases())
    # T07-8 / T08 5.2: the restored backup decides the database; its `modules apply` never activates a fresh one.
    os.environ["SPOOLWARDEN_NO_FRESH_ACTIVATION"] = "1"
    paths = [x for x in terminal[1:] if x != "--with-host-files"]
    password = ["--password-file", paths[1]] if len(paths) == 2 else []
    host_files = [x for x in terminal[1:] if x == "--with-host-files"]
    argv = [cli, "restore", "--yes", *password, *host_files, paths[0]]
else:
    if terminal[0] == "guided":
        os.environ["FK_GUIDED"] = "1"
    os.set_inheritable(fd, True)
    os.environ[declaration] = str(fd)
    argv = [cli, "modules", "apply"]
try:
    check_cancelled()
    os.execv(cli, argv)
except OSError as exc:
    print(f"{cli}: {exc}", file=sys.stderr)
    sys.exit(127 if isinstance(exc, FileNotFoundError) else 126)
PY_OWNER
    # `status` asks this lock whether an install is at work (updates.under_way): it is inherited through to the end of
    # `modules apply`, whatever started this run, and dropped by the kernel when the run dies.
    local running    # the descriptor holding that shared lock
    # a root-only file: no other account can hold its lock and keep `status` or an update waiting
    if [ -d "$OPT/releases" ] && (umask 077; : >>"$OPT/releases/.lock") && exec {running}<"$OPT/releases/.lock"; then
        flock -s -w 10 "$running" || true
    fi
    exec {snapshot}<<< "$INSTALL_CODE"
    exec /usr/bin/python3 -I -S -c "$owner" "$0" "$snapshot" "$AUTHORITY_DIR" "$ETC" "$@"
    exit 1
}
# Save the body before any preparation can replace a relative or absolute
# launch path. Never reopen that path at the late standalone transition.
unset INSTALL_CODE
IFS= read -r -d '' INSTALL_CODE < "$0" && die "invalid installer source"
[[ $INSTALL_CODE == *'# END INSTALLER OWNER'* ]] || die "cannot read installer source"
if [[ -v SPOOLWARDEN_TRANSITION_LOCK_FD ]]; then
    installer_owner "$@"
fi
# Direct installs without Python still run the shell refusal check and install
# prerequisites first. The standalone owner takes the lock only at the gate.
INSTALL_ROLE=standalone
for entry in /proc/"$BASHPID"/fd/*; do
    [[ ! $entry -ef $AUTHORITY_DIR/transition.lock ]] || die "undeclared transition lock"
done
prepare_install "$@"
[ -d "$AUTHORITY_DIR" ] || install -d -o root -g root -m 755 "$AUTHORITY_DIR"
values=()
for field in "${INSTALL_FIELDS[@]}"; do values+=("${!field}"); done
installer_owner "${values[@]}" "${MIGRATE_FLAGS[@]}"
# END INSTALLER OWNER
REQUEST_PIPE=$1 REPLY_PIPE=$2 INSTALL_ROLE=$3
shift 3
if [[ $INSTALL_ROLE == early ]]; then
    prepare_install "$@"
else
    for field in "${INSTALL_FIELDS[@]}"; do
        printf -v "$field" '%s' "$1"
        shift
    done
    MIGRATE_FLAGS=("$@")
fi
request_phase gate
# Earlier versions bundled the spec library inside the program. Keep a copy of it before the venv is replaced and
# hand it to the new program below, so an upgrade keeps its library (and its profiles do not change).
LEGACY_LIB=""
if [ ! -f "$STATE/library/current.xml" ] && [ ! -f "$STATE/library/current.json" ]; then
    for d in "$VENV"/lib/python*/site-packages/filament_kit/library_data; do
        if [ -f "$d/index.json" ] && [ -d "$d/library" ]; then
            LEGACY_LIB=$(mktemp -d)
            cp -a "$d/." "$LEGACY_LIB/"
            chmod -R a+rX "$LEGACY_LIB"
            break
        fi
    done
fi
[ "$MIGRATE" -ne 3 ] || migrate_phase 4                    # the program is replaced from here; the failure rule reads this
# the installed release, kept outside the venv: a failed run can leave the venv without the program
# (two folders can be there after a failed run: the highest number, compared as numbers, is the release)
newest=$(for info in "$VENV"/lib/python*/site-packages/spoolwarden-*.dist-info; do
    [ -d "$info" ] || continue
    info=${info##*/spoolwarden-}
    printf '%s\n' "${info%.dist-info}"
done | sort -V | tail -n 1)
[ -z "$newest" ] || printf '%s\n' "$newest" > "$OPT/installed-release"
# BEGIN program kept
# The program that runs now stays whole beside the new one until this run has ended well, so that putting it back needs
# no network (D1119). Its marker is written last and says that the copy is complete.
KEPT="$OPT/program-before"
keep_program() {
    local file
    rm -rf "$KEPT" "$KEPT.marker" "$KEPT.files" "$KEPT.files.old" && mkdir "$KEPT.files" || return 1
    for file in uninstall.sh uninstall.sh.sha256 installed-release backup.sh; do    # this release's own, not the next one's
        [ ! -f "$OPT/$file" ] || cp -p "$OPT/$file" "$KEPT.files/" || return 1
    done
    cp -a "$VENV" "$KEPT" && cp "$MARKER" "$KEPT.marker.tmp" && sync -f "$KEPT" \
        && mv -f "$KEPT.marker.tmp" "$KEPT.marker" && sync "$OPT"
}
put_program_back() {    # also after a cut between its own two moves
    [ -f "$KEPT.marker" ] || return 0
    [ ! -f "$MARKER" ] || { drop_kept_program; return; }    # the new program is whole
    if [ -d "$KEPT" ]; then rm -rf -- "$VENV" && mv "$KEPT" "$VENV" || return 1; fi
    if [ -d "$KEPT.files" ]; then
        rm -f "$OPT/uninstall.sh" "$OPT/uninstall.sh.sha256" && cp -pR "$KEPT.files/." "$OPT/" \
            && rm -rf "$KEPT.files.old" && mv "$KEPT.files" "$KEPT.files.old" && rm -rf "$KEPT.files.old" || return 1
    fi
    mv -f "$KEPT.marker" "$MARKER" && rm -f "$OPT/installing-release" && sync "$OPT" || return 1
    restart_put_back
}
restart_put_back() {    # a running program goes on with the files it started from; a unit that is off stays off
    local unit verb
    for unit in "${OPT##*/}.service" "${OPT##*/}-inventory.service"; do
        verb=try-restart
        ! systemctl is-enabled --quiet "$unit" 2>/dev/null || verb=restart
        systemctl "$verb" "$unit" || echo "warning: $unit did not restart (see journalctl -u $unit)" >&2
    done
}
drop_kept_program() { rm -f "$KEPT.marker" && rm -rf "$KEPT" "$KEPT.marker.tmp" "$KEPT.files" "$KEPT.files.old"; }
# END program kept
put_program_back || die "the program that was installed before could not be put back from $KEPT (check df -h and journalctl -k); run the install command again: $AGAIN"
begin_program_files
rebuild=0    # 1: no whole program of this Python is here, so the venv is made again
venv_stays || rebuild=1
# What a half-written program cannot answer, kept beside it while it is whole: the oldest release a PostgreSQL Hub's
# database allows (get.sh reads it) and the release now being put in place (status names it in its repair).
# BEGIN kept folder driver
# A kept program folder that lost the driver gets it while the installed marker still stands: a run without a network
# then ends with the Hub as it was, and the next one keeps the folder again (D1111).
if [ "$rebuild" -eq 0 ] && [ -x "$VENV/bin/python" ] && ! "$VENV/bin/python" -I -c 'import psycopg' 2>/dev/null; then
    "$VENV/bin/python" -I -c 'import subprocess, sys, tempfile, zipfile
with tempfile.TemporaryDirectory() as new:    # the pins of this release, not yet installed
    zipfile.ZipFile(sys.argv[1]).extractall(new)
    sys.path.insert(0, new)
    from spoolwarden import config, datastore_mode as dm
    from spoolwarden.apply import egress
    if dm._enterprise_installed() and not config.files_say_enterprise_off():
        sys.exit(subprocess.run(egress.enterprise_pip_command()).returncode)' "$WHEEL" \
        || die "the PostgreSQL driver could not be fetched (a network is needed), and this Hub needs its database; nothing was changed. Run the install command again: $AGAIN"
fi
# END kept folder driver
if [ -f "$FK_MARKER" ]; then
    rm -f "$OPT/oldest-release"
    if grep -qE '<mode>(ENTERPRISE_PG|MIGRATING|RECOVERY_REQUIRED)</mode>' "$AUTHORITY_DIR/datastore-mode.xml" 2>/dev/null; then
        oldest=$(timeout 60 "$VENV/bin/python" -I -c 'from spoolwarden.enterprise.store import migrate
print(migrate.read_minimum_release() or "")' 2>/dev/null) || oldest=""
        [ -z "$oldest" ] || (umask 0022; printf '%s\n' "$oldest" > "$OPT/oldest-release")
    fi
fi
half=${WHEEL##*/}; half=${half#*-}
(umask 0022; printf '%s\n' "${half%%-*}" > "$OPT/installing-release")
for kept in "$OPT/installing-release" "$OPT/oldest-release"; do
    [ ! -f "$kept" ] || sync "$kept" || die "the disk did not take $kept (check df -h and journalctl -k); run the install command again: $AGAIN"
done
# This release's command before the program files, written whole and on the disk: a cut from here on is answered by it,
# so the repair names this release also when the earlier command cannot (0.8.2's). It runs the earlier program too.
# (under a name of its own until it is on the disk)
install -m 755 "$RES/spoolwarden-cli.sh" /usr/local/bin/spoolwarden.new
if ! { sync /usr/local/bin/spoolwarden.new && mv -f /usr/local/bin/spoolwarden.new /usr/local/bin/spoolwarden && sync /usr/local/bin; }; then
    die "the disk did not take the new spoolwarden command (check df -h and journalctl -k); run the install command again: $AGAIN"
fi
PROGRAM_KEPT=""
if [ "$rebuild" -eq 0 ] && [ -f "$MARKER" ]; then    # a venv of another Python is of no use to put back
    keep_program || { drop_kept_program; die "the program that runs now could not be copied to $KEPT (check df -h); nothing was changed. Run the install command again: $AGAIN"; }
    PROGRAM_KEPT=1
fi
rm -f "$FK_MARKER" "$OPT/uninstall.sh.sha256"
sync "$OPT" || die "the disk did not take the removal of the installed marker in $OPT (check df -h and journalctl -k); run the install command again: $AGAIN"
# BEGIN timers on the way out
# A run that stops with an error starts the timers it stopped, or names them while the driver is missing (D1111).
HELD_TIMERS=()
timers_on_the_way_out() {
    local timer rc=$?
    trap '' TERM HUP INT    # a second stop must not cut the way back in two
    if [ -n "${PROGRAM_KEPT:-}" ]; then    # first: the timers need the program they ran with
        if [ "$rc" -eq 0 ] || [ -f "$MARKER" ]; then    # ended well, or the new program is whole
            drop_kept_program
        elif put_program_back; then
            echo "the program that was installed before is back, without a download. To finish, run the install command again: ${AGAIN:-}" >&2
        else
            echo "the program that was installed before is kept in $KEPT and could not be put back; the next run of the install command does it" >&2
        fi
    fi
    [ "${#HELD_TIMERS[@]}" -gt 0 ] || return 0
    if "$VENV/bin/python" -I -c 'import sys
from spoolwarden import config, datastore_mode as dm
from spoolwarden.enterprise.store import datastore_probe
sys.exit(dm._enterprise_installed() and not config.files_say_enterprise_off() and datastore_probe.driver_missing())' 2>/dev/null; then
        for timer in "${HELD_TIMERS[@]}"; do
            systemctl start "$timer" || echo "warning: $timer did not start again (see journalctl -u $timer)" >&2
        done
        echo "these timers had been stopped and were started again: ${HELD_TIMERS[*]}" >&2
    else
        echo "these timers were stopped and stay stopped, the daily backup among them if listed: ${HELD_TIMERS[*]}. They start at the next good run of the install command, or when this computer is restarted" >&2
    fi
}
trap timers_on_the_way_out EXIT
trap 'exit 143' TERM HUP INT    # a stopped run ends by the same way
# END timers on the way out
# BEGIN timers held
# D1106: a rebuilt venv has no database driver until the block below, so no timer may start a job in between. Those
# that run are stopped and started again once the driver and the record are there; a run that dies leaves them to the
# next run's `modules apply` or the next boot.
HELD_TIMERS=()
if [ "$rebuild" -eq 1 ]; then
    for timer in "$SERVICE_USER"-{backup,db-maint,egress,ldap-sync,library,update}.timer spoolwarden-archive-expire.timer; do
        if systemctl is-active --quiet "$timer" 2>/dev/null; then
            systemctl stop "$timer" || die "$timer could not be stopped; the data is as it was. Run the install command again: $AGAIN"
            HELD_TIMERS+=("$timer")
        fi
    done
fi
# END timers held
[ "$rebuild" -eq 0 ] || rm -rf "$VENV"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install -q --upgrade pip
install_program
release_name=${WHEEL##*/}; release_name=${release_name#*-}
printf '%s\n' "${release_name%%-*}" > "$OPT/installed-release"
# BEGIN removal script
# This release's own removal script, kept beside its program: `spoolwarden uninstall --purge` runs no other.
if [ -f "$HERE/uninstall.sh" ]; then
    install -m 0755 "$HERE/uninstall.sh" "$OPT/uninstall.sh"
    removal_sum=$(sha256sum < "$OPT/uninstall.sh")
    printf '%s %s\n' "${release_name%%-*}" "${removal_sum%% *}" > "$OPT/uninstall.sh.sha256"
fi
# END removal script
# A custom list is closed first (what the chosen modules need goes on too), so the checks below see
# the real set: --modules station,printers has a server and needs no address.
check_words() {
if [ "$MODE" = custom ]; then
    CUSTOM=$(FK_MODULES="$CUSTOM" "$VENV/bin/python" -I -c '
import os, sys
from spoolwarden import modules
try:
    chosen, notes = modules.close_selection(os.environ["FK_MODULES"].split(","))
except modules.ModuleError as e:
    names = ", ".join(modules.MODULES)
    sys.exit(f"error: {e}\nfix: use feature names from: {names}")
for note in notes:
    print(note, file=sys.stderr)
print("," + ",".join(n for n in modules.MODULES if n in chosen))
') || exit 1
fi
# With the server on this machine the station reads it over loopback; an address would break that link.
case "$MODE:$CUSTOM,:$SETS" in
    custom:*,server,*:*"set station.allow="*)
        die "station.allow is for a station without the server on this machine; with server in the feature list the station is linked locally, so drop --set station.allow" ;;
esac
# A station whose server is on another machine needs that server's address (spec section 3):
# station mode, or custom with station on and server off.
NEED_ADDR=0
case "$MODE" in
    station) NEED_ADDR=1 ;;
    custom)
        case "$CUSTOM," in
            *,station,*)
                case "$CUSTOM," in
                    *,server,*) ;;
                    *) NEED_ADDR=1 ;;
                esac
                ;;
        esac
        ;;
esac
if [ "$NEED_ADDR" -eq 1 ] && [ -z "$SERVER_ADDR" ] && ! [ -t 0 ]; then
    die "station mode needs the Hub's address: run again with --server <name-or-IP>"
fi
}
# BEGIN words checked early
# A word of the command line is refused here, while the program that ran before can still be put back whole.
WORDS_CHECKED=""    # 1: the words are checked; the menu's choices are checked after the menu
[ -z "${MODE:-}" ] || { check_words; WORDS_CHECKED=1; }
# END words checked early
"$VENV/bin/python" -m compileall -q "$VENV/lib" >/dev/null || true
end_program_files
# BEGIN database driver
# A Hub on PostgreSQL keeps its settings in the database. Its driver is installed and its cluster runs before anything
# reads them: a plain uninstall leaves neither, and a rebuilt venv has no driver.
DB_MODE=$("$VENV/bin/python" -I -c 'from spoolwarden import datastore_mode as dm; print(dm.read_mode().mode)') || DB_MODE=""
# A held Hub whose database was not asked (D936) needs the driver too: the check-start below asks that database, and a
# cut install can have left the venv without it. Its cluster is not started.
HELD_UNASKED=0
if [ "$DB_MODE" = RECOVERY_REQUIRED ] && "$VENV/bin/python" -I -c 'import sys
from spoolwarden import datastore_mode as dm
sys.exit(not (dm.unasked_hold(dm.read_mode().record) and dm._enterprise_installed()))'; then HELD_UNASKED=1; fi
# D1106: with Enterprise on, a venv without the driver gets it before anything asks the database, whatever the mode
# record says or if there is none. Its cluster is not started.
NO_DRIVER=0
if "$VENV/bin/python" -I -c 'import sys
from spoolwarden import config, datastore_mode as dm
from spoolwarden.enterprise.store import datastore_probe
sys.exit(not (dm._enterprise_installed() and not config.files_say_enterprise_off() and datastore_probe.driver_missing()))'; then NO_DRIVER=1; fi
if [ "$DB_MODE" = ENTERPRISE_PG ] || [ "$HELD_UNASKED" = 1 ] || [ "$NO_DRIVER" = 1 ]; then
    "$VENV/bin/python" -I -c 'import subprocess, sys
from spoolwarden.apply import egress
down = egress.enterprise_downgrades()           # pins older than what the base install has: pip would downgrade
if down:
    sys.exit("pinned older than installed: " + ", ".join(f"{name} {have} (pinned {pin})" for name, have, pin in down))
sys.exit(subprocess.run(egress.enterprise_pip_command()).returncode)' \
        || die "the PostgreSQL driver could not be installed, and this Hub needs its database; the data is as it was. Run the install command again: $AGAIN"
fi
if [ "$DB_MODE" = ENTERPRISE_PG ]; then
    for d in "${PG_ETC:-/etc/postgresql}"/*/spoolwarden; do          # a remote database has no cluster here
        [ -f "$d/.fk-installed" ] || continue
        unit="postgresql@$(basename "$(dirname "$d")")-spoolwarden.service"
        systemctl enable --now "$unit" || die "the database did not start ($unit; see journalctl -u $unit); the data is as it was. Run the install command again: $AGAIN"
    done
fi
# END database driver
# BEGIN marks asked again
# The gate could not ask a database without the driver: with it in, a restore marked there stops the run before any step
# that could write or migrate that database (D1111). A database that cannot be asked is started and asked once more.
ask_marks='import sys
from spoolwarden import config, datastore_mode as dm
if dm._enterprise_installed() and not config.files_say_enterprise_off():
    from spoolwarden.enterprise.store.restore import situation
    trace = situation.database_trace()
    if trace == situation.UNKNOWN:
        sys.exit(3)
    if trace == "restore":
        raise SystemExit(f"{dm.REASONS[dm.RESTORE_INTERRUPTED]} {situation.advice()}")'
asked=0    # 0: nothing unfinished; 3: the database could not be asked
"$VENV/bin/python" -I -c "$ask_marks" || asked=$?
if [ "$asked" -eq 3 ]; then
    for d in "${PG_ETC:-/etc/postgresql}"/*/spoolwarden; do
        compgen -G "$d/.*-installed" >/dev/null || continue    # a cluster this program made
        unit="postgresql@$(basename "$(dirname "$d")")-spoolwarden.service"
        systemctl enable --now "$unit" || echo "warning: $unit did not start (see journalctl -u $unit)" >&2
    done
    asked=0
    "$VENV/bin/python" -I -c "$ask_marks" || asked=$?
fi
[ "$asked" -ne 3 ] || die "the database could not be asked whether a restore is unfinished, also after starting it, so no database step is run and the data is as it was. See journalctl -u 'postgresql@*-spoolwarden', then run the install command again: $AGAIN"
[ "$asked" -eq 0 ] \
    || die "a database restore is unfinished, or it could not be asked (the reason is above), so no database step is run and the data is as it was"
# END marks asked again
# A hold gone past above (D936) is ended here: the boot check that ends it runs once per boot, and it has run.
[ "$DB_MODE" != RECOVERY_REQUIRED ] || "$VENV/bin/spoolwarden" datastore check-start
# The database mode record first, before the first guarded write below (library adopt, firstrun,
# the restore and the update's steps); a refusal stops the run with its reason.
"$VENV/bin/spoolwarden" datastore establish || die "the database mode record is not in place (the reason and the command that clears it are above); the new program is installed, nothing else was changed"
for timer in ${HELD_TIMERS[@]+"${HELD_TIMERS[@]}"}; do
    systemctl start "$timer" || echo "warning: $timer did not start again (see journalctl -u $timer)"
done
HELD_TIMERS=()
if [ -n "$LEGACY_LIB" ]; then
    runuser -u "$SERVICE_USER" -- "$VENV/bin/filament-kit" library adopt "$LEGACY_LIB" || echo "warning: could not keep the earlier library (the reason is above); run: sudo spoolwarden library update"
fi
install -m 755 "$RES/backup.sh" "$OPT/backup.sh"
# The old name: a small wrapper that prints one note on standard error and runs `spoolwarden`.
install -m 755 "$RES/filament-kit-wrapper.sh" /usr/local/bin/filament-kit
# Units and the avahi file: `modules apply` installs them from here.
# Everything but the Piper voices (60-80 MB each; `modules apply` checks their hashes): kept across upgrades.
if [ -d "$OPT/resources" ]; then
    find "$OPT/resources" -mindepth 1 -maxdepth 1 ! -name voice -exec rm -rf {} +
fi
install -d -m 755 "$OPT/resources"
cp -R "$RES/systemd" "$RES/avahi" "$RES/remote" "$OPT/resources/"
# The language packs (languages.xml and the *.json packs): the wheel has no strings/ folder, so languages.py reads them
# from here. The release carries them in install/strings; a source checkout (RES is the script's own folder) has them
# at the top. A release without them installs none: the folder above an unpacked release is not looked at.
STRINGS_SRC=""
if [ -d "$RES/strings" ]; then STRINGS_SRC="$RES/strings"; elif [ "$RES" = "$HERE" ]; then STRINGS_SRC="$HERE/../strings"; fi
if [ -n "$STRINGS_SRC" ] && [ -f "$STRINGS_SRC/languages.xml" ]; then
    install -d -m 755 "$OPT/resources/strings"
    install -m 644 "$STRINGS_SRC/languages.xml" "$STRINGS_SRC"/*.json "$OPT/resources/strings/"
fi
# 0.4.0's setup job unit is gone (apply-run with it): an upgrade removes the file it left behind.
OLD_APPLY_UNIT="${SPOOLWARDEN_SYSTEMD_DIR:-${FK_SYSTEMD_DIR:-/etc/systemd/system}}/filament-kit-setup-apply.service"
if [ -e "$OLD_APPLY_UNIT" ]; then
    rm -f "$OLD_APPLY_UNIT"
    if [ "${SPOOLWARDEN_NO_SYSTEMD:-${FK_NO_SYSTEMD:-}}" != 1 ]; then systemctl daemon-reload || true; fi
fi
# Enterprise PostgreSQL: filament-kit-backup.service no longer loads the enterprise master key.
if [ -e "$OLD_BACKUP_KEY_DROPIN" ]; then
    rm -f "$OLD_BACKUP_KEY_DROPIN"
    rmdir "$(dirname "$OLD_BACKUP_KEY_DROPIN")" 2>/dev/null || true
    if [ "${SPOOLWARDEN_NO_SYSTEMD:-${FK_NO_SYSTEMD:-}}" != 1 ]; then systemctl daemon-reload || true; fi
fi
# The button panel's firmware (the whole image, the program image alone and its VERSION): the station reflashes a panel on another version.
# In a release tarball it is install/panel/, in a source checkout station/panel/firmware/.
if [ -d "$RES/panel" ]; then PANEL_FW_SRC="$RES/panel"; else PANEL_FW_SRC="$HERE/../station/panel/firmware"; fi
install -d -m 755 "$OPT/resources/panel"
install -m 644 "$PANEL_FW_SRC/intake-panel.bin" "$PANEL_FW_SRC/intake-panel-program.bin" "$PANEL_FW_SRC/VERSION" "$OPT/resources/panel/"
# The Printer Station's firmware (no settings in it: `spoolwarden reader setup` writes them over USB).
# In a release tarball it is install/reader/, in a source checkout reader/firmware/.
if [ -d "$RES/reader" ]; then READER_FW_SRC="$RES/reader"; else READER_FW_SRC="$HERE/../reader/firmware"; fi
install -d -m 755 "$OPT/resources/reader"
install -m 644 "$READER_FW_SRC/printer-station.bin" "$READER_FW_SRC/VERSION" "$OPT/resources/reader/"
# The signed OTA image, its manifest and the public key the readers verify it with, when the release has them:
# `modules apply` stages the first two for the Hub to serve, `reader setup` offers the key to a reader it flashes.
for f in firmware.bin manifest.json ota.pub; do
    if [ -f "$READER_FW_SRC/$f" ]; then install -m 644 "$READER_FW_SRC/$f" "$OPT/resources/reader/"; fi
done
if [ -f "$HERE/app/filament-kit.apk" ]; then
    install -d -m 755 "$OPT/app"
    install -m 644 "$HERE/app/filament-kit.apk" "$OPT/app/filament-kit.apk"
    if [ -f "$HERE/app/version.txt" ]; then
        install -m 644 "$HERE/app/version.txt" "$OPT/app/version.txt"
    fi
fi
chown -R root:root "$OPT"
chmod -R go-w "$OPT"
# Everything put down above is written out before the marker says it is there: one flush of the filesystems that hold it
# (`sync -f` also reports a full or failing disk). The marker is then written whole, under its name only when on the disk.
sync -f "$OPT" "$STATE" /usr/local/bin || die "the installed files could not be written out to the disk (is it full or failing? check df -h and journalctl -k); run the install command again: $AGAIN"
marker=$FK_MARKER
{ basename "$WHEEL"; echo "$PYVER"; } > "$marker.tmp"
sync "$marker.tmp" || die "the disk did not take the installed marker in $OPT (check df -h and journalctl -k); run the install command again: $AGAIN"
mv -f "$marker.tmp" "$marker"
rm -f "$OPT/installing-release"    # nothing is half in place any more
rm -f "$AUTHORITY_DIR/oldest-release"    # uninstall's answer for a Hub with no program: this one answers itself
sync "$OPT" || die "the disk did not take the installed marker in $OPT (check df -h and journalctl -k); run the install command again: $AGAIN"
[ -z "$LEGACY_LIB" ] || rm -rf "$LEGACY_LIB"    # the earlier copy goes only now that the adopted one is on the disk

# ---------- restore: the backup's modules and data instead of the questions below ----------
# A backup of a Hub on PostgreSQL goes onto a Hub with Enterprise set up: with `enterprise` in --modules the modules are
# installed first (section 5) and the restore follows.
RESTORE_SETUP=0
case ",${CUSTOM:-}," in
    *,enterprise,*) [ -z "${RESTORE:-}" ] || RESTORE_SETUP=1 ;;
esac
if [ -n "${KEY_FILE:-}" ]; then   # refused before the set-up: the import replaces the master key
    "$VENV/bin/python" -I -c 'import sys
from spoolwarden.enterprise.store.restore.command import check_key_file
sys.exit(check_key_file())' || die "--key-file is not accepted; no key was imported, and this run sets nothing up and restores nothing"
fi
if [ -n "${RESTORE:-}" ] && [ "$RESTORE_SETUP" -eq 0 ]; then
    if [ "$OLD_NAME" -eq 1 ]; then renamed_note; fi
    if [ -n "${PASSWORD_FILE:-}" ]; then
        request_phase restore "$RESTORE" "$PASSWORD_FILE" ${WITH_HOST_FILES:+--with-host-files}
    else
        request_phase restore "$RESTORE" ${WITH_HOST_FILES:+--with-host-files}
    fi
    exit 0
fi

# ---------- 4. install mode ----------
# First install at a terminal: ask. --mode: set it, on any install. Upgrade without --mode: no
# questions, the modules stay as they are (a config without modules is the server mode).
AI_INTAKE=""
# The first question: finish in the browser. Yes: the Hub with the usual choices and nothing more asked.
# An explicit flag (--mode, --modules, --set, --server, --restore) already says what to install: the flags win, nothing is asked.
if [ -z "$MODE" ] && [ -z "$CUSTOM" ] && [ -z "$SETS" ] && [ -z "$SERVER_ADDR" ] && [ "$FIRST_INSTALL" -eq 1 ] && [ -t 0 ]; then
    if [ "$GUIDED_DEFAULT" = y ]; then guided_hint="[Y/n]"; else guided_hint="[y/N]"; fi
    echo "  y: the Hub is installed with the usual choices; its page takes you through the rest."
    echo "  n: answer the questions here. Also the way to install only a Weigh Station."
    guided=""
    read -r -p "Finish setting up in your browser (Guided Setup)? $guided_hint " guided || true
    case "${guided:-$GUIDED_DEFAULT}" in
        [yY]*) GUIDED=1; MODE=server ;;
        [nN]*) ;;
        *) die "unknown choice '$guided'; run the install command again: $AGAIN" ;;
    esac
fi
if [ -z "$MODE" ] && [ "$FIRST_INSTALL" -eq 1 ] && [ -t 0 ]; then
    ASKED="features"
    say "Install mode"
    echo "  server      Hub with the built-in inventory, printers, presets and backup (AI label reading and library on request)"
    echo "  station     only the USB scale and NFC reader, for a Hub on another machine"
    echo "  all-in-one  server and station on this machine"
    echo "  custom      choose each feature"
    choice=""
    read -r -p "Install mode: 1) server 2) station 3) all-in-one 4) custom [1] " choice || true
    case "${choice:-1}" in
        1 | server) MODE=server ;;
        2 | station) MODE=station ;;
        3 | all-in-one) MODE=all-in-one ;;
        4 | custom) MODE=custom ;;
        *) die "unknown choice '$choice'; run the install command again: $AGAIN" ;;
    esac
    if [ "$MODE" = custom ]; then
        # the same checklist as `spoolwarden config` -> Modules (cursor keys and Space; drawn on /dev/tty, as
        # stdout is captured here; the numbered list without a usable terminal); prompts on the terminal, the
        # choice on stdout
        # First line: the modules, comma separated. Then one `set <key>=<value>` per setting the menu asked for.
        MENU_OUT=$("$VENV/bin/filament-kit" modules menu --raw) || die "no features chosen; run the install command again: $AGAIN"
        CUSTOM=",$(printf '%s
' "$MENU_OUT" | head -n 1)"
        SETS=$(printf '%s
' "$MENU_OUT" | tail -n +2)
        # the server's address for a station without a server is the one setting the installer itself uses below
        MENU_ADDR=$(printf '%s
' "$SETS" | sed -n 's/^set station\.allow=//p' | head -n 1)
        [ -z "$SERVER_ADDR" ] && SERVER_ADDR="$MENU_ADDR"
    elif [ "$MODE" != station ]; then
        # AI is optional (off unless chosen here or later in `spoolwarden config`); spools are added by hand without it
        yn=""
        read -r -p "Read spool labels from photos with Claude (ai_intake; needs an Anthropic API key)? [y/N] " yn || true
        case "$yn" in
            [yY]*) AI_INTAKE=1 ;;
        esac
    fi
fi
[ -n "${WORDS_CHECKED:-}" ] || check_words
if [ "$NEED_ADDR" -eq 1 ] && [ -z "$SERVER_ADDR" ]; then
    while :; do
        SERVER_ADDR=""
        read -r -p "Server address (name or IP): " SERVER_ADDR || true
        if bad_addr "$SERVER_ADDR"; then
            echo "Give one name or address, e.g. kit.example.lan or 192.0.2.10."
        else
            break
        fi
    done
fi
[ "$NEED_ADDR" -eq 1 ] || SERVER_ADDR=""  # the address only matters for a station without a local server
if [ -z "$MODE" ] && [ "$FIRST_INSTALL" -eq 1 ]; then
    MODE=server  # non-interactive first install
fi
# ---------- the port: first install only; an update never moves a Hub ----------
# python prints "<kind> <port>": kind free (443 and no question), taken, unsure (the test could not tell: ask) or remote
# (Remote access's nginx owns 443). A python that fails leaves the port unwritten: the code's 8710.
pick_port() {          # $1 name ("Hub", "Weigh Station"), $2 kind, $3 offered port; prints the port to use
    local who="$1" kind="$2" offered="$3" typed out
    if [ -t 0 ] && [ "$GUIDED" -ne 1 ]; then
        if [ "$kind" = unsure ]; then
            echo "Port ${DEFAULT_HUB_PORT:-443} could not be checked on this machine." >&2
        else
            echo "Port ${DEFAULT_HUB_PORT:-443} is already in use on this machine.$([ "$kind" = remote ] && echo ' Remote access uses it for the public address.')" >&2
        fi
        while :; do
            typed=""
            read -r -p "Port for the $who [$offered]: " typed || true
            if [ -z "$typed" ]; then echo "$offered"; return; fi
            if out=$("$VENV/bin/python" -I -m spoolwarden.hubport check "$typed" 2>&1); then echo "$out"; return; fi
            echo "$out" >&2
        done
    fi
    if [ "$kind" = taken ]; then
        echo "Port ${DEFAULT_HUB_PORT:-443} is in use on this machine, so the $who uses port $offered." >&2
    elif [ "$kind" = remote ]; then
        echo "Remote access uses port ${DEFAULT_HUB_PORT:-443}, so the $who uses port $offered." >&2
    else
        echo "Port ${DEFAULT_HUB_PORT:-443} could not be checked on this machine, so the $who uses port $offered." >&2
    fi
    echo "$offered"
}
HUB_HERE=0; STATION_HERE=0; REMOTE_CHOSEN=0
case "$MODE" in server | all-in-one) HUB_HERE=1 ;; esac
case "$MODE" in station | all-in-one) STATION_HERE=1 ;; esac
case "$MODE:$CUSTOM," in custom:*,server,*) HUB_HERE=1 ;; esac
case "$MODE:$CUSTOM," in custom:*,station,*) STATION_HERE=1 ;; esac
case "$MODE:$CUSTOM," in custom:*,remote,*) REMOTE_CHOSEN=1 ;; esac
if [ "$FIRST_INSTALL" -eq 1 ] && [ "$HUB_HERE" -eq 1 ]; then
    offer=$("$VENV/bin/python" -I -m spoolwarden.hubport offer "$([ "$REMOTE_CHOSEN" -eq 1 ] && echo remote || echo plain)" 2>/dev/null) || offer=""
    if [ -n "$offer" ]; then
        if [ "${offer%% *}" = free ]; then HUB_PORT="${offer##* }"; else HUB_PORT=$(pick_port Hub "${offer%% *}" "${offer##* }"); fi
    fi
fi
if [ "$FIRST_INSTALL" -eq 1 ] && [ "$STATION_HERE" -eq 1 ]; then
    offer=$("$VENV/bin/python" -I -m spoolwarden.hubport station-offer "$([ "$HUB_HERE" -eq 1 ] && echo hub || echo alone)" 2>/dev/null) || offer=""
    case "${offer%% *}" in
        "") ;;
        free | beside) STATION_PORT="${offer##* }" ;;
        *) STATION_PORT=$(pick_port "Weigh Station" "${offer%% *}" "${offer##* }") ;;
    esac
fi
if [ -n "$MODE" ]; then
    # Only the modules and the station link change; on a first install there is no
    # server_name yet, so `modules apply` asks the first-run questions.
    FK_MODE="$MODE" FK_MODULES="$CUSTOM" FK_AI="$AI_INTAKE" FK_SETS="$SETS" FK_SERVER="$SERVER_ADDR" FK_HUB_PORT="$HUB_PORT" FK_STATION_PORT="$STATION_PORT" FK_LOCAL_STATION_URL="$LOCAL_STATION_URL" SW_AGAIN="$AGAIN" FK_NO_SYSTEMD=1 SPOOLWARDEN_NO_SYSTEMD=1 "$VENV/bin/python" -I -c '
import os, sys
from spoolwarden import config, modules
config.editing().acquire()     # held until this script ends: no other save between the read and the write
try:
    cfg = config.load_raw()     # config.xml, else config.json; no defaults merged in
except OSError as e:     # the settings are in PostgreSQL and the database did not give them
    from spoolwarden.apply import executor
    failed = executor.database_failed(e)
    sys.exit(f"error: {failed}\nfix: {failed.fix}")
mode = os.environ["FK_MODE"]
if mode == "custom":
    try:
        chosen, notes = modules.close_selection(os.environ["FK_MODULES"].split(","))
    except modules.ModuleError as e:
        names = ", ".join(modules.MODULES)
        sys.exit(f"error: {e}\nfix: use feature names from: {names}")
    for note in notes:
        print(note)
    on = set(chosen)
    before = dict(cfg)
    cfg["modules"] = modules.module_map(on, cfg)
    try:
        modules.choose_inventory(cfg, on, before)       # a Hub with no inventory chosen gets the built-in one; Spoolman settings refuse
    except modules.ModuleError as e:
        sys.exit(f"error: {e}")
    if {"station", "server"} <= on:
        # station and server on one machine: as all-in-one, the server reads the local station
        st = cfg.setdefault("station", {})
        st["allow"] = ["127.0.0.1"]
        st["url"] = os.environ.get("FK_LOCAL_STATION_URL", "http://127.0.0.1:5003")
    for line in os.environ.get("FK_SETS", "").splitlines():
        if line.startswith("set ") and "=" in line:
            key, value = line[4:].split("=", 1)
            bad = modules.check_setting(key, value)
            if bad:
                sys.exit(f"error: {key}: {bad}")
            modules.set_setting(cfg, key, value)
    if "web" in on:
        cfg.setdefault("web", {}).setdefault("lan", list(config.DEFAULTS["web"]["lan"]))
else:
    cfg = modules.set_mode(cfg, mode)
    if os.environ.get("FK_AI"):
        cfg["modules"]["ai_intake"] = True  # the first install question
if os.environ["FK_SERVER"]:
    cfg.setdefault("station", {})["allow"] = [os.environ["FK_SERVER"]]
if os.environ.get("FK_HUB_PORT"):
    cfg["port"] = int(os.environ["FK_HUB_PORT"])      # a first install only: the file then holds the port
if os.environ.get("FK_STATION_PORT"):
    cfg.setdefault("station", {})["port"] = int(os.environ["FK_STATION_PORT"])
try:
    modules.validate(cfg)
except modules.ModuleError as e:
    again = os.environ["SW_AGAIN"]
    sys.exit(f"error: {e}\nfix: choose again by running the install command again: {again}")
config.save(cfg)
print("Install mode: " + mode)
'
    for cf in config.xml config.json; do
        [ -e "$SAVED_DIR/$cf" ] || continue
        chown root:"$SERVICE_USER" "$SAVED_DIR/$cf"
        chmod 640 "$SAVED_DIR/$cf"
    done
fi
# the first-run file: the Getting started panel shows on a new Hub, with the steps asked here marked
if [ "$FIRST_INSTALL" -eq 1 ] && [ "$HUB_HERE" -eq 1 ]; then
    # shellcheck disable=SC2086
    "$VENV/bin/python" -I -m spoolwarden.firstrun new $ASKED || echo "note: the Getting started list could not be prepared (the reason is above)"
fi
# Guided Setup: modules apply asks nothing and ends with the address and the setup code
if [ "$GUIDED" -eq 1 ]; then export FK_GUIDED=1; fi

if [ "$OLD_NAME" -eq 1 ]; then renamed_note; fi
# Enterprise recommended minimum (non-fatal advisory): 2 GB RAM and 2 GB free disk.
case "$MODE:$CUSTOM," in
    custom:*,enterprise,*)
        mem_kb=$(awk '/^MemTotal:/ {print $2; exit}' /proc/meminfo 2>/dev/null || echo 0)
        avail_kb=$(df -Pk /var/lib 2>/dev/null | awk 'NR==2 {print $4}' || echo 0)
        if [ "${mem_kb:-0}" -gt 0 ] && [ "$mem_kb" -lt "$ENTERPRISE_MIN_MEM_KB" ]; then
            echo "note: Enterprise recommends at least 2 GB of RAM (detected ~$((mem_kb / 1024)) MB)."
        fi
        if [ "${avail_kb:-0}" -gt 0 ] && [ "$avail_kb" -lt "$ENTERPRISE_MIN_DISK_KB" ]; then
            echo "note: Enterprise recommends at least 2 GB of free disk under /var/lib (detected ~$((avail_kb / 1024)) MB)."
        fi
        ;;
esac
# ---------- 5. the modules ----------
# (with the station on, `modules apply` also installs Piper, the [station-tts] extra, and its voice;
# with enterprise on, `modules apply` provisions PostgreSQL, migrates, imports events, and installs drop-ins)
[ "$MIGRATE" -ne 3 ] || migrate_finish
if (( RESTORE_SETUP )); then
    request_phase enterprise
    [ -z "${KEY_FILE:-}" ] || request_phase key-import "$KEY_FILE"
    if [ -n "${PASSWORD_FILE:-}" ]; then
        request_phase restore "$RESTORE" "$PASSWORD_FILE" ${WITH_HOST_FILES:+--with-host-files}
    else
        request_phase restore "$RESTORE" ${WITH_HOST_FILES:+--with-host-files}
    fi
    exit 0
fi
if (( GUIDED )); then request_phase guided; else request_phase modules; fi
