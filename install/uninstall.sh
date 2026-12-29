#!/usr/bin/env bash
# Remove Spoolwarden, its inventory and its station (and a Spoolman the kit installed before 0.8). Run as root: sudo ./uninstall.sh
# Unless --purge is set, keep settings, inventory data, the local Enterprise PostgreSQL cluster and backups.
set -euo pipefail

# ---- Configuration ----
FK_OPT=/opt/filament-kit
FK_VENV="$FK_OPT/venv"
SYSTEMD_DIR=${SYSTEMD_DIR:-/etc/systemd/system}
AVAHI_SERVICE=/etc/avahi/services/filament-kit.service
TMPFILES_DIR=${TMPFILES_DIR:-/etc/tmpfiles.d}
CREDSTORE_DIR=${CREDSTORE_DIR:-/etc/credstore.encrypted}
RUN_DB_DIR=${RUN_DB_DIR:-/run/spoolwarden-db}
SETUP_RUN_DIR=${SETUP_RUN_DIR:-/run/filament-kit-setup}  # the setup helper's socket and the log of its last job
PG_ETC=${PG_ETC:-/etc/postgresql}
PG_COMMON_DIR=${PG_COMMON_DIR:-/etc/postgresql-common}
PG_VAR=${PG_VAR:-/var/lib/postgresql}                   # the clusters' data folders
SPOOLMAN_OPT=${SPOOLMAN_OPT:-/opt/spoolman}
SPOOLMAN_UNIT=${SPOOLMAN_UNIT:-$SYSTEMD_DIR/spoolman.service}
DPKG_LOCK_TIMEOUT=300
NGINX_DIR=${NGINX_DIR:-/etc/nginx}                      # nginx's settings: Spoolwarden's router conf and routes
MCP_ROUTER_DIR=${MCP_ROUTER_DIR:-/etc/mcp-router}       # the list of Spoolwarden's own routes

UDEV_RULE_FILES=(
    /etc/udev/rules.d/99-zz-filament-kit-station.rules
    /etc/udev/rules.d/99-filament-kit-station.rules
)

usage() {
    echo "usage: sudo ./uninstall.sh [--purge [--backup FILE] [--backup-password-file FILE] [--accept-older TIME] [--discard-database CLUSTER]...]" >&2
    exit 2
}
PURGE=0
ARGS=("$@")                                             # as given: the line that finishes a cut purge repeats them
PROOF=()                                                # the proof a purge is given, passed on to its check
case "${1:-}" in
    "") ;;
    --purge) PURGE=1 ;;
    *) usage ;;
esac
[ $# -eq 0 ] || shift
while [ $# -gt 0 ]; do
    case "$PURGE:$1" in
        1:--backup|1:--backup-password-file|1:--accept-older|1:--discard-database) [ $# -ge 2 ] || usage; PROOF+=("$1=$2"); shift 2 ;;
        *) usage ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "error: run as root: sudo ./uninstall.sh" >&2; exit 1; }

# An unfinished database restore holds the Hub: nothing is removed (the installed program says so, in its own words).
# A question that fails refuses too, on a Hub whose record or restore files say a database may be in use.
held=""
SW_ETC=/etc/spoolwarden
records=${AUTHORITY_DIR:-$SW_ETC-authority}   # the database mode record's folder
unsure='It cannot be told whether a database restore is unfinished, so nothing is removed: run `sudo spoolwarden datastore verify`'
traces=""
[ ! -e "$records/restore-journal.xml" ] && [ ! -d "$records/restore-files" ] || traces=1
grep -qs '<reason>restore_interrupted</reason>' "$records/datastore-mode.xml" && traces=1
if [ -x "$FK_VENV/bin/python" ]; then
    if ! held=$("$FK_VENV/bin/python" -I -c 'from spoolwarden import datastore_mode as d; print(getattr(d, "restore_held_text", str)())' 2>/dev/null); then
        held=""
        # a purge that removed the database left its mark: the program it was removing when cut off cannot answer
        removed=${EXPORT_TRUST_DIR:-/etc/spoolwarden-export-trust}/database-removed
        [ "${PURGE:-0}" -eq 1 ] && [ -f "$removed" ] || removed=""
        if [ -n "$traces" ] || { [ -z "$removed" ] && grep -qsE 'ENTERPRISE_PG|RECOVERY_REQUIRED' "$records/datastore-mode.xml"; }; then
            held=$unsure
        fi
    fi
elif [ -n "$traces" ]; then
    held=$unsure
fi
if [ -n "$held" ]; then
    echo "error: $held" >&2
    exit 1
fi

# BEGIN foreign-spoolman check
# A Spoolman the kit did not install is someone's, wherever its program is: its program, unit, data and user all stay. The
# kit's own has the marker (from its first release); a unit's Description= line is not proof, as in executor._retire_spoolman.
KIT_SPOOLMAN=1
if [ ! -f "$SPOOLMAN_OPT/.fk-installed" ] && { [ -d "$SPOOLMAN_OPT" ] || [ -f "$SPOOLMAN_UNIT" ]; }; then
    KIT_SPOOLMAN=0
fi
# END foreign-spoolman check

# BEGIN purge proof
# A purge of a Hub on PostgreSQL, or of one whose mode record cannot be read, deletes what nothing else holds. It asks
# for a proven backup or export report (purge_proof.py). What the program says before the question is information. After
# the word the Hub's services are stopped, the proof is compared with the database once, and the database is removed
# next, before anything else of the Hub.
MODE_RECORD="${AUTHORITY_DIR:-/etc/spoolwarden-authority}/datastore-mode.xml"
EXPORT_TRUST_DIR=${EXPORT_TRUST_DIR:-/etc/spoolwarden-export-trust}  # the export's public key; no purge removes it
REMOVED_MARK="$EXPORT_TRUST_DIR/database-removed"  # written before a purge removes a database: run again, it finishes
FINISH="$EXPORT_TRUST_DIR/finish-purge.sh"              # this script, kept with the mark while a purge is under way
PURGE_RUN_DIR=${PURGE_RUN_DIR:-/run/spoolwarden-purge}  # what a purge holds down and how to let it go; gone at a reboot
CONTROL_DIR=${SYSTEMD_CONTROL_DIR:-/run/systemd/system.control}  # a mask here counts over a unit file in /etc
PG_BIN=${PG_BIN:-/usr/lib/postgresql}                   # the server programs, by version
PROVER=spoolwarden.enterprise.store.purge_proof             # the installed program's check
HAS_PROVER=0
if [ -x "$FK_VENV/bin/python" ] && "$FK_VENV/bin/python" -I -c "import $PROVER" >/dev/null 2>&1; then HAS_PROVER=1; fi
SETTINGS_DIR=${SPOOLWARDEN_ETC:-/etc/filament-kit}         # where Enterprise keeps its database settings
# Every folder a purge removes, under any name; the test compares this with the rm lines below.
PURGE_TREES=(/etc/filament-kit /etc/filament-kit-station /var/lib/filament-kit /var/lib/filament-kit-web
    /var/lib/filament-kit-station /var/backups/filament-kit "${MODE_RECORD%/*}" /opt/filament-kit
    /var/lib/spoolwarden-vision /var/lib/filament-kit-vision /opt/spoolwarden-vision /opt/filament-kit-vision
    /var/lib/spoolwarden-inventory /var/lib/spoolwarden-conversion /var/lib/spoolwarden-authority-archive
    /run/spoolwarden-listener /run/spoolwarden-inventory /run/spoolwarden-cli
    "$RUN_DB_DIR" "$SYSTEMD_DIR"/filament-kit*.service.d "$SYSTEMD_DIR"/spoolwarden-datastore-check.service.d
    "$SYSTEMD_DIR"/postgresql@*-spoolwarden.service.d)
if [ "$KIT_SPOOLMAN" -eq 1 ]; then
    PURGE_TREES+=(/opt/spoolman /opt/spoolman.new /opt/spoolman.old "$SYSTEMD_DIR/spoolman.service.d" /var/lib/spoolman)
