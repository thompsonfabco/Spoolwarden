#!/usr/bin/env bash
# Installed as /usr/local/bin/spoolwarden (the old name, /usr/local/bin/filament-kit, is filament-kit-wrapper.sh).
# Settings and the certificate live in /etc/filament-kit (root-owned), so
# `config` and `cert` run as root; so does `modules`, which installs and starts
# services, `update`, which installs a new release, `uninstall`, which runs the kept release's
# uninstall.sh, `station` (the station PC: its pairing files in /etc/filament-kit-station), and `setup-code`,
# which shows or replaces the setup page's code in /etc/filament-kit, and `backup` and `restore`, which read and write
# everything the kit keeps.
# Everything else touches
# the service's state in /var/lib/filament-kit and runs as the filament-kit
# user, so the files it writes stay readable by the service.
set -euo pipefail

BIN=/opt/filament-kit/venv/bin/filament-kit
STATION_DIR=/etc/filament-kit-station
ENTERPRISE_DIR=${STATION_DIR%-station}/enterprise     # in the Hub's settings folder, beside the station's
KIT_OPT=/opt/filament-kit
MODE_RECORD=/etc/spoolwarden-authority/datastore-mode.xml

# install.sh removes this marker before it replaces the program and writes it once that is done, so no marker means
# an install stopped halfway, unless one is running now. This only says what to do: repairing is a root action, and
# reading `status` must not start one. The program may still work (`update --rollback` needs it), so it runs on if it can.
kit_installing() {
    systemctl is-active -q filament-kit-update.service filament-kit-setup-job@update.service \
        filament-kit-setup-job@rollback.service filament-kit-setup-job@apply.service 2>/dev/null && return 0
    pgrep -f '(^|/)install\.sh' >/dev/null 2>&1
}
MARKER="$KIT_OPT/.fk-installed"
# An install that was cut left the program that ran before whole beside the new one: `update` puts it back first, which
# needs no network (D1119).
KEPT="$KIT_OPT/program-before"
word=""    # the command: the first word that is no switch and no value of --color
for word in "$@"; do
    case "$word" in -* | auto | always | never) ;; *) break ;; esac
done
if [ "$word" = update ] && [[ " $* " != *" --check "* ]] && [ "$(id -u)" = 0 ] && [ -f "$KEPT.marker" ] && ! kit_installing; then
    if [ -f "$MARKER" ]; then    # the new program is whole: the copy is of no use any more
        rm -f "$KEPT.marker" && rm -rf "$KEPT" "$KEPT.files" "$KEPT.files.old"
    else
        trap '' TERM HUP INT    # a stop here would leave no program
        if [ -d "$KEPT" ]; then rm -rf "$KIT_OPT/venv" && mv "$KEPT" "$KIT_OPT/venv"; fi
        if [ -d "$KEPT.files" ]; then    # the removal script and the release, as they were
            rm -f "$KIT_OPT/uninstall.sh" "$KIT_OPT/uninstall.sh.sha256" && cp -pR "$KEPT.files/." "$KIT_OPT/" \
                && rm -rf "$KEPT.files.old" && mv "$KEPT.files" "$KEPT.files.old" && rm -rf "$KEPT.files.old"
        fi
        mv -f "$KEPT.marker" "$MARKER" && rm -f "$KIT_OPT/installing-release" && sync "$KIT_OPT"
        trap - TERM HUP INT
        echo "the last install or update was cut: the program that ran before it is back" >&2
        # restarted, not only started: a running one goes on with the files it started from; one that is off stays off
        for unit in "${KIT_OPT##*/}.service" "${KIT_OPT##*/}-inventory.service"; do
            verb=try-restart
            ! systemctl is-enabled --quiet "$unit" 2>/dev/null || verb=restart
            systemctl "$verb" "$unit" || echo "warning: $unit did not restart; run the install command again" >&2
        done
    fi
