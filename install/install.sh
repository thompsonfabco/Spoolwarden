#!/usr/bin/env bash
# Spoolwarden installer for Ubuntu 24.04 or newer.
# Run as root: sudo ./install.sh [--mode MODE | --modules a,b,c [--set KEY=VALUE]...] [--server NAME-OR-IP]
#                                [--restore BACKUP.zip|.enc] [--password-file FILE]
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
usage() { echo "usage: sudo ./install.sh [--mode server|station|all-in-one | --modules a,b,c [--set KEY=VALUE]...] [--server NAME-OR-IP] [--restore BACKUP.zip|.enc [--password-file FILE]]" >&2; echo "       sudo ./install.sh --migrate [--import-anyway] [--trust-cert SHA256] [--repoint-printers]" >&2; exit 2; }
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

# ---- the update-time migration (plan 2.7): the refusal comes first, then the pieces of `--migrate` ----
SELF_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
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
pf_check() {               # the preflight of plan 2.7 step 1 (after the program install: without the version check)
    python3 -I "$MIGRATE_PREFLIGHT" check --etc "$SAVED_ETC" --state "$STATE_DIR" --opt "$OPT_DIR" --lib "$LIB_DIR" "$@" ${MIGRATE_FLAGS[@]+"${MIGRATE_FLAGS[@]}"}
}
migrate_phase() { printf '%s\n' "$1" > "$SELF_DIR/.phase"; }   # the last step the run started; read by the failure rule
AUTHORITY_DIR=/etc/filament-kit-authority                  # the database mode record's folder (root-owned 0755)
TL_FD=""                                                   # the transition lock's descriptor once this run holds it
# The transition lock (DB-01-T02 A12-12): this run holds it while it replaces the program, without waiting. The updater
# hands its own down (descriptor + variable); it is checked to be the lock file and taken again on that same open file.
# Only the named root children get the variable (`modules apply`, `update-migrate run`); service-account children
# get the descriptor closed (`{TL_FD}>&-`). A record that says MIGRATING refuses the run while Enterprise is installed
# (a migration has the Hub); without Enterprise it is a leftover, which `datastore establish` refuses with its `clear`.
take_transition_lock() {
    local lock="$AUTHORITY_DIR/transition.lock" fd="${SPOOLWARDEN_TRANSITION_LOCK_FD:-}"
    unset SPOOLWARDEN_TRANSITION_LOCK_FD
    if [ -e "$ETC/enterprise/database.xml" ] && grep -qs '<mode>MIGRATING</mode>' "$AUTHORITY_DIR/datastore-mode.xml"; then
        die "a database migration has this Hub (the mode record says MIGRATING); nothing was changed"
    fi
    if [ -n "$fd" ] && [ -e "/proc/$$/fd/$fd" ] && [ -f "$lock" ] \
        && [ "$(stat -L -c %d:%i "/proc/$$/fd/$fd")" = "$(stat -c %d:%i "$lock")" ] && flock -n "$fd"; then
        TL_FD=$fd                                          # handed down by the updater
        return 0
    fi
    [ -d "$AUTHORITY_DIR" ] || install -d -o root -g root -m 755 "$AUTHORITY_DIR"
    ( umask 077 && : >> "$lock" ) || die "the transition lock could not be made: $lock"
    exec {TL_FD}>>"$lock"
    flock -n "$TL_FD" || die "a database migration holds the transition lock ($lock); nothing was changed"
}

# `--migrate` only, before phase 4 and before anything of the 0.7.x program is touched: download the program wheel and
# everything `install_program` installs with it (the same extras, the same Enterprise-lock pins, the second wheel of a
# two-wheel release) into a scratch folder, with a pip of a scratch venv. With the package index out of reach pip fails
# here and the run ends as "nothing was changed" (the units it stopped are started again) instead of after the program
# was replaced. The folder is removed on a pass, a failure and a kill.
migrate_pip_probe() {
    local probe py
    probe=$(mktemp -d "$OPT_DIR/.probe.XXXXXX") || die "no scratch folder could be made; nothing was changed"
    trap 'rm -rf "$probe"' EXIT
    trap 'exit 143' TERM HUP INT
    program_pins python3 "$probe/pins" || : > "$probe/pins"         # no pins: install_program says so and goes on
    py="$probe/venv/bin/python"
    python3 -m venv "$probe/venv" || die "no scratch venv could be made; nothing was changed"
    "$py" -m pip download -q -d "$probe/files" -c "$probe/pins" "${WHEEL}[station,web]" ${STUB_WHEEL:+"$STUB_WHEEL"} ||
        die "pip could not download the program and its packages from the package index (is the network up?); nothing was changed"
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
    case "$last" in "$MIGRATE_OK"*) exit 0 ;; esac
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
    bash "${BASH_SOURCE[0]}" --migrate-steps ${MIGRATE_FLAGS[@]+"${MIGRATE_FLAGS[@]}"} > "$fifo" 2>&1 &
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