fi
PURGE_DATA=()                                           # the data folders of Spoolwarden's PostgreSQL clusters
CLUSTERS=()                                             # those clusters, as MAJOR/NAME
DATA_MAJORS=()                                          # the versions whose cluster has data in one of its folders
for d in "$PG_ETC"/*/spoolwarden; do
    [ -d "$d" ] || continue
    ver=$(basename "$(dirname "$d")")
    case "$ver" in *[!0-9]*|"") continue ;; esac
    PURGE_TREES+=("$d")
    CLUSTERS+=("$ver/spoolwarden")
    found=$(pg_conftool -s "$ver" spoolwarden show data_directory 2>/dev/null </dev/null) || found=""
    noted=""                                            # where an earlier purge saw the data
    [ -L "$d/.fk-installed" ] || noted=$(sed -n 's/^data_folder=//p' "$d/.fk-installed" 2>/dev/null | head -n 1) || noted=""
    for folder in "$PG_VAR/$ver/spoolwarden" "$found" "$noted"; do
        case "$folder" in /?*) PURGE_DATA+=("$folder") ;; esac
        case "$folder" in /?*) [ ! -f "$folder/PG_VERSION" ] || DATA_MAJORS+=("$ver") ;; esac
    done
done
# The mode the kept record says, read here so that a Hub on files is purged without any program. Nothing is guessed:
# one plain file of root's, written exactly as datastore_mode.render writes it, its checksum right. Else: no answer.
record_mode() {
    local f=$MODE_RECORD lines n=2 tag value rest mode="" sum="version=1"$'\n'
    [ -f "$f" ] && [ ! -L "$f" ] && [ ! -L "${f%/*}" ] || return 0
    [ "$(stat -c '%u' -- "$f")" = 0 ] && [ -z "$(find -L "$f" -perm /022)" ] && [ "$(stat -c '%s' -- "$f")" -le 65536 ] \
        || return 0
    mapfile -t lines < "$f" || return 0
    [ "${#lines[@]}" -eq 14 ] && printf '%s\n' "${lines[@]}" | cmp -s - "$f" || return 0
    [ "${lines[0]}" = '<?xml version="1.0" encoding="utf-8"?>' ] && [ "${lines[1]}" = '<datastore-mode version="1">' ] \
        && [ "${lines[13]}" = '</datastore-mode>' ] || return 0
    for tag in mode earlier-mode reason generation cutover-id system-identifier database-name epoch changed-at release
    do
        value=""
        if [ "${lines[n]}" != "  <$tag />" ]; then
            rest=${lines[n]#"  <$tag>"}
            value=${rest%"</$tag>"}
            [ "$rest" != "${lines[n]}" ] && [ "$value" != "$rest" ] || return 0
            case "$value" in *['<>&']*) return 0 ;; esac
        fi
        sum+="${tag//-/_}=$value"$'\n'
        [ "$tag" != mode ] || mode=$value
        n=$((n + 1))
    done
    rest=$(printf '%s' "$sum" | sha256sum)
    [ "${lines[12]}" = "  <checksum algorithm=\"sha256\">${rest%% *}</checksum>" ] || return 0
    echo "$mode"
}
pg_show() { pg_conftool -s "$1" spoolwarden show "$2" 2>/dev/null </dev/null || true; }   # pg_show MAJOR SETTING
# pg_psql SOCKET-FOLDER PORT DATABASE SQL: what the server there answers to its superuser.
pg_psql() { runuser -u postgres -- psql -X -qtA -v ON_ERROR_STOP=1 -h "$1" -p "$2" -d "$3" -c "$4" </dev/null 2>/dev/null; }
# pg_ask MAJOR DATABASE SQL: the answer of that version's spoolwarden cluster, asked by its socket folder. A port alone
# may be another cluster's, so the server that answers has to name this cluster's data folder.
pg_ask() {
    local port socket data
    port=$(pg_show "$1" port)
    socket=$(pg_show "$1" unix_socket_directories)
    socket=${socket%%,*}
    socket=${socket:-$RUN_DB_DIR}
    data=$(pg_show "$1" data_directory)
    [ "$(pg_psql "$socket" "${port:-5432}" postgres 'SHOW data_directory')" = "${data:-$PG_VAR/$1/spoolwarden}" ] \
        || return 1
    pg_psql "$socket" "${port:-5432}" "$2" "$3"
}
# pg_wake MAJOR: the cluster answers, started if it has to be: a proof is checked against it.
pg_wake() {
    pg_ask "$1" postgres 'SELECT 1' >/dev/null && return 0
    timeout 90 systemctl start "postgresql@$1-spoolwarden.service" >/dev/null 2>&1 || return 1
    pg_ask "$1" postgres 'SELECT 1' >/dev/null
}
# pg_activated MAJOR: a database there holds an activated conversion, or that cannot be seen (also: one that takes no
# connections).
pg_activated() {
    local db names found
    pg_wake "$1" || return 0
    found=$(pg_ask "$1" postgres "SELECT count(*) FROM pg_database WHERE NOT datallowconn AND datname <> 'template0'") \
        || return 0
    [ "$found" = 0 ] || return 0
    names=$(pg_ask "$1" postgres "SELECT datname FROM pg_database WHERE datallowconn AND datname <> 'template0'") \
        || return 0
    while IFS= read -r db; do
        [ -n "$db" ] || continue
        found=$(pg_ask "$1" "$db" "SELECT to_regclass('sw_meta.datastore_singleton') IS NOT NULL") || return 0
        [ "$found" = t ] || continue
        found=$(pg_ask "$1" "$db" 'SELECT count(*) FROM sw_meta.datastore_singleton') || return 0
        [ "$found" = 0 ] || return 0
    done <<< "$names"
    return 1
}
# database_left: a data folder of a Spoolwarden cluster still holds a database, also one whose settings are gone.
database_left() {
    [ "${#DATA_MAJORS[@]}" -eq 0 ] || return 0
    local f
    for f in "$PG_VAR"/*/spoolwarden/PG_VERSION; do [ ! -f "$f" ] || return 0; done
    return 1
}
# An earlier purge that was cut off may still hold units down: they are let go before anything is asked of them.
if [ "$PURGE" -eq 1 ] && [ -f "$PURGE_RUN_DIR/release.sh" ]; then
    bash "$PURGE_RUN_DIR/release.sh"
    if database_left && [ -f "$PURGE_RUN_DIR/running" ]; then
        while IFS= read -r u; do systemctl start "$u" 2>/dev/null || true; done < "$PURGE_RUN_DIR/running"
    fi
fi
# A Hub on files is purged as it always was, unless its cluster holds a conversion that was activated. Without a mode
# record and without Enterprise there is nothing only this Hub holds.
NEEDS_PROOF=0
ACTIVATED=()                                            # tells the check that a file mode needs a proof too
READ_MODE=$(record_mode)
case "$READ_MODE" in
    HOME|LEGACY_SPLIT)
        if [ "$PURGE" -eq 1 ]; then
            for v in "${DATA_MAJORS[@]}"; do
                if pg_activated "$v"; then NEEDS_PROOF=1 ACTIVATED=(--activated); fi
            done
        fi ;;
    *)
        if [ -e "$MODE_RECORD" ] || [ -L "$MODE_RECORD" ] || [ "${#PURGE_DATA[@]}" -gt 0 ] \
                || [ -e "$SETTINGS_DIR/enterprise/database.xml" ]; then
            NEEDS_PROOF=1
        fi ;;
esac
# A purge that was cut off is checked again as long as a database is here. Once it is gone, the mark the purge wrote
# before removing it lets the rest finish: there is nothing left to compare a proof with.
GOING_ON=0                                              # this run finishes a purge that removed the database
if [ "$PURGE" -eq 1 ] && [ -f "$REMOVED_MARK" ] && [ ! -L "$REMOVED_MARK" ] && ! database_left; then
    GOING_ON=1 NEEDS_PROOF=0
    echo "An earlier purge did not finish; going on with it:"
    grep -v '^finish with: ' -- "$REMOVED_MARK" || true