fi
if [ -d "$KIT_OPT" ] && [ ! -f "$MARKER" ] && ! kit_installing; then
    repair='curl -fsSLO https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh'
    # the state as the program reads it: the kit's own Python, through statexml.read as updates.py does, so a
    # state.json that an older release changed wins; the state.json of an earlier release when that cannot
    earlier=""; xml_read=0
    if [ -f "$KIT_OPT/releases/state.xml" ] && [ -x "$KIT_OPT/venv/bin/python" ]; then
        if earlier=$("$KIT_OPT/venv/bin/python" -I -c '
import sys
from pathlib import Path
from spoolwarden.profiles import statexml
p = (statexml.read(Path(sys.argv[1]), mode=0o644, state_owned=False) or {}).get("previous")
print(p if isinstance(p, str) else "")
' "$KIT_OPT/releases/state.json" 2>/dev/null); then
            xml_read=1
        else
            earlier=""
        fi
    fi
    if [ "$xml_read" = 0 ]; then
        earlier=$(sed -n 's/.*"previous": *"\([0-9][0-9.]*\)".*/\1/p' "$KIT_OPT/releases/state.json" 2>/dev/null) || earlier=""
    fi
    # the release that is half in place (install.sh writes it down and removes it once whole) goes before the earlier one
    half=$(cat "$KIT_OPT/installing-release" 2>/dev/null) || half=""
    case "$half" in *[!0-9.]*) half="" ;; esac
    earlier=${half:-$earlier}
    case "$earlier" in *[!0-9.]*) earlier="" ;; esac
    how="run"
    case "$earlier" in
        "") ;;
        # a last part of 90 or higher is a build from unstable, never published: only its own folder installs it
        *.*.9[0-9]) how="run the installer again from the folder it was unpacked in"; repair="sudo ./install.sh" ;;
        *) repair="$repair --version $earlier" ;;
    esac
    [ ! -f "$KEPT.marker" ] || { how="run"; repair="sudo spoolwarden update"; }    # no download: the copy is put back
    printf 'error: the last install or update stopped halfway. To repair it, %s:\n  %s\n' "$how" "$repair" >&2
    if [ ! -x "$BIN" ]; then
        exit 1
    fi
fi

# An Ubuntu upgrade changes the system Python's number: the program lies under the old one and no command can start.
# `uninstall` is a script of its own and still runs.
now=$(readlink -f "$KIT_OPT/venv/bin/python" 2>/dev/null) || now=""
now=${now##*/}
case "$now:$*" in
    *uninstall*) ;;
    python3.[0-9]*)
        if [ -d "$KIT_OPT/venv/lib" ] && [ ! -d "$KIT_OPT/venv/lib/$now" ]; then
            echo "Ubuntu was upgraded and the program needs to be set up again. Run the installer once more; your data stays." >&2
            exit 1
        fi ;;
esac

# The switches every command takes (`--plain`, `--no-progress`, `--json`, `--quiet`, `-q`, `--color <when>`) may stand
# before the command, as in `sudo spoolwarden --plain backup create`: they are set aside here, so the route below is
# chosen on the command itself, and they go on to the program in front of it.
SWITCHES=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --plain | --no-progress | --json | --quiet | -q | --color=*) SWITCHES+=("$1"); shift ;;
        --color) SWITCHES+=("$1"); shift; if [ "$#" -gt 0 ]; then SWITCHES+=("$1"); shift; fi ;;
        *) break ;;
    esac
done
run_as_root() { exec "$BIN" ${SWITCHES[@]+"${SWITCHES[@]}"} "$@"; }
# A program put back from an earlier release (0.8.2) has no cli_credentials: it runs as that release ran it.
has_credentials() {
    local package
    for package in "$KIT_OPT"/venv/lib/python*/site-packages/spoolwarden; do
        [ ! -d "$package" ] || [ -e "$package/cli_credentials.py" ] || return 1
    done
}
# The service user is not a member of `spoolwarden-db` (the Enterprise database socket folder's group; only the service
# units are given it), so a command that opens the Enterprise database as the user is given the group for that one call.
# `-G` replaces the user's supplementary groups, so they are listed again (once each) with `spoolwarden-db` added.
# With the Enterprise database on (ENTERPRISE_PG, or LEGACY_SPLIT before the move) the command also needs the keys
# systemd hands the Hub's unit (the master key, the certificates or
# password files of a remote server): spoolwarden.cli_credentials gives this one call those, and then starts runuser.
run_as_user() {
    local svc=filament-kit groups=() have g seen=" "
    if getent group spoolwarden-db > /dev/null 2>&1; then
        have=$(id -Gn "$svc" 2> /dev/null) || have=""
        for g in ${have:-$svc} spoolwarden-db; do
            case "$seen" in *" $g "*) continue ;; esac
            seen+="$g "
            groups+=(-G "$g")
        done
        groups=(-g "$svc" "${groups[@]}")
    fi
    if grep -qsE '<mode>(ENTERPRISE_PG|LEGACY_SPLIT)</mode>' "$MODE_RECORD" && has_credentials; then
        exec "$KIT_OPT/venv/bin/python" -I -m spoolwarden.cli_credentials "$svc" -- \
            runuser -u "$svc" ${groups[@]+"${groups[@]}"} -- "$BIN" ${SWITCHES[@]+"${SWITCHES[@]}"} "$@"
    fi
    exec runuser -u "$svc" ${groups[@]+"${groups[@]}"} -- "$BIN" ${SWITCHES[@]+"${SWITCHES[@]}"} "$@"
}