# `--migrate-steps` after the program install (steps 5 to 7): checks again, capture, stage, cutover, apply, report.
migrate_finish() {
    migrate_phase 5
    say "Checking again before the switch"
    pf_check --after-install || die "the update was refused after the program install"
    say "Reading the inventory and switching to the built-in one"
    SPOOLWARDEN_TRANSITION_LOCK_FD=$TL_FD "$HUB_CLI" update-migrate run ${MIGRATE_FLAGS[@]+"${MIGRATE_FLAGS[@]}"} || exit 1
    migrate_phase 6
    say "Finishing the switch"
    SPOOLWARDEN_TRANSITION_LOCK_FD=$TL_FD "$HUB_CLI" modules apply || exit 1
    "$HUB_CLI" update-migrate finish || echo "note: the updater's rollback state could not be cleared"
    exit 0
}

MODE=""
CUSTOM=""
CUSTOM_SET=0
SETS=""
SERVER_ADDR=""
RESTORE=""
PASSWORD_FILE=""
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
elif [ -n "$MODE$CUSTOM$SERVER_ADDR$RESTORE$PASSWORD_FILE" ] || [ "$CUSTOM_SET" -eq 1 ]; then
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
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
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

# ---------- 0. checks ----------
[ "$(id -u)" -eq 0 ] || die "run as root: sudo ./install.sh"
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
[ "$MIGRATE" -ne 3 ] || migrate_before_install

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
# It carries the system Python version, so a distro Python upgrade rebuilds the venv.
PYVER=$(python3 --version 2>&1)
FK_MARKER="$OPT/.fk-installed"
OLD_NAME=0                 # asked before the new command is installed below
if from_old_name /usr/local/bin; then OLD_NAME=1; fi
say "Installing Spoolwarden ($(basename "$WHEEL"))"
mkdir -p "$OPT"
[ "$MIGRATE" -ne 3 ] || migrate_pip_probe                  # before phase 4 and before the old venv or marker is touched
# Earlier versions bundled the spec library inside the program. Keep a copy of it before the venv is replaced and
# hand it to the new program below, so an upgrade keeps its library (and its profiles do not change).
take_transition_lock                                       # held from here until this run ends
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
if [ ! -f "$FK_MARKER" ] || ! grep -qxF "$PYVER" "$FK_MARKER"; then
    rm -rf "$VENV"
fi
rm -f "$FK_MARKER"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install -q --upgrade pip
install_program
"$VENV/bin/python" -m compileall -q "$VENV/lib" >/dev/null || true
# The database mode record first (DB-01-T02 A12-8), before the first guarded write below (library adopt, firstrun,
# the restore and the update's steps); a refusal stops the run with its reason.
install -m 755 "$RES/spoolwarden-cli.sh" /usr/local/bin/spoolwarden     # first: a refusal below names its commands
"$VENV/bin/filament-kit" datastore establish {TL_FD}>&- || die "the database mode record is not in place (the reason and the command that clears it are above); the new program is installed, nothing else was changed"
if [ -n "$LEGACY_LIB" ]; then
    runuser -u "$SERVICE_USER" -- "$VENV/bin/filament-kit" library adopt "$LEGACY_LIB" {TL_FD}>&- || echo "warning: could not keep the earlier library (the reason is above); run: sudo spoolwarden library update"
    rm -rf "$LEGACY_LIB"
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
{ basename "$WHEEL"; echo "$PYVER"; } > "$FK_MARKER"

# ---------- restore: the backup's modules and data instead of the questions below ----------
if [ -n "${RESTORE:-}" ]; then
    if [ "$OLD_NAME" -eq 1 ]; then renamed_note; fi
    exec {TL_FD}>&-                                         # the restore is not a named child: it takes what it needs
    if [ -n "${PASSWORD_FILE:-}" ]; then
        exec /usr/local/bin/spoolwarden restore --yes --password-file "$PASSWORD_FILE" "$RESTORE"
    fi
    exec /usr/local/bin/spoolwarden restore --yes "$RESTORE"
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
# A custom list is closed first (what the chosen modules need goes on too), so the checks below see
# the real set: --modules station,printers has a server and needs no address.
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
if [ "$NEED_ADDR" -eq 1 ] && [ -z "$SERVER_ADDR" ]; then
    [ -t 0 ] || die "station mode needs the Hub's address: run again with --server <name-or-IP>"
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
    FK_MODE="$MODE" FK_MODULES="$CUSTOM" FK_AI="$AI_INTAKE" FK_SETS="$SETS" FK_SERVER="$SERVER_ADDR" FK_HUB_PORT="$HUB_PORT" FK_STATION_PORT="$STATION_PORT" FK_LOCAL_STATION_URL="$LOCAL_STATION_URL" FK_NO_SYSTEMD=1 SPOOLWARDEN_NO_SYSTEMD=1 "$VENV/bin/python" -I -c '
import os, sys
from spoolwarden import config, modules
cfg = config.load_raw()     # config.xml, else config.json; no defaults merged in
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
    sys.exit(f"error: {e}\nfix: choose again by running the install command again: curl -fsSLO https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh")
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
    "$VENV/bin/python" -I -m spoolwarden.firstrun new $ASKED {TL_FD}>&- || echo "note: the Getting started list could not be prepared (the reason is above)"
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
export SPOOLWARDEN_TRANSITION_LOCK_FD=$TL_FD                # `modules apply` is a named child: it acts under this lock
exec /usr/local/bin/spoolwarden modules apply