fi
if [ "$PURGE" -eq 1 ] && [ "$NEEDS_PROOF" -eq 1 ]; then
    if [ "$HAS_PROVER" -eq 1 ]; then
        proof_args=(--record "$MODE_RECORD" --trust "$EXPORT_TRUST_DIR" --read "$READ_MODE" "${ACTIVATED[@]}")
        for d in "${PURGE_TREES[@]}"; do proof_args+=(--tree "$d"); done
        for d in "${PURGE_DATA[@]}"; do proof_args+=(--data "$d"); done
        for c in "${CLUSTERS[@]}"; do                   # one whose database an earlier purge removed is not asked for
            v=${c%/*}
            if [ ! -f "$PG_VAR/$c/PG_VERSION" ] && grep -qsF "cluster $c was removed" "$REMOVED_MARK"; then
                case " ${DATA_MAJORS[*]} " in *" $v "*) ;; *) continue ;; esac
            fi
            proof_args+=(--cluster "$c")
        done
        ! grep -qs 'mode="remote"' "$SETTINGS_DIR/enterprise/database.xml" || proof_args+=(--remote)
        proof_args+=("${PROOF[@]}")
        for v in "${DATA_MAJORS[@]}"; do pg_wake "$v" || true; done
        "$FK_VENV/bin/python" -I -m "$PROVER" --preview "${proof_args[@]}" || exit 1
    else
        {
            echo "Nothing was stopped or removed. This Hub's database record or PostgreSQL database is still here, and"
            echo "the program that checks a backup before a purge is not. Install Spoolwarden again (sudo ./install.sh"
            echo "from the release file; it binds to the kept record), then export or back up and run the purge with"
            echo "--backup. Or, only if nothing there is needed, remove these by hand and purge again:"
            [ ! -e "$REMOVED_MARK" ] || echo "  (before installing: sudo rm $REMOVED_MARK)"
            for d in "$PG_ETC"/*/spoolwarden; do
                [ ! -d "$d" ] || echo "  sudo systemctl stop postgresql@$(basename "$(dirname "$d")")-spoolwarden"
            done
            for d in "${MODE_RECORD%/*}" "$SETTINGS_DIR" /var/lib/filament-kit \
                    "$PG_ETC"/*/spoolwarden $(printf '%s\n' "${PURGE_DATA[@]}" | sort -u); do
                [ ! -e "$d" ] || echo "  sudo rm -rf $d"
            done
        } >&2
        exit 1
    fi
fi
# END purge proof

if [ "$PURGE" -eq 1 ]; then
    echo "--purge deletes ALL spool data, settings, paired phones and backups."
    [ "$NEEDS_PROOF" -eq 0 ] || echo "$EXPORT_TRUST_DIR, the key that checks an export, stays."
    answer=""
    read -r -p "Type 'purge' to confirm: " answer || true
    [ "$answer" = purge ] || { echo "Cancelled; nothing removed."; exit 1; }
fi

# Every unit of every module, from the installed program; the list below if it is already gone.
UNITS=""
if [ -x "$FK_VENV/bin/filament-kit" ]; then
    # one per line; `for u in $UNITS` splits on newlines too
    UNITS=$("$FK_VENV/bin/filament-kit" modules units 2>/dev/null) || UNITS=""
fi
if [ -z "$UNITS" ]; then
    UNITS="filament-kit-setup.socket filament-kit-setup@.service filament-kit-setup-job@.service filament-kit-setup-apply.service filament-kit-web.service filament-kit-station.service filament-kit-station-pair.path filament-kit-station-pair.service filament-kit-station-ota.path filament-kit-station-ota.service filament-kit-build.path filament-kit-build.service filament-kit-library.timer filament-kit-library.service filament-kit-backup.timer filament-kit-backup.service filament-kit-update.timer filament-kit-update.service filament-kit-egress.timer filament-kit-egress.service filament-kit-db-maint.timer filament-kit-db-maint.service filament-kit-ldap-sync.timer filament-kit-ldap-sync.service filament-kit.service spoolman.service"
    UNITS="$UNITS filament-kit-moonraker-inventory.service filament-kit-inventory.service spoolwarden-datastore-check.service spoolwarden-archive-expire.timer spoolwarden-archive-expire.service"
fi
# A line "# STEP name" stands in front of every step that stops or removes something: the list the tests cut a purge at.
# BEGIN hold
# While the one check runs and the database is removed, nothing of the Hub can run and nobody but root reaches the
# cluster. Everything held is written down with a script that lets it go; a reboot lets it go too.
hold_begin() {
    install -d -m 0755 "$PURGE_RUN_DIR"
    cat > "$PURGE_RUN_DIR/release.sh" <<'RELEASE'
#!/usr/bin/env bash
# What a full removal held down, let go: its private database servers stop and its masks go.
cd -- "$(dirname -- "$0")" || exit 0
if [ -f private ]; then
    while IFS=$'\t' read -r ctl conf; do
        (cd / && runuser -u postgres -- "$ctl" -D "$conf" -m fast -w stop) </dev/null >/dev/null 2>&1 || true
    done < private
fi
if [ -f held ]; then
    while IFS= read -r link; do
        if [ -L "$link" ] && [ "$(readlink "$link")" = /dev/null ]; then rm -f -- "$link"; fi
    done < held
    systemctl daemon-reload 2>/dev/null || true
fi
rm -f -- private held pg_hba.conf release.sh sock/.s.PGSQL.* sock/log-*
rmdir sock 2>/dev/null || true
RELEASE
}
hold_release() { [ ! -f "$PURGE_RUN_DIR/release.sh" ] || bash "$PURGE_RUN_DIR/release.sh"; }
hold_down() {               # hold_down UNIT: a runtime mask, also over a unit file of /etc
    install -d -m 0755 "$CONTROL_DIR"
    if [ -L "$CONTROL_DIR/$1" ] && [ "$(readlink "$CONTROL_DIR/$1")" = /dev/null ]; then return 0; fi
    echo "$CONTROL_DIR/$1" >> "$PURGE_RUN_DIR/held"
    ln -s /dev/null "$CONTROL_DIR/$1"
}
unit_instances() {          # unit_instances TEMPLATE: the instances systemd knows, running or not
    systemctl list-units --all --plain --no-legend "${1%.service}*.service" 2>/dev/null | awk '{ print $1 }'
}
pg_private() {              # pg_private MAJOR: starts that cluster for root alone: no address, a socket in our folder
    local ctl="$PG_BIN/$1/bin/pg_ctl" conf="$PG_ETC/$1/spoolwarden" sock="$PURGE_RUN_DIR/sock"
    [ -x "$ctl" ] && [ -f "$conf/postgresql.conf" ] || return 1
    mkdir -p "$sock" && chgrp postgres "$sock" && chmod 0770 "$sock" || return 1
    echo "local all all trust" > "$PURGE_RUN_DIR/pg_hba.conf" && chmod 0644 "$PURGE_RUN_DIR/pg_hba.conf" || return 1
    printf '%s\t%s\n' "$ctl" "$conf" >> "$PURGE_RUN_DIR/private"
    # options of this start only: no file of the cluster changes, so a cut leaves its ordinary settings
    (cd / && runuser -u postgres -- "$ctl" -D "$conf" -w -t 60 -l "$sock/log-$1" \
        -o "-c hba_file=$PURGE_RUN_DIR/pg_hba.conf -c listen_addresses= -c unix_socket_directories=$sock -c max_logical_replication_workers=0 -c autovacuum=off" \
        start) </dev/null >/dev/null 2>&1
}
pg_shut_out() {             # pg_shut_out MAJOR: the socket folder is root's alone, and whoever got in before is put out
    local port
    port=$(pg_show "$1" port)
    "$PG_BIN/$1/bin/psql" -X -qtA -v ON_ERROR_STOP=1 -h "$PURGE_RUN_DIR/sock" -p "${port:-5432}" -U postgres -d postgres \
        -c "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
            WHERE pid <> pg_backend_pid() AND backend_type = 'client backend'" </dev/null >/dev/null
}
hold_private_stop() {
    local ctl conf
    [ -f "$PURGE_RUN_DIR/private" ] || return 0
    while IFS=$'\t' read -r ctl conf; do
        (cd / && runuser -u postgres -- "$ctl" -D "$conf" -m fast -w stop) </dev/null >/dev/null 2>&1 || true
    done < "$PURGE_RUN_DIR/private"
    rm -f -- "$PURGE_RUN_DIR/private"
}
not_checked() {
    echo "Nothing was removed. $*" >&2
    exit 1
}
# pg_private_all: every cluster with data, stopped, held and started again for root alone.
pg_private_all() {
    local v answered started=()
    for v in $(printf '%s\n' "${DATA_MAJORS[@]}" | sort -u); do
        answered=0
        ! pg_ask "$v" postgres 'SELECT 1' >/dev/null || answered=1
        ! systemctl is-active -q "postgresql@$v-spoolwarden.service" 2>/dev/null \
            || { STOPPED=("postgresql@$v-spoolwarden.service" "${STOPPED[@]}")
                 echo "postgresql@$v-spoolwarden.service" >> "$PURGE_RUN_DIR/running"; }
        systemctl stop "postgresql@$v-spoolwarden.service" 2>/dev/null || true
        hold_down "postgresql@$v-spoolwarden.service"
        systemctl daemon-reload 2>/dev/null || true
        if pg_private "$v"; then
            started+=("$v")
        elif [ "$answered" -eq 1 ] || ! printf '%s\n' "${PROOF[@]}" | grep -qxF -- "--discard-database=$v/spoolwarden"; then
            not_checked "PostgreSQL cluster $v/spoolwarden could not be started where only this purge reaches it."
        fi
    done
    [ "${#started[@]}" -gt 0 ] || return 0
    chown root:root "$PURGE_RUN_DIR/sock" && chmod 0700 "$PURGE_RUN_DIR/sock" \
        || not_checked "The socket folder $PURGE_RUN_DIR/sock could not be closed to others."
    for v in "${started[@]}"; do
        pg_shut_out "$v" || not_checked "Other sessions of PostgreSQL cluster $v/spoolwarden could not be ended."
    done
    proof_args+=(--pg-folder "$PURGE_RUN_DIR/sock")
}
# Before a database goes: a mark on disk says which, and how to finish.
mark_write() {
    local c now finish="sudo ./uninstall.sh" word
    now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    install -d -m 0755 "${EXPORT_TRUST_DIR:?}"
    if [ -f "$0" ]; then
        if ! [ "$0" -ef "$FINISH" ]; then               # never half a script under the name the mark gives
            cp -- "$0" "$FINISH.new"
            sync -- "$FINISH.new"
            mv -fT -- "$FINISH.new" "$FINISH"
        fi
        sync -- "$FINISH" "$EXPORT_TRUST_DIR"           # whole, and its name on disk, before the mark names it
        finish="sudo bash $(printf '%q' "$FINISH")"
    fi
    local last=""                                       # a file named from here has to be found from anywhere
    for word in "${ARGS[@]}"; do
        case "$last" in --backup | --backup-password-file) word=$(realpath -ms -- "$word") ;; esac
        finish+=" $(printf '%q' "$word")"
        last=$word
    done
    {
        if grep -qs 'mode="remote"' "$SETTINGS_DIR/enterprise/database.xml"; then
            echo "being removed: the Hub; its remote database is left alone, checked at $now"
        fi
        for c in "${CLUSTERS[@]}"; do
            [ ! -f "$PG_VAR/$c/PG_VERSION" ] && [[ " ${DATA_MAJORS[*]} " != *" ${c%/*} "* ]] \
                || echo "being removed: cluster $c ($now)"
        done
        echo "finish with: $finish"
    } >> "$REMOVED_MARK"
    sync -- "$REMOVED_MARK" "$EXPORT_TRUST_DIR"
}
# END hold

# BEGIN stop
STOPPED=()                                              # the units that ran, started again when the purge stops short
OURS=()                                                 # the units this run stops
for u in $UNITS; do                                     # all are asked before any is stopped: one takes others with it
    if [ "$u" = spoolman.service ] && [ "$KIT_SPOOLMAN" -eq 0 ]; then continue; fi
    OURS+=("$u")
    case "$u" in *@.service) for i in $(unit_instances "$u"); do OURS+=("$i"); done ;; esac
done
for u in "${OURS[@]}"; do
    ! systemctl is-active -q "$u" 2>/dev/null || STOPPED+=("$u")
done
start_again() {
    local u
    hold_release
    for u in "${STOPPED[@]}"; do systemctl start "$u" 2>/dev/null || echo "Start it by hand: sudo systemctl start $u"; done
    echo "The Hub's services were started again." >&2
}
if [ "$PURGE" -eq 1 ] && [ "$NEEDS_PROOF" -eq 1 ]; then
    # STEP hold-begin
    trap start_again EXIT                               # from the first stop: also when the line drops
    hold_begin
    printf '%s\n' "${STOPPED[@]}" > "$PURGE_RUN_DIR/running"
fi
# STEP stop
for u in "${OURS[@]}"; do systemctl stop "$u" 2>/dev/null || true; done
# END stop
# BEGIN decision
# The one check that decides. Nothing is removed unless it says yes.
if [ "$PURGE" -eq 1 ] && [ "$NEEDS_PROOF" -eq 1 ]; then
    # STEP hold-units
    for u in "${OURS[@]}"; do hold_down "$u"; done
    systemctl daemon-reload 2>/dev/null || true
    for u in $UNITS; do                                 # an instance that came up meanwhile
        case "$u" in *@.service) for i in $(unit_instances "$u"); do OURS+=("$i"); hold_down "$i"; done ;; esac
    done
    for u in "${OURS[@]}"; do
        case "$u" in *@.service) continue ;; esac       # a template runs as its instances only
        systemctl stop "$u" 2>/dev/null || true
        state=$(systemctl show -p ActiveState --value "$u" 2>/dev/null) || state=""
        case "$state" in
            inactive | failed) ;;
            *) not_checked "$u did not stop (it is ${state:-not seen}), so it could still take changes." ;;
        esac
    done
    # STEP private
    pg_private_all
    # STEP check
    "$FK_VENV/bin/python" -I -m "$PROVER" "${proof_args[@]}" || exit 1
    # STEP mark
    mark_write
    # STEP private-stop
    hold_private_stop
    trap hold_release EXIT                              # from here a cut lets go of what is held and starts nothing
fi
# END decision

# BEGIN oldest release
# get.sh refuses a release older than this Hub's database allows. A plain uninstall removes the program that answers, so
# the answer is kept beside the mode record, asked now while the database still runs. Not answered: nothing is kept.
if [ "${PURGE:-0}" -ne 1 ] && [ -x "$FK_VENV/bin/python" ] \
        && grep -qsE '<mode>(ENTERPRISE_PG|MIGRATING|RECOVERY_REQUIRED)</mode>' "$MODE_RECORD"; then
    if [ -f "$FK_OPT/.fk-installed" ]; then
        oldest=$(timeout 60 "$FK_VENV/bin/python" -I -c 'from spoolwarden.enterprise.store import migrate
print(migrate.read_minimum_release() or "")' 2>/dev/null) || oldest=""
    else    # half installed: the program cannot answer, and the install kept what it answered while whole
        oldest=$(cat "$FK_OPT/oldest-release" 2>/dev/null) || oldest=""
    fi
    rm -f "${MODE_RECORD%/*}/oldest-release"
    [ -z "$oldest" ] || (umask 0022; printf '%s\n' "$oldest" > "${MODE_RECORD%/*}/oldest-release") || {
        rm -f "${MODE_RECORD%/*}/oldest-release"    # a full disk: half an answer is none
        echo "warning: the oldest release this Hub's database allows could not be noted" >&2
    }
fi
# END oldest release
# BEGIN enterprise-db check
# Default uninstall stops and disables the local `spoolwarden` PostgreSQL cluster while keeping its data and config.
# Remote databases are never touched; we capture the DBA drop script before /opt/filament-kit is removed.
DB_XML="${SPOOLWARDEN_ETC:-${FK_ETC:-/etc/filament-kit}}/enterprise/database.xml"
REMOTE_DBA_DROP=""
if [ -f "$DB_XML" ] && grep -qs 'mode="remote"' "$DB_XML"; then
    PY_BIN=""
    if [ -x /opt/filament-kit/venv/bin/python ]; then
        PY_BIN=/opt/filament-kit/venv/bin/python
    elif command -v python3 >/dev/null 2>&1; then
        PY_BIN=$(command -v python3)
    fi
    if [ -n "$PY_BIN" ]; then
        REMOTE_DBA_DROP=$("$PY_BIN" -I - "$DB_XML" <<'PYEOF' 2>/dev/null || true
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

raw = Path(sys.argv[1]).read_bytes()
root = ET.fromstring(raw)
server = root.find("server")
roles_el = root.find("roles")
srv = dict(server.attrib) if server is not None else {}
roles = dict(roles_el.attrib) if roles_el is not None else {}
cfg = {**srv, "server": srv, "roles": roles}
try:
    try:
        from spoolwarden.enterprise.store import remote as store_remote
    except ImportError:
        from filament_kit.enterprise.store import remote as store_remote
    print(store_remote.render_dba_drop_script(cfg))
except Exception:
    ident = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    dbname = srv.get("dbname", "spoolwarden")
    if ident.match(dbname):
        print(f"DROP DATABASE IF EXISTS {dbname};")
    for role in roles.values():
        if ident.match(role):
            print(f"DROP ROLE IF EXISTS {role};")
PYEOF
        )
    fi
    if [ -z "$REMOTE_DBA_DROP" ]; then
        REMOTE_DBA_DROP="-- Drop the Spoolwarden database and roles configured in $DB_XML on your PostgreSQL server."
    fi
fi
PG_MAJORS=""
LEFT_PG=""                                              # Spoolwarden's clusters a purge could not remove, as MAJOR/NAME
LEFT_PKGS=""                                            # recorded PostgreSQL packages that apt-get could not remove
UNSEEN=""                                               # what a purge did not see go, as sentences; without one it may say "all data"
HAD_SETTINGS=""                                         # the Hub's settings folder is there: no earlier purge took it
[ ! -d "${DB_XML%/enterprise/*}" ] || HAD_SETTINGS=1
for d in "${PG_ETC:-/etc/postgresql}"/*/spoolwarden; do
    [ -d "$d" ] || continue
    ver=$(basename "$(dirname "$d")")
    case "$ver" in *[!0-9]*|"") continue ;; esac
    PG_MAJORS="$PG_MAJORS $ver"