case "${1:-}" in
    config | cert | certificate | modules | features | remote | update | uninstall | station | weigh-station \
        | setup-code | logs)
        run_as_root "$@"
        ;;
    enterprise)
        run_as_root "$@"
        ;;
esac
# Let the CLI validate a supplied port as the original caller. Reading the port stays unprivileged.
if [ "${1:-}" = port ]; then
    for arg in "${@:2}"; do
        case "$arg" in
            -y | --yes | -h | --help | --) ;;
            *) run_as_root "$@" ;;
        esac
    done
fi
# `spoolman address` saves the Hub's settings and applies them; `spoolman fields` runs as the user below.
if [ "${1:-}" = spoolman ] && [ "${2:-}" = address ] && [ -n "${3:-}" ]; then
    run_as_root "$@"
fi
# `catalog token` writes the root-owned token file; `catalog status`, `update`, `rollback`, `add` and `adopt` run as the user.
if [ "${1:-}" = catalog ] && [ "${2:-}" = token ]; then
    run_as_root "$@"
fi
# `backup` and `restore` read and write everything the kit keeps, its root-owned files too.
case "${1:-}" in
    backup | restore) run_as_root "$@" ;;
esac
# `undo`, `export`, `import` and `report` refuse unless run as root (they reach what the service user cannot), so
# they run as root; `activity` and `usage` only read and run as the user below.
case "${1:-}" in
    undo | export | import | report) run_as_root "$@" ;;
esac
# `web passphrase` writes the root-owned passphrase file (and refuses unless root); `web status` reads as the user.
if [ "${1:-}" = web ] && [ "${2:-}" = passphrase ]; then
    run_as_root "$@"
fi
# `reader token` / `reader revoke` write the reader token file (handed to the service user) and refuse unless root;
# `reader setup` makes a token the same way and writes or flashes the reader's secrets.h for the caller;
# `reader tokens` only reads and runs as the user below.
if [ "${1:-}" = reader ] && { [ "${2:-}" = token ] || [ "${2:-}" = revoke ] || [ "${2:-}" = setup ]; }; then
    run_as_root "$@"
fi
# `local-intake install` / `remove` install or remove the local reader's service, `token` writes its root-owned token
# file, `update` upgrades the reader's program and `plan` saves what an install needs in the root-owned store for the
# setup page; `status` and `test` only read and run as the user below.
if [ "${1:-}" = local-intake ] && { [ "${2:-}" = install ] || [ "${2:-}" = remove ] || [ "${2:-}" = token ] \
        || [ "${2:-}" = plan ] || [ "${2:-}" = share-corrections ] || [ "${2:-}" = update ]; }; then
    run_as_root "$@"
fi
# `locations add`, `edit`, `move`, `remove`, `default-overflow` and `sealed` write the list (storage.xml in the
# root-owned folder) and rename spools; `locations` and `locations list` only read and run as the user below.
if [ "${1:-}" = locations ]; then
    case "${2:-}" in
        add | edit | move | remove | default-overflow | sealed) run_as_root "$@" ;;
    esac
fi
# `update-migrate` (run by install.sh), `klipper-compat` (the console's pending request) and `datastore` (the database
# mode record, which only root writes and checks) are root's.
case "${1:-}" in
    update-migrate | klipper-compat | datastore) run_as_root "$@" ;;
esac
# `inventory import` and `old-data remove` write the root-owned request and the old data's archive, and `api-clients
# add`, `remove` and `role` write the root-owned client list; `klipper-jobs go-on|seen` are root's; the other `inventory` commands read as the user below.
if [ "${1:-}" = inventory ]; then
    case "${2:-}" in
        import) run_as_root "$@" ;;
        end-save) run_as_root "$@" ;;
        klipper-jobs) [ -n "${3:-}" ] && run_as_root "$@" ;;
        old-data) [ "${3:-}" = remove ] && run_as_root "$@" ;;
        api-clients)
            case "${3:-}" in
                add | remove | role) run_as_root "$@" ;;
            esac
            ;;
    esac
fi
# `alerts set`, `test` and `rules` refuse unless root; `alerts` and `alerts list` read as the user below.
if [ "${1:-}" = alerts ]; then
    case "${2:-}" in
        set | test | rules) run_as_root "$@" ;;
    esac
fi
# `demo on` and `off` (and `demo start`) refuse unless root; `demo status` reads as the user.
if [ "${1:-}" = demo ]; then
    case "${2:-}" in
        on | off) run_as_root "$@" ;;
    esac
fi
# `demo start` fills an empty Hub; `print-management` keeps `status` for the user and runs its other commands as root;
# `tag-reader new-token`, `revoke` and `flash` are `reader token`, `revoke` and `setup` under their other name.
if [ "${1:-}" = demo ] && [ "${2:-}" = start ]; then
    run_as_root "$@"
fi
if [ "${1:-}" = print-management ] && [ -n "${2:-}" ] && [ "${2:-}" != status ]; then
    run_as_root "$@"
fi
if [ "${1:-}" = tag-reader ] && { [ "${2:-}" = new-token ] || [ "${2:-}" = revoke ] || [ "${2:-}" = flash ]; }; then
    run_as_root "$@"
fi
# `label-reader corrections` (list, remove, retry, package, send) uses the reader's root-owned token; `status` and
# `test` read as the user below.
if [ "${1:-}" = label-reader ] && [ "${2:-}" = corrections ]; then
    run_as_root "$@"
fi

if [ "$(id -u)" -eq 0 ]; then
    # `catalog add <file>` (and the old `library add`): the service user may not be able to read a file in the
    # caller's home folder, so root opens it and the CLI reads it on stdin. The file is the first word after `add` that
    # does not start with `-`; options may stand before or after it and go on to the program. With no such word (`--ask`,
    # `-`) the program is run as it is.
    if { [ "${1:-}" = catalog ] || [ "${1:-}" = library ]; } && [ "${2:-}" = add ]; then
        file=""; have=0; rest=()
        for a in "${@:3}"; do
            if [ "$have" = 0 ] && [ -n "$a" ] && [ "${a#-}" = "$a" ]; then file=$a; have=1; else rest+=("$a"); fi
        done
        if [ "$have" = 1 ]; then
            if [ ! -f "$file" ] || [ ! -r "$file" ]; then
                printf 'Error: there is no readable file at %s.\nFix: give the path of one catalog entry as a JSON file.\n' "$file" >&2
                exit 2
            fi
            run_as_user "$1" add ${rest[@]+"${rest[@]}"} - < "$file"
        fi
    fi
    # `status`: the station's pairing folder is closed to the service user, so root looks and status gets the answer
    # (one line, never the token). With no folder there is no pairing to find, and status says so itself. The same for
    # the master key, whose credential only root can open: one word on its state, never the key. With no word, status
    # looks itself and says nothing about what it cannot see.
    if [ "${1:-}" = status ]; then
        seen=()
        if [ -d "$STATION_DIR" ]; then
            state="$("$BIN" station pairing-state 2>/dev/null)" || state=failed
            seen+=("--station-pairing=$state")
        fi
        if [ -d "$ENTERPRISE_DIR" ]; then
            word="$("$BIN" enterprise key-mode --status-word 2>/dev/null)" || word=""
            case "$word" in "" | *[!a-z0-9:]*) ;; *) seen+=("--master-key=$word") ;; esac
        fi
        run_as_user "$@" ${seen[@]+"${seen[@]}"}
    fi
    run_as_user "$@"
fi
run_as_root "$@"