done
# STEP cluster-stop
for v in $PG_MAJORS; do
    if [ "${PURGE:-0}" -eq 1 ]; then                    # stays enabled until it is dropped: a cut leaves it as it was
        systemctl stop "postgresql@${v}-spoolwarden.service" 2>/dev/null || true
    else
        systemctl disable --now "postgresql@${v}-spoolwarden.service" 2>/dev/null || true
    fi
done
# END enterprise-db check

# The database goes first: the program that can check it and the record stay until it is gone.
if [ "$PURGE" -eq 1 ]; then
    # BEGIN enterprise-db purge
    # Local Enterprise PostgreSQL cluster: drop ONLY clusters with the .fk-installed marker and remove ONLY the
    # packages recorded in that marker as installed by Spoolwarden (design §15.3).
    # Order: the data, then the packages, then Spoolwarden's own two files. The marker is the only record of all of it, so
    # it goes last: a purge that fails or is cut off anywhere can be run again and finishes.
    # Dropping a cluster leaves the two files behind: PostgreSQL's command removes only the files it knows and empty folders.
    # The folders belong to postgres, who may put a link in the place of any name there. So each folder is entered, then
    # checked to be the expected one, and only plain names in it are removed: nothing leads outside, nothing is recursive.
    pg_enter() { cd -P -- "$1" 2>/dev/null && [ "$(env pwd -P)" = "$1" ]; }     # env: the kernel's answer, not the shell's
    pg_remove_own() { if [ -f "$1" ] && [ ! -L "$1" ]; then rm -f -- "$1"; fi; }
    pg_etc_real() {
        local etc=${PG_ETC:-/etc/postgresql}
        echo "$(cd -P -- "$(dirname -- "$etc")" && env pwd -P)/$(basename -- "$etc")"
    }
    pg_own_files() (        # pg_own_files MAJOR, after that version's spoolwarden cluster and the packages are gone
        trap '' HUP INT TERM            # no hang-up between the marker and its folder: the folder alone says nothing
        etc=$(pg_etc_real)
        conf="$etc/$1/spoolwarden"
        if pg_enter "$conf/conf.d"; then pg_remove_own 50-spoolwarden.conf; fi
        if pg_enter "$conf"; then
            rmdir conf.d 2>/dev/null
            pg_remove_own "$PG_MARKER.new"
            pg_remove_own "$PG_MARKER"
        fi
        if pg_enter "$etc/$1"; then rmdir spoolwarden 2>/dev/null; fi
        if pg_enter "$etc"; then rmdir -- "$1" 2>/dev/null; fi
        if pg_enter "$conf"; then
            echo "Left $conf: it holds files that are not Spoolwarden's:"
            find . -mindepth 1 \( ! -type d -o -empty \) -print0 | while IFS= read -r -d '' f; do printf '  %q\n' "${f#./}"; done
        elif [ -e "$conf" ] || [ -L "$conf" ]; then
            echo "Left $conf: it is reached through a link."
        fi
    )
    pg_left() {             # pg_left MAJOR REASON
        LEFT_PG="$LEFT_PG $1/spoolwarden"
        echo "Left PostgreSQL cluster $1/spoolwarden: $2"
    }
    pg_marker_value() { sed -n "s/^$2=//p" "${PG_ETC:-/etc/postgresql}/$1/spoolwarden/$PG_MARKER" | head -n 1; }
    # pg_record_ok MAJOR: the marker can be used. postgres can make a link there, and without a note every purge would be a first one.
    pg_record_ok() ( pg_enter "$(pg_etc_real)/$1/spoolwarden" && [ ! -L "$PG_MARKER" ] && [ -s "$PG_MARKER" ]; )
    pg_record_fault() {     # pg_record_fault MAJOR: why pg_record_ok says no
        if [ -L "${PG_ETC:-/etc/postgresql}/$1/spoolwarden/$PG_MARKER" ]; then
            echo "is a link, and what is behind it is not trusted"
        elif ! (pg_enter "$(pg_etc_real)/$1/spoolwarden"); then
            echo "is reached through a link, and what is behind it is not trusted"
        else
            echo "is empty and does not name them"
        fi
    }
    # pg_note MAJOR KEYS LINES: puts LINES into the marker, where lines with KEYS (a pattern) go. The first purge notes, before the
    # drop, where it saw the data and what tells that folder from others; no later purge changes that. The keys:
    #   data_folder, data_mount   the data folder and the mount it is on
    #   data_id                   its marks (pg_marks); empty when they could not be had
    #   data_system, data_changed the cluster's own identifier, and when the folder was last changed
    #   data_gone                 a purge has itself deleted that data; a folder that is only not there is not noted
    #   inside_mount              a mount inside the data folder, with files of its own
    #   settings_gone             the cluster was dropped: settings that are there again belong to a new one, seen for the first time
    # Only the marker's own lines are copied: postgres could put a link to a secret file in its place.
    pg_note() (
        if ! pg_enter "$(pg_etc_real)/$1/spoolwarden" || [ -L "$PG_MARKER" ]; then exit 1; fi
        rm -f -- "$PG_MARKER.new" && umask 022 && set -C || exit 1      # -C: a new file, never one behind a link
        { grep -E '^(cluster|major|installed_packages|preexisting_packages|data_[a-z]+|inside_mount|settings_gone)=' "$PG_MARKER" \
              | grep -vE "^($2)="
          printf '%s\n' "$3"; } > "$PG_MARKER.new" && sync -- "$PG_MARKER.new" || exit 1
        mv -fT -- "$PG_MARKER.new" "$PG_MARKER"
    )
    # pg_marks FOLDER: what tells FOLDER from every other one, also after a restart. It fails when that cannot be had.
    #   fs      the file system: its UUID, or the kernel's number made from it (ext4; btrfs and ZFS: of the subvolume or dataset)
    #   disk    what it lies on: partition, LVM volume, image file, serial number. A copy of a whole disk has the same UUID.
    #   folder  the number and the time of birth: a folder made later can get the same number, and a copy has another birth
    # Device numbers and names are no marks, they change at a restart. A tmpfs is empty then, so its mark may end there too.
    pg_marks() {
        local folder id dev type source fs="" node="" name part="" disk f on=""
        folder=$(TZ=UTC0 stat -c '%i %w' -- "$1" 2>/dev/null) || return 1
        case "$folder" in *" -" | *" 0" | *" 1970-01-01 "*) return 1 ;; esac    # no time of birth
        # the mount that the kernel itself goes to: a path in the mount table may be hidden under another mount
        id=$(sed -n 's/^mnt_id:[[:space:]]*//p' /proc/self/fdinfo/9 9< "$1") || return 1
        read -r dev type source <<< "$(awk -v id="$id" '$1 == id { for (i = 7; i <= NF; i++) if ($i == "-") print $3, $(i+1), $(i+2) }' /proc/self/mountinfo)"
        case "$dev" in
            "") return 1 ;;
            0:*) case "$source" in /dev/*) node=/sys/class/block/$(basename -- "$(realpath -m -- "$source")") ;; esac ;;    # btrfs
            *) node=/sys/dev/block/$dev ;;
        esac
        case "$type" in
            ext[234] | btrfs | zfs | tmpfs | overlay) fs=$(stat -f -c %i -- "$1") ;;
        esac
        case "$fs" in *[!0]*) ;; *) fs="" ;; esac
        case "$type:$fs" in tmpfs:?* | overlay:?*) fs="$fs.$dev.$(cat /proc/sys/kernel/random/boot_id)" ;; esac
        if [ -n "$node" ] && [ -e "$node/uevent" ]; then
            name=$(sed -n 's/^DEVNAME=//p' "$node/uevent")
            [ -n "$fs" ] || fs=$(blkid -p -s UUID -o value "/dev/$name" 2>/dev/null) || fs=""
            part=$(blkid -p -s PART_ENTRY_UUID -o value "/dev/$name" 2>/dev/null) || part=""
            disk=$node
            if [ -e "$node/partition" ]; then disk=$node/..; fi
            for f in dm/uuid loop/backing_file wwid serial device/wwid device/serial device/cid; do
                on="$on,$(cat "$disk/$f" 2>/dev/null)" || true
            done
        fi
        [ -n "$fs" ] || return 1
        printf '%s' "fs=$fs disk=$part$on folder=$folder" | tr -s '[:space:]' _
    }
    pg_system_id() {        # pg_system_id FOLDER: the identifier of the cluster in it; nothing when pg_control cannot be read
        local id
        [ "$(stat -L -c %s -- "$1/global/pg_control" 2>/dev/null || echo 0)" -ge 8 ] || return 0
        id=$(od -An -N8 -tu8 "$1/global/pg_control" 2>/dev/null | tr -d '[:space:]') || return 0
        [ "$id" = 0 ] || echo "$id"
    }
    pg_note_data() {        # pg_note_data MAJOR FOLDER MOUNT [KEYS]: the first sight of the data; KEYS go too
        local lines
        lines="data_folder=$2"$'\n'"data_mount=$3"$'\n'"data_id=$(pg_marks "$2" || true)"
        lines="$lines"$'\n'"data_system=$(pg_system_id "$2")"$'\n'"data_changed=$(stat -c %Z -- "$2")"
        pg_note "$1" "data_[a-z]+${4:+|$4}" "$lines"
    }
    # pg_same_folder MAJOR FOLDER: FOLDER is proven to be the one in the note, and no other cluster is in it. What is in it without
    # pg_control may be anything: see pg_remove_known.
    pg_same_folder() {
        local noted system changed now
        noted=$(pg_marker_value "$1" data_id)
        [ -n "$noted" ] && now=$(pg_marks "$2") && [ "$now" = "$noted" ] || return 1
        # a snapshot put back on the same disk: the folder was changed less lately than it was then
        changed=$(pg_marker_value "$1" data_changed)
        now=$(stat -c %Z -- "$2") && [ -n "$changed" ] && [ "$now" -ge "$changed" ] || return 1
        system=$(pg_system_id "$2")
        [ -z "$system" ] || [ "$system" = "$(pg_marker_value "$1" data_system)" ]
    }
    # pg_note_gone MAJOR FOLDER MOUNT, right after a purge deleted in FOLDER, which was on MOUNT: notes that the data is gone. It
    # fails when files are left, when the disk went away instead, or when the note cannot be written.
    pg_note_gone() {
        { [ ! -e "$2" ] || pg_empty_folder "$2"; } && [ "$(pg_mount_of "$2")" = "$3" ] && pg_note "$1" "data_gone" "data_gone=1"
    }
    pg_cut_off() {          # pg_cut_off SIGNAL MAJOR FOLDER MOUNT: a hang-up during the drop; the next purge must know what went
        pg_note_gone "$2" "$3" "$4" || true
        trap - HUP INT TERM
        kill -s "$1" $$
    }
    # What PostgreSQL itself puts into a data folder (initdb, the server, pg_basebackup), all versions. Not "log": others use it too.
    PG_OWN_NAMES=" PG_VERSION backup_label backup_label.old backup_manifest base current_logfiles global pg_clog pg_commit_ts
        pg_dynshmem pg_hba.conf pg_ident.conf pg_logical pg_multixact pg_notify pg_replslot pg_serial pg_snapshots pg_stat
        pg_stat_tmp pg_subtrans pg_tblspc pg_twophase pg_wal pg_xact pg_xlog postgresql.auto.conf postgresql.auto.conf.tmp
        postgresql.conf postmaster.opts postmaster.pid recovery.conf recovery.done recovery.signal standby.signal
        tablespace_map tablespace_map.old "
    pg_names() (            # pg_names own|other FOLDER: the names in FOLDER that are in that list, or those that are not; each ends with a 0
        pg_enter "$2" || exit 1
        find . -mindepth 1 -maxdepth 1 ! -name lost+found -print0 | while IFS= read -r -d '' f; do
            f=${f#./} kind=other
            case "$f" in *[[:space:]]*) ;; *) [[ ! $PG_OWN_NAMES =~ [[:space:]]"$f"[[:space:]] ]] || kind=own ;; esac
            [ "$kind" != "$1" ] || printf '%s\0' "$f"
        done
    )
    pg_remove_known() (     # pg_remove_known FOLDER: deletes PostgreSQL's own entries in it and nothing else
        pg_enter "$1" || exit 1
        pg_names own "$1" | while IFS= read -r -d '' f; do rm -r --one-file-system -- "./$f" || true; done
    )
    # pg_mount_of FOLDER: the mount that FOLDER is on or would be on. mountpoint also knows a bind mount, which stat does not.
    pg_mount_of() {
        local at=$1
        while [ "$at" != / ] && ! mountpoint -q -- "$at"; do at=$(dirname -- "$at"); done
        echo "$at"
    }
    pg_mount_inside() {     # pg_mount_inside FOLDER: a mount below FOLDER, or nothing
        local at
        while read -r at; do
            printf -v at '%b' "${at//\\/\\0}"           # the mount table writes a space as \040
            case "$at" in "$1"/*) echo "$at"; return ;; esac
        done <<< "$(awk '{ print $5 }' /proc/self/mountinfo)"
    }
    pg_behind_links() {     # pg_behind_links FOLDER: every place outside that a link leads to, one per line
        local real
        real=$(realpath -m -- "$1")
        [ "$real" = "$1" ] || echo "$real"
        [ ! -d "$1" ] || find "$1/" -type l ! -xtype f -exec realpath -m -- {} +       # pg_wal, tablespaces
    }
    # pg_shared_data MAJOR FOLDER: why FOLDER, that version's spoolwarden data, may hold another cluster's data too; nothing
    # when no other cluster, running or stopped, has its data folder there, above it or inside it.
    pg_shared_data() {
        local etc=${PG_ETC:-/etc/postgresql} real clusters conf folder name version other advice
        real=$(realpath -m -- "$2")
        if ! clusters=$(find -L "$etc/" -mindepth 3 -maxdepth 3 -name postgresql.conf); then
            echo "its data folder is $2, and the other clusters in $etc could not be listed. Nothing was deleted there."
            return
        fi
        while IFS= read -r conf; do
            folder=${conf%/*}; name=${folder##*/}; version=${folder%/*}; version=${version##*/}
            [ "$version/$name" != "$1/spoolwarden" ] && [ -n "$conf" ] || continue
            other=$(pg_conftool -s "$version" "$name" show data_directory 2>/dev/null </dev/null) || other=""
            case "$other" in
                /*) other=$(realpath -m -- "$other") ;;
                *) echo "its data folder is $2, and the one of PostgreSQL cluster $version/$name cannot be read from $conf. Nothing was deleted there."
                   return ;;
            esac
            if [ "$real" -ef "$other" ] || [[ "${real%/}/" == "${other%/}/"* || "${other%/}/" == "${real%/}/"* ]]; then
                advice="Correct data_directory in $etc/$1/spoolwarden/postgresql.conf."
                case "$version/$name" in
                    "$1"/spoolwarden*) advice="If $folder is only a copy of Spoolwarden's settings, remove that copy. If not: $advice" ;;
                esac
                echo "its data folder $2 is, contains or lies inside $other, the data folder of PostgreSQL cluster $version/$name. Nothing was deleted there. $advice"
                return
            fi
        done <<< "$clusters"
    }
    # A disk mounted at the data folder itself: the folder cannot be deleted while it is mounted, and it is the administrator's.
    pg_empty_mount() { [ -n "$1" ] && mountpoint -q -- "$1" && pg_empty_folder "$1"; }
    pg_empty_folder() {     # nothing but the file system's own lost+found is in it
        local found
        found=$(find "$1/" -mindepth 1 -maxdepth 1 ! -name lost+found) && [ -z "$found" ]
    }
    pg_run_drop() {         # pg_run_drop MAJOR
        if command -v pg_dropcluster >/dev/null 2>&1; then
            # systemctl cannot disable a masked unit (the link would stay, with nine lines of advice): our mask goes first
            local mask="${CONTROL_DIR:-/run/systemd/system.control}/postgresql@$1-spoolwarden.service"
            if grep -qsxF -- "$mask" "${PURGE_RUN_DIR:-/nonexistent}/held" && [ -L "$mask" ]; then
                rm -f -- "$mask"
                systemctl daemon-reload 2>/dev/null || true
            fi
            pg_dropcluster --stop "$1" spoolwarden || true      # what is left says whether it worked, not its status
        fi
    }
    # pg_fit_by_hand, for pg_drop: makes the words in $by_hand fit $data as it is now.
    pg_fit_by_hand() {
        if mountpoint -q -- "$data"; then               # files of others may lie under it
            by_hand=${by_hand/"$drop"/"unmount $data and purge again"}
        elif [ -e "$data" ] && pg_empty_folder "$data"; then    # the command refuses a folder of root's, as a mount point often is
            by_hand=${by_hand/"$drop"/"remove the empty folder $data and $drop"}
        fi
    }
    # pg_drop MAJOR: drops that version's spoolwarden cluster. It fails, and says why, unless the data is proven gone: the
    # command also ends with 0 when it could not delete the data, and the data folder may be anywhere.
    pg_drop() {
        local conf="${PG_ETC:-/etc/postgresql}/$1/spoolwarden" data mount links folder shared missing="" by_hand noted gone here empty="" advice inside="" again="" again_drop="" drop version signal own others
        if ! command -v pg_dropcluster >/dev/null 2>&1 || ! command -v pg_conftool >/dev/null 2>&1; then
            missing="PostgreSQL's commands are missing: install the package postgresql-common, then purge again"
        fi
        by_hand=${missing:-"When its data is deleted, run: pg_dropcluster $1 spoolwarden"}
        drop="run: ${by_hand##*run: }"                  # that command: it deletes the data folder with all that is in it
        if ! pg_record_ok "$1"; then
            if [ ! -e "$conf/postgresql.conf" ] && [ ! -L "$conf/postgresql.conf" ]; then
                # The settings were dropped by hand, as the words below say. Nothing is dropped or deleted on the word of such a record.
                folder="${PG_VAR:-/var/lib/postgresql}/$1/spoolwarden"
                if [ -e "$folder" ] && ! pg_empty_mount "$folder"; then
                    pg_left "$1" "it could not be removed completely. Check its data first, in $folder.${missing:+ $missing.}"
                    return 1
                fi
                UNNAMED_PG="$UNNAMED_PG $1"
                UNSEEN="$UNSEEN The database was not found: it may still be in another folder or on another disk."
                return 0
            fi
            data=$(pg_conftool -s "$1" spoolwarden show data_directory 2>/dev/null) || data=""
            case "$data" in
                /*) data=$(realpath -ms -- "$data")
                    shared=$(pg_shared_data "$1" "$data")
                    if [ -n "$shared" ]; then           # no word here may lead to the other cluster's data being deleted
                        pg_left "$1" "$shared Warning: do not empty that folder, and do not drop this cluster by hand before that is settled: it may hold another cluster's data. Its record $conf/$PG_MARKER is empty, is a link or is reached through one, too: put the real folder and file back in their place, then purge again."
                        return 1
                    fi
                    pg_fit_by_hand ;;
            esac
            by_hand=${by_hand/"$drop"/"$drop. Then purge again"}
            by_hand=${by_hand/When its data is deleted/When that folder is gone or empty}
            pg_left "$1" "its record $conf/$PG_MARKER is empty, is a link or is reached through one, and no data was deleted. Put the real folder and file back in their place, then purge again. If that cannot be done, check its data folder${data:+ $data} by hand. $by_hand"
            return 1
        fi
        noted=$(pg_marker_value "$1" data_folder)       # an earlier purge saw the data there
        gone=$(pg_marker_value "$1" data_gone)
        if [ -e "$conf/postgresql.conf" ] || [ -L "$conf/postgresql.conf" ]; then
            data=$(pg_conftool -s "$1" spoolwarden show data_directory 2>/dev/null) || data=""
            case "$data" in
                /*) data=$(realpath -ms -- "$data") ;;
                *) pg_left "$1" "its data folder cannot be read from $conf/postgresql.conf. $by_hand"; return 1 ;;
            esac
            shared=$(pg_shared_data "$1" "$data")
            if [ -n "$shared" ]; then pg_left "$1" "$shared"; return 1; fi
            links=$(pg_behind_links "$data")
            if [ -n "$links" ]; then
                if [ -e "$data" ] && [ ! -f "$data/PG_VERSION" ] && ! pg_empty_folder "$data"; then
                    by_hand="The files there are not from this cluster: move them away, then purge again${missing:+. $missing}"
                else                                    # files of others may lie beside the data
                    by_hand=${by_hand/When its data is deleted/When that folder is gone or empty}
                fi
                pg_left "$1" "its data in $data is behind a link, and a purge deletes nothing there. $by_hand. The data is in:"
                printf '%s\n' "$links" | sed 's/^/  /'
                return 1
            fi
            here=$(pg_mount_of "$data")
            pg_fit_by_hand
            if [ -n "$(pg_marker_value "$1" settings_gone)" ]; then     # installed again after an earlier purge
                noted="" gone="" again="settings_gone|inside_mount"
            fi
            mount=$(pg_marker_value "$1" data_mount)
            if [ ! -e "$data" ] || pg_empty_folder "$data"; then empty=1; fi
            if [ -n "$gone" ] && [ -n "$empty" ]; then
                :
            elif [ -n "$gone" ]; then
                pg_left "$1" "its data was deleted by an earlier purge. The files that are in $data now came later, and nothing there was deleted. Move them away, and the next purge finishes.${missing:+ $missing.}"
                return 1
            elif [ -n "$noted" ] && [ -n "$empty" ]; then       # not there is not gone: nobody saw it being deleted
                pg_left "$1" "its data is not found, and nothing was deleted. Is the disk mounted? An earlier purge saw it in $noted, on the disk mounted at $mount ($(pg_marker_value "$1" data_id)). Bring that disk or folder back, then purge again. $by_hand"
                return 1
            elif [ -n "$noted" ]; then                  # only the folder that the earlier purge saw may be deleted
                if ! pg_same_folder "$1" "$data"; then
                    if [ -z "$(pg_marker_value "$1" data_id)" ]; then
                        advice="The note of that purge does not say enough about it."
                    elif [ "$here" != "$mount" ] && [ "$mount" = / ]; then
                        advice="Its data was there before a disk was mounted at $here: unmount that disk, then purge again."
                    elif [ "$here" != "$mount" ]; then
                        advice="Its data was on the disk at $mount: mount that disk, then purge again."
                    else
                        advice="Another disk may be mounted at $here, or the folder was copied, restored or replaced: bring the first one back, then purge again."
                    fi
                    pg_left "$1" "nothing proves that $data is still the folder with its data that an earlier purge saw, and nothing there was deleted. $advice If that cannot be done, check the files in that folder by hand and move away what you need. ${by_hand/When its data is deleted/When that folder is gone or empty}"
                    return 1
                fi
            elif [ -n "$empty" ]; then
                pg_left "$1" "its data is not in $data. Is the disk mounted? $by_hand"
                return 1
            elif [ ! -f "$data/PG_VERSION" ]; then
                pg_left "$1" "its data is not in $data. The files in that folder are not from this cluster, and nothing there was deleted. Move them away, then purge again. If its data is on a disk that is not mounted, mount that disk first.${missing:+ $missing.}"
                return 1
            else                                        # the first purge: the folder must be this cluster's
                read -r version < "$data/PG_VERSION" || true
                advice=""
                if [ "$version" != "$1" ]; then
                    advice="its PG_VERSION does not say $1"
                elif [ -z "$(pg_system_id "$data")" ]; then
                    advice="its global/pg_control cannot be read"
                fi
                if [ -n "$advice" ]; then
                    pg_left "$1" "nothing proves that $data is its data folder: $advice. Nothing there was deleted. Check data_directory in $conf/postgresql.conf and the files in that folder by hand. ${by_hand/When its data is deleted/When that folder is gone or empty}"
                    return 1
                fi
                if ! pg_note_data "$1" "$data" "$here" "$again"; then
                    pg_left "$1" "$conf/$PG_MARKER could not be written. Its data is in $data."
                    return 1
                fi
            fi
            [ -n "$empty" ] || inside=$(pg_mount_inside "$data")
            if [ -n "$inside" ]; then                   # the drop would delete the files there too
                pg_note "$1" "inside_mount" "inside_mount=$inside" || true
                pg_left "$1" "a disk is mounted at $inside, inside its data folder, and nothing was deleted. Check what is on it and unmount it, then purge again."
                return 1
            fi
        else
            again_drop=1                                # other settings may be left
            data=$noted                                 # the cluster was dropped before: no data is deleted without settings
            here=$(pg_marker_value "$1" data_mount)
            # this purge marked it and was cut off after the drop: the data is gone from the mount it was on
            if [ -z "$gone" ] && [ "${GOING_ON:-0}" -eq 1 ] && [ -n "$noted" ] \
                    && grep -qsF "being removed: cluster $1/spoolwarden" "${REMOVED_MARK:-}" \
                    && { [ ! -e "$noted" ] || pg_empty_folder "$noted"; } && [ "$(pg_mount_of "$noted")" = "$here" ]; then
                gone=1
            fi
            if [ -z "$gone" ]; then                     # nobody saw the data go: the closing words must not say so
                UNSEEN="$UNSEEN The database was not found: it may still be ${noted:+in $noted on a disk that is not mounted, }in another folder or on another disk."
            fi
        fi
        if [ -e "$conf/postgresql.conf" ] && [ -z "$gone" ]; then
            # shellcheck disable=SC2064
            for signal in HUP INT TERM; do trap "pg_cut_off $signal $1 $(printf '%q %q' "$data" "$here")" "$signal"; done
            if [ -n "$(pg_system_id "$data")" ]; then
                # STEP cluster-drop
                pg_run_drop "$1"
            else                                        # half deleted, or emptied and used for something else
                own=$(pg_names own "$data" | tr '\0' ' ')
                others=$(pg_names other "$data" | while IFS= read -r -d '' folder; do printf '  %q\n' "$folder"; done)
                pg_remove_known "$data" || true
                if [ -n "$others" ]; then
                    advice="its data is not in $data, and nothing there was deleted"
                    if [ -n "$own" ]; then
                        advice="what was left of its data in $data was deleted"
                        if [ -n "$(pg_names own "$data" | tr '\0' ' ')" ]; then
                            advice="what is left of its data in $data could not be removed completely"
                        elif ! pg_note "$1" "data_gone" "data_gone=1"; then
                            advice="$advice, but that could not be noted in $conf/$PG_MARKER"
                        fi
                    fi
                    trap - HUP INT TERM
                    pg_left "$1" "$advice. These files there are not PostgreSQL's and stay. Move them away, then purge again:"
                    printf '%s\n' "$others"
                    return 1
                fi
            fi
            # STEP drop-noted
            if pg_note_gone "$1" "$data" "$here"; then gone=1; fi
            trap - HUP INT TERM
            if [ -z "$gone" ] && { [ ! -e "$data" ] || pg_empty_folder "$data"; }; then
                pg_left "$1" "its data is no longer in $data, but that could not be noted in $conf/$PG_MARKER, or its disk went away. Purge again when the cause is gone."
                return 1
            fi
        fi
        if pg_empty_mount "$data"; then
            # The command keeps all settings when it cannot delete the data folder. Without postgresql.conf it removes the rest.
            (if pg_enter "$(pg_etc_real)/$1/spoolwarden"; then pg_remove_own postgresql.conf; fi)
            pg_run_drop "$1"
            echo "Left $data: it is an empty mount and belongs to the administrator."
        elif [ ! -e "$data" ] || pg_empty_folder "$data"; then
            # the settings, and the empty folder; after an ordinary drop there is nothing left to do
            if [ -n "$again_drop" ] || [ -e "$conf/postgresql.conf" ]; then pg_run_drop "$1"; fi
        fi
        for folder in "$data" "${PG_VAR:-/var/lib/postgresql}/$1/spoolwarden"; do
            if [ -n "$folder" ] && [ -e "$folder" ] && ! pg_empty_mount "$folder"; then
                pg_left "$1" "it could not be removed completely. Check its data first, in $folder.${missing:+ $missing.}"
                return 1
            fi
        done
        if [ -e "$conf/postgresql.conf" ] || [ -L "$conf/postgresql.conf" ]; then
            pg_left "$1" "it could not be removed completely. Its data is gone, its settings are in $conf."
            return 1
        fi
        pg_note "$1" "settings_gone" "settings_gone=1" || true
        inside=$(pg_marker_value "$1" inside_mount)
        [ -z "$inside" ] || UNSEEN="$UNSEEN Files on the disk that was mounted at $inside were not deleted."
    }
    pg_other_clusters() {   # every cluster on the machine that is not marked as Spoolwarden's, as MAJOR/NAME
        local f
        for f in "${PG_ETC:-/etc/postgresql}"/*/*/postgresql.conf; do
            [ -e "$f" ] || continue
            f=${f%/postgresql.conf}
            [ "${f##*/}" = spoolwarden ] && [ -f "$f/$PG_MARKER" ] || echo "$(basename -- "${f%/*}")/${f##*/}"
        done
    }
    pg_apt_remove() { DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout="${DPKG_LOCK_TIMEOUT:-300}" remove -y -q "$@" </dev/null; }
    pg_still_installed() {  # pg_still_installed PACKAGE...: those that are there; all of them when nothing can tell
        local p state
        for p in "$@"; do
            state=unknown
            if command -v dpkg-query >/dev/null 2>&1; then
                state=$(dpkg-query -W -f '${db:Status-Status}' "$p" 2>/dev/null) || state=""
            fi
            case "$state" in "" | not-installed | config-files) ;; *) printf ' %s' "$p" ;; esac
        done
    }
    # pg_mark_removed MAJOR: that database is gone, so a purge cut off from here on finishes without checking it.
    pg_mark_removed() {
        install -d -m 0755 "${EXPORT_TRUST_DIR:?}"
        echo "the database of cluster $1/spoolwarden was removed by this purge at $(date -u +%Y-%m-%dT%H:%M:%SZ)" \
            >> "$REMOVED_MARK"
    }
    PG_MARKER=.fk-installed                             # the record of our cluster, its packages and its data folder
    KIT_PG_PKGS=""
    GONE_PG=""                                          # the versions whose spoolwarden cluster is gone
    UNNAMED_PG=""                                       # those of them without a record that can be used: it names no packages
    for v in $PG_MAJORS; do
        if [ -f "${PG_ETC:-/etc/postgresql}/$v/spoolwarden/$PG_MARKER" ]; then
            packages=""
            if pg_record_ok "$v"; then packages=$(pg_marker_value "$v" installed_packages); fi
            for p in $packages; do
                case "$p" in
                    "" | *[!a-z0-9.+-]*) continue ;;
                esac
                case "$KIT_PG_PKGS " in *" $p "*) continue ;; esac
                KIT_PG_PKGS="$KIT_PG_PKGS $p"
            done
            if pg_drop "$v"; then
                GONE_PG="$GONE_PG $v"
                # its start link, where the drop did not take it (it was not reached, or an earlier run was cut)
                rm -f -- "${SYSTEMD_DIR:-/etc/systemd/system}/multi-user.target.wants/postgresql@$v-spoolwarden.service"
                # STEP drop-marked
                [ "${NEEDS_PROOF:-0}${GOING_ON:-0}" = 00 ] || pg_mark_removed "$v"
            fi
            rm -f "${PG_COMMON_DIR:-/etc/postgresql-common}/createcluster.d/50-spoolwarden.conf"
        else
            echo "Left PostgreSQL cluster $v/spoolwarden: not installed by Spoolwarden (no $PG_MARKER marker)."
            if [ -e "${PG_ETC:-/etc/postgresql}/$v/spoolwarden/postgresql.conf" ]; then    # it may hold the Hub's data
                UNSEEN="$UNSEEN PostgreSQL cluster $v/spoolwarden is still there and may hold the data of the Hub; list what is left with: sudo pg_lsclusters."
            fi
        fi
    done
    if [ "${NEEDS_PROOF:-0}${GOING_ON:-0}" != 00 ] && [ -n "$LEFT_PG" ]; then    # it has to be checkable by the next purge
        hold_release
        intact=1
        for c in $LEFT_PG; do
            systemctl enable --now "postgresql@${c%/*}-spoolwarden.service" >/dev/null 2>&1 || true
            pg_wake "${c%/*}" || intact=0
        done
        # nothing was removed at all: the Hub is as it was, and the mark of a removal goes
        if [ "${GOING_ON:-0}" -eq 0 ] && [ -z "$GONE_PG" ] && [ "$intact" -eq 1 ]; then
            rm -f -- "${REMOVED_MARK:?}" "${FINISH:?}"
        fi
        # the Hub starts again only where its database can still be there
        hub_here=0
        [ -n "$GONE_PG" ] || hub_here=1
        hub_port=$(sed -n 's/.* port="\([0-9]*\)".*/\1/p' "${SETTINGS_DIR:-/nonexistent}/enterprise/database.xml" 2>/dev/null | head -n 1) || hub_port=""
        for c in $LEFT_PG; do
            [ -z "$hub_port" ] || [ "$(pg_show "${c%/*}" port)" != "$hub_port" ] || hub_here=1
        done
        [ "${GOING_ON:-0}" -eq 1 ] || [ "$hub_here" -eq 0 ] || start_again
        trap - EXIT
        echo "Nothing else was removed: PostgreSQL cluster$LEFT_PG is left, and with it the Hub's program, settings and record, so that it can be checked again. When it can be removed, run ./uninstall.sh --purge from the release file again, with the same proof."
        exit 1
    fi
    # STEP packages
    if [ -n "$LEFT_PG" ]; then                          # the cluster that is left needs them, the shared ones too
        [ -z "$KIT_PG_PKGS" ] || echo "Left the PostgreSQL packages:$KIT_PG_PKGS"
    elif [ -n "$KIT_PG_PKGS" ] && [ -n "$(pg_other_clusters)" ]; then
        echo "Left the PostgreSQL packages:$KIT_PG_PKGS. Other PostgreSQL clusters are on this machine: $(pg_other_clusters | paste -sd ' ')"
    elif [ -n "$KIT_PG_PKGS" ]; then
        # shellcheck disable=SC2086
        if ! pg_apt_remove $KIT_PG_PKGS; then
            # one that is gone and that apt-get no longer knows makes it refuse the others
            LEFT_PKGS=$(pg_still_installed $KIT_PG_PKGS)
            if [ -n "$LEFT_PKGS" ] && [ "$LEFT_PKGS" != "$KIT_PG_PKGS" ] && pg_apt_remove $LEFT_PKGS; then LEFT_PKGS=""; fi
            [ -z "$LEFT_PKGS" ] || echo "Left the PostgreSQL packages:$LEFT_PKGS"
        fi
    fi
    for v in $UNNAMED_PG; do                            # another cluster's record may have named them
        if [ -n "$LEFT_PG" ] || [ -z "$KIT_PG_PKGS" ] || [ -n "$(pg_still_installed "postgresql-$v")" ]; then
            echo "The PostgreSQL packages of cluster $v/spoolwarden stay: its record ${PG_ETC:-/etc/postgresql}/$v/spoolwarden/$PG_MARKER $(pg_record_fault "$v")."
        fi
    done
    if [ -z "$LEFT_PG$LEFT_PKGS" ]; then
        # STEP pg-files
        for v in $GONE_PG; do pg_own_files "$v" || true; done
    fi
    # STEP pg-rest
    rm -f "${TMPFILES_DIR:-/etc/tmpfiles.d}/spoolwarden-db.conf"
    rm -rf "${RUN_DB_DIR:-/run/spoolwarden-db}"
    if getent group spoolwarden-db >/dev/null 2>&1; then
        groupdel spoolwarden-db || true
    fi
    for d in "${SYSTEMD_DIR:-/etc/systemd/system}"/filament-kit*.service.d "${SYSTEMD_DIR:-/etc/systemd/system}"/spoolwarden-datastore-check.service.d "${SYSTEMD_DIR:-/etc/systemd/system}"/postgresql@*-spoolwarden.service.d; do
        [ -e "$d" ] || continue
        rm -rf "$d"
    done
    rm -f "${CREDSTORE_DIR:-/etc/credstore.encrypted}/spoolwarden-enterprise-master-key"
    rm -f "${CREDSTORE_DIR:-/etc/credstore.encrypted}/spoolwarden-enterprise-master-key.unusable"*
    rm -f "${CREDSTORE_DIR:-/etc/credstore.encrypted}/spoolwarden-enterprise-web-key"
    # what a key write that was cut off left beside them
    rm -f "${CREDSTORE_DIR:-/etc/credstore.encrypted}/spoolwarden-enterprise-master-key."*.tmp \
        "${CREDSTORE_DIR:-/etc/credstore.encrypted}/spoolwarden-enterprise-web-key."*.tmp
    systemctl daemon-reload 2>/dev/null || true
    # END enterprise-db purge
    # STEP release
    hold_release                                        # the database is gone: the units go next
    trap - EXIT
fi

# STEP units
for u in $UNITS; do
    if [ "$u" = spoolman.service ] && [ "$KIT_SPOOLMAN" -eq 0 ]; then
        continue
    fi
    systemctl disable --now "$u" 2>/dev/null || true
    rm -f "$SYSTEMD_DIR/$u"
done
systemctl daemon-reload 2>/dev/null || true
# STEP moonraker
rm -rf "$SYSTEMD_DIR/filament-kit-station.service.d" "$SYSTEMD_DIR/filament-kit-moonraker-inventory.service.d"
rm -f /etc/filament-kit-moonraker-inventory.json
# STEP run-folder
# BEGIN run-folder removal
# systemd leaves the helper's socket file behind when its unit stops. Only the helper's own two files go, then the empty folder.
if [ -d "$SETUP_RUN_DIR" ] && [ ! -L "$SETUP_RUN_DIR" ]; then
    if [ -S "$SETUP_RUN_DIR/setup.sock" ] && [ ! -L "$SETUP_RUN_DIR/setup.sock" ]; then rm -f "$SETUP_RUN_DIR/setup.sock"; fi
    if [ -f "$SETUP_RUN_DIR/job.log" ] && [ ! -L "$SETUP_RUN_DIR/job.log" ]; then rm -f "$SETUP_RUN_DIR/job.log"; fi
    rmdir "$SETUP_RUN_DIR" 2>/dev/null || true
fi
# END run-folder removal

systemctl daemon-reload
# STEP udev
# The station's udev rule. Its other system changes (brltty removed, ModemManager off, sleep masked,
# audio levels) are left as they are.
# (99-filament-kit-station.rules is its name before it was renamed to sort after the ops station's rule.)
if [ -f "${UDEV_RULE_FILES[0]}" ] || [ -f "${UDEV_RULE_FILES[1]}" ]; then
    rm -f "${UDEV_RULE_FILES[@]}"
    udevadm control --reload 2>/dev/null || true
fi
# The station user owns no data; its unit is gone, so it goes on every uninstall.
if id -u filament-kit-station >/dev/null 2>&1; then
    userdel filament-kit-station || true
fi

# STEP avahi
rm -f "$AVAHI_SERVICE"
systemctl reload avahi-daemon 2>/dev/null || true
rm -f /usr/local/bin/spoolwarden /usr/local/bin/filament-kit
# remote: the kit's own nginx and certbot files, as `modules disable remote` removes them: its routes (only files
# mcp-route wrote), its router conf and its deploy hook. nginx, certbot, the certificate (/etc/mcp-router/tls),
# mcp-route, its hook and other routes stay. While /etc/nginx/mcp.d holds routes the kit did not add (the owner's
# amazon and h2d routes), the router conf stays too: once the ops router is gone it is what serves them.
# STEP remote
# BEGIN remote-files removal
# Each file is moved aside, not deleted, until nginx accepts the configuration without it: when it does not (a conf of
# someone else's still names a kit route), every file is put back and nginx keeps running as before.
REMOTE_GONE=0
REMOTE_KEPT=$(mktemp -d)        # the removed files, under their own paths, until nginx has checked what is left
remote_aside() {
    if mkdir -p "$REMOTE_KEPT$(dirname "$1")" && mv -f "$1" "$REMOTE_KEPT$1"; then REMOTE_GONE=1; fi
}
KIT_ROUTES=""
if [ -f "$MCP_ROUTER_DIR/kit-routes" ]; then
    KIT_ROUTES=$(tr -s '[:space:]' ' ' < "$MCP_ROUTER_DIR/kit-routes")
    for n in $KIT_ROUTES; do
        case "$n" in *[!a-z0-9-]*|"") continue ;; esac
        # listed and carrying the kit's own marker. A listed name whose file has the old shared header ('written
        # by mcp-route', the ops router's) stays: the listing may be stale and the file the ops route put back.
        # Every apply of this kit rewrites its route with its marker, so the kit's own routes all carry it.
        if [ -f "$NGINX_DIR/mcp.d/$n.conf" ] && head -n 1 "$NGINX_DIR/mcp.d/$n.conf" \
                | grep -qF 'written by filament-kit mcp-route'; then
            remote_aside "$NGINX_DIR/mcp.d/$n.conf"
        fi
    done
    remote_aside "$MCP_ROUTER_DIR/kit-routes"
fi
# what is left in mcp.d is not the kit's (listed or not)
OTHER_ROUTES=""
for f in "$NGINX_DIR"/mcp.d/*.conf; do
    [ -f "$f" ] || continue
    OTHER_ROUTES="$OTHER_ROUTES $(basename "$f" .conf)"
done
REMOTE_FILES=(/etc/letsencrypt/renewal-hooks/deploy/filament-kit "$SYSTEMD_DIR/nginx.service.d/filament-kit-pair.conf")
if [ -z "$OTHER_ROUTES" ]; then
    REMOTE_FILES=("$NGINX_DIR/conf.d/filament-kit-router.conf" "${REMOTE_FILES[@]}")
elif [ -f "$NGINX_DIR/conf.d/filament-kit-router.conf" ]; then
    echo "Remote: kept the kit's router conf $NGINX_DIR/conf.d/filament-kit-router.conf: it serves the other"
    echo "routes in $NGINX_DIR/mcp.d (${OTHER_ROUTES# }). Remove it by hand once nothing needs them."
fi
for f in "${REMOTE_FILES[@]}"; do
    if [ -e "$f" ]; then remote_aside "$f"; fi
done
if [ "$REMOTE_GONE" -eq 1 ]; then
    systemctl daemon-reload 2>/dev/null || true    # the nginx start-check drop-in may be gone
    if command -v nginx >/dev/null 2>&1 && ! nginx -t -q 2>/dev/null; then
        (cd "$REMOTE_KEPT" && find . -type f) | while IFS= read -r kept; do
            mkdir -p "$(dirname "${kept#.}")" && mv -f "$REMOTE_KEPT${kept#.}" "${kept#.}"
        done
        systemctl daemon-reload 2>/dev/null || true
        echo "Remote: nginx did not accept its configuration without Spoolwarden's files, so they were put back"
        echo "and nginx runs as before. Check it with: sudo nginx -t; then remove those files by hand."
    else
        if command -v nginx >/dev/null 2>&1 && systemctl is-active -q nginx; then
            systemctl reload nginx || true
        fi
        echo "Removed the kit's own remote files. nginx, certbot, the certificate in $MCP_ROUTER_DIR and"
        echo "mcp-route were left; remove them with apt and rm if nothing else uses them."
    fi
fi
rm -rf "$REMOTE_KEPT"
# END remote-files removal
# The local label reader (local_intake) has its own unit and prefix: its own uninstaller removes them, from the release
# folder the kit kept, before /opt/filament-kit (which holds that folder and its record) goes. The version is read as
# digits and dots only, so the path stays inside the root-owned store.
# STEP reader
LI_STORE=/opt/filament-kit/local-intake
if [ -f "$LI_STORE/installed.json" ]; then
    LI_VER=$(sed -n 's/.*"version": *"\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)".*/\1/p' "$LI_STORE/installed.json" | head -n 1)
    # the reader under its current name, or under the old one (the kit that installed it may be older)
    LI_FOUND=0
    for LI_NAME in spoolwarden-vision filament-kit-vision; do
        LI_SH="$LI_STORE/$LI_VER/$LI_NAME-$LI_VER/install/$LI_NAME.sh"
        if [ -n "$LI_VER" ] && [ -f "$LI_SH" ]; then
            LI_FOUND=1
            bash "$LI_SH" --uninstall --prefix "/opt/$LI_NAME" \
                || echo "The local label reader's uninstaller failed: its unit and /opt/$LI_NAME may be left."
            break
        fi
    done
    if [ "$LI_FOUND" -eq 0 ]; then
        echo "The local label reader's uninstaller was not found: its unit and /opt/spoolwarden-vision (or"
        echo "/opt/filament-kit-vision) may be left."
    fi
fi
# STEP program
rm -rf /opt/filament-kit
if [ "$KIT_SPOOLMAN" -eq 1 ]; then
    rm -rf /opt/spoolman /opt/spoolman.new /opt/spoolman.old "$SYSTEMD_DIR/spoolman.service.d"
    REMOVED="Spoolwarden and Spoolman"
    KEPT_SPOOLMAN=" /var/lib/spoolman"
else
    echo "Left the Spoolman the kit did not install: its program, unit, settings, data and user."
    REMOVED="Spoolwarden"
    KEPT_SPOOLMAN=""
fi

# STEP purge-data
if [ "$PURGE" -eq 1 ]; then
    rm -rf /etc/filament-kit /etc/filament-kit-station /var/lib/filament-kit /var/lib/filament-kit-web /var/lib/filament-kit-station /var/backups/filament-kit
    rm -rf "${AUTHORITY_DIR:-/etc/spoolwarden-authority}"   # the database mode record and its locks

    # the local label reader's data, under its current and its old name
    rm -rf /var/lib/spoolwarden-vision /var/lib/filament-kit-vision
    rm -rf /var/lib/spoolwarden-inventory
    # run folders that outlive their services (stopped above): the listener's start secret, the writer locks and the
    # empty mount point of the command line's credentials
    rm -rf /run/spoolwarden-listener /run/spoolwarden-inventory /run/spoolwarden-cli
    # a conversion's copies of the sources, database dump and secrets: a stopped run's snapshot and what abandon kept
    rm -rf /var/lib/spoolwarden-conversion
    rm -rf /var/lib/spoolwarden-authority-archive      # the sources a conversion moved away
    if [ "$KIT_SPOOLMAN" -eq 1 ]; then
        rm -rf /var/lib/spoolman
    fi
    rm -f "$TMPFILES_DIR/${SETUP_RUN_DIR##*/}.conf"         # the rule that makes the helper's run folder at boot
    # the certbot timer pin (remote.acme_window) is a setting of the kit's
    if [ -f "$SYSTEMD_DIR/certbot.timer.d/acme-window.conf" ]; then
        rm -f "$SYSTEMD_DIR/certbot.timer.d/acme-window.conf"
        rmdir "$SYSTEMD_DIR/certbot.timer.d" 2>/dev/null || true
        systemctl daemon-reload 2>/dev/null || true
    fi
    # STEP users
    KIT_USERS="filament-kit filament-kit-web spoolwarden-inventory"
    if [ "$KIT_SPOOLMAN" -eq 1 ]; then
        KIT_USERS="$KIT_USERS spoolman"
    fi
    KIT_USERS="$KIT_USERS spoolwarden-vision filament-kit-vision"   # the local label reader's, under either name
    for u in $KIT_USERS; do
        if id -u "$u" >/dev/null 2>&1; then
            userdel "$u" || true
        fi
    done
    # an earlier purge removed the record of a database it did not find (none where the mark says what it removed)
    if [ -z "$HAD_SETTINGS$GONE_PG$LEFT_PG" ] && [ "${GOING_ON:-0}" -eq 0 ]; then
        UNSEEN="$UNSEEN No settings or database of it were found here: data that an earlier purge did not find may still be there."
    fi
    # STEP mark-removed
    if [ -z "$LEFT_PG" ]; then                          # nothing is left that a later purge would have to check
        rm -f "${REMOVED_MARK:-}" "${FINISH:-}" ${FINISH:+"$FINISH.new"}
        if [ -n "${PURGE_RUN_DIR:-}" ]; then rm -f -- "$PURGE_RUN_DIR/running"; rmdir "$PURGE_RUN_DIR" 2>/dev/null || true; fi
        rmdir "${EXPORT_TRUST_DIR:-/nonexistent}" 2>/dev/null || true
    fi
    ALL_DATA=", including all data"                     # only where this purge or an earlier one saw the data go
    [ -z "$UNSEEN" ] || ALL_DATA=""
    if [ -n "$LEFT_PG" ]; then
        echo "$REMOVED removed, but not all data: PostgreSQL cluster$LEFT_PG is left.$UNSEEN When it can be removed, run ./uninstall.sh --purge from the release file again."
    elif [ -n "$LEFT_PKGS" ]; then
        echo "$REMOVED removed$ALL_DATA, but not the PostgreSQL packages:$LEFT_PKGS.$UNSEEN When apt-get works again, run ./uninstall.sh --purge from the release file again."
    else
        echo "$REMOVED removed$ALL_DATA.$UNSEEN"
    fi
else
    echo "$REMOVED removed."
    KEPT_PG=""
    for v in $PG_MAJORS; do
        KEPT_PG="$KEPT_PG postgresql:$v/spoolwarden"
    done
    echo "Kept: /etc/filament-kit /etc/filament-kit-station /var/lib/filament-kit /var/lib/filament-kit-web$KEPT_SPOOLMAN /var/backups/filament-kit$KEPT_PG"
    if [ -d /var/lib/spoolwarden-inventory ]; then
        echo "Kept native inventory: /var/lib/spoolwarden-inventory"
    fi
    if [ -d /var/lib/spoolwarden-conversion ]; then
        echo "Kept copies of a database conversion, which may hold secrets: /var/lib/spoolwarden-conversion"
    fi
    if [ -d /var/lib/spoolwarden-authority-archive ]; then
        echo "Kept the files a database conversion replaced: /var/lib/spoolwarden-authority-archive"
    fi
    echo "Run again with --purge to delete them too."
    if [ -e "${MODE_RECORD:-}" ]; then
        echo "To install again, run this one line:"
        echo "  curl -fsSLO https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh"
        echo "(or, if you have the release file, sudo ./install.sh in it). The install binds to the kept database record"
        echo "($MODE_RECORD) and uses the same data."
        [ "$NEEDS_PROOF" -eq 0 ] || echo "A later --purge needs that install, to check a backup."
    fi
fi
if [ -n "$REMOTE_DBA_DROP" ]; then
    printf '\nRemote Enterprise PostgreSQL database was not modified. Ask your DBA to run:\n\n%s\n' "$REMOTE_DBA_DROP"
    STAY_PKGS=$(dpkg-query -W -f '${Status}|${Package}\n' 'postgresql*' 2>/dev/null \
        | sed -n 's/^install ok installed|//p' | paste -sd ' ') || STAY_PKGS=""   # this machine's PostgreSQL packages
    if [ -n "$STAY_PKGS" ]; then
        printf '\nThese PostgreSQL packages stay on this machine: %s\nIf nothing else here uses them: sudo apt-get remove %s\n' \
            "$STAY_PKGS" "$STAY_PKGS"
    fi
fi
[ -z "$LEFT_PG$LEFT_PKGS" ] || exit 1
