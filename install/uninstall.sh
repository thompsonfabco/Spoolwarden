#!/usr/bin/env bash
# Remove Spoolwarden, its inventory and its station (and a Spoolman the kit installed before 0.8). Run as root: sudo ./uninstall.sh
# Keeps settings (/etc/filament-kit), data (/var/lib/filament-kit, /var/lib/spoolman),
# any local Enterprise PostgreSQL cluster (`spoolwarden`) and backups (/var/backups/filament-kit) unless --purge.
set -euo pipefail

# ---- Configuration ----
FK_OPT=/opt/filament-kit
FK_VENV="$FK_OPT/venv"
SYSTEMD_DIR=${SYSTEMD_DIR:-/etc/systemd/system}
AVAHI_SERVICE=/etc/avahi/services/filament-kit.service
TMPFILES_DIR=${TMPFILES_DIR:-/etc/tmpfiles.d}
CREDSTORE_DIR=${CREDSTORE_DIR:-/etc/credstore.encrypted}
RUN_DB_DIR=${RUN_DB_DIR:-/run/spoolwarden-db}
PG_ETC=${PG_ETC:-/etc/postgresql}
PG_COMMON_DIR=${PG_COMMON_DIR:-/etc/postgresql-common}
SPOOLMAN_OPT=${SPOOLMAN_OPT:-/opt/spoolman}
SPOOLMAN_UNIT=${SPOOLMAN_UNIT:-$SYSTEMD_DIR/spoolman.service}
DPKG_LOCK_TIMEOUT=300
NGINX_DIR=${NGINX_DIR:-/etc/nginx}                      # nginx's settings: Spoolwarden's router conf and routes
MCP_ROUTER_DIR=${MCP_ROUTER_DIR:-/etc/mcp-router}       # the list of Spoolwarden's own routes

UDEV_RULE_FILES=(
    /etc/udev/rules.d/99-zz-filament-kit-station.rules
    /etc/udev/rules.d/99-filament-kit-station.rules
)

PURGE=0
case "${1:-}" in
    "") ;;
    --purge) PURGE=1 ;;
    *) echo "usage: sudo ./uninstall.sh [--purge]" >&2; exit 2 ;;
esac

[ "$(id -u)" -eq 0 ] || { echo "error: run as root: sudo ./uninstall.sh" >&2; exit 1; }

if [ "$PURGE" -eq 1 ]; then
    echo "--purge deletes ALL spool data, settings, paired phones and backups."
    answer=""
    read -r -p "Type 'purge' to confirm: " answer || true
    [ "$answer" = purge ] || { echo "Cancelled; nothing removed."; exit 1; }
fi

# BEGIN foreign-spoolman check
# A Spoolman the kit did not install is someone's, wherever its program is: its program, unit, data and user all stay. The
# kit's own has the marker (from its first release); a unit's Description= line is not proof, as in executor._retire_spoolman.
KIT_SPOOLMAN=1
if [ ! -f "$SPOOLMAN_OPT/.fk-installed" ] && { [ -d "$SPOOLMAN_OPT" ] || [ -f "$SPOOLMAN_UNIT" ]; }; then
    KIT_SPOOLMAN=0
fi
# END foreign-spoolman check

# Every unit of every module, from the installed program; the list below if it is already gone.
UNITS=""
if [ -x "$FK_VENV/bin/filament-kit" ]; then
    # one per line; `for u in $UNITS` splits on newlines too
    UNITS=$("$FK_VENV/bin/filament-kit" modules units 2>/dev/null) || UNITS=""
fi
if [ -z "$UNITS" ]; then
    UNITS="filament-kit-setup.socket filament-kit-setup@.service filament-kit-setup-job@.service filament-kit-setup-apply.service filament-kit-web.service filament-kit-station.service filament-kit-station-pair.path filament-kit-station-pair.service filament-kit-station-ota.path filament-kit-station-ota.service filament-kit-build.path filament-kit-build.service filament-kit-library.timer filament-kit-library.service filament-kit-backup.timer filament-kit-backup.service filament-kit-update.timer filament-kit-update.service filament-kit-egress.timer filament-kit-egress.service filament-kit-db-maint.timer filament-kit-db-maint.service filament-kit-ldap-sync.timer filament-kit-ldap-sync.service filament-kit.service spoolman.service"
    UNITS="$UNITS filament-kit-moonraker-inventory.service filament-kit-inventory.service filament-kit-datastore-check.service"
fi
for u in $UNITS; do
    if [ "$u" = spoolman.service ] && [ "$KIT_SPOOLMAN" -eq 0 ]; then
        continue
    fi
    systemctl disable --now "$u" 2>/dev/null || true
    rm -f "$SYSTEMD_DIR/$u"
done
rm -rf "$SYSTEMD_DIR/filament-kit-station.service.d" "$SYSTEMD_DIR/filament-kit-moonraker-inventory.service.d"
rm -f /etc/filament-kit-moonraker-inventory.json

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
for d in "${PG_ETC:-/etc/postgresql}"/*/spoolwarden; do
    [ -d "$d" ] || continue
    ver=$(basename "$(dirname "$d")")
    case "$ver" in *[!0-9]*|"") continue ;; esac
    PG_MAJORS="$PG_MAJORS $ver"
done
for v in $PG_MAJORS; do
    systemctl disable --now "postgresql@${v}-spoolwarden.service" 2>/dev/null || true
done
# END enterprise-db check

systemctl daemon-reload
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

rm -f "$AVAHI_SERVICE"
systemctl reload avahi-daemon 2>/dev/null || true
rm -f /usr/local/bin/spoolwarden /usr/local/bin/filament-kit
# remote: the kit's own nginx and certbot files, as `modules disable remote` removes them: its routes (only files
# mcp-route wrote), its router conf and its deploy hook. nginx, certbot, the certificate (/etc/mcp-router/tls),
# mcp-route, its hook and other routes stay. While /etc/nginx/mcp.d holds routes the kit did not add (the owner's
# amazon and h2d routes), the router conf stays too: once the ops router is gone it is what serves them.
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

if [ "$PURGE" -eq 1 ]; then
    rm -rf /etc/filament-kit /etc/filament-kit-station /var/lib/filament-kit /var/lib/filament-kit-web /var/lib/filament-kit-station /var/backups/filament-kit
    rm -rf "${AUTHORITY_DIR:-/etc/filament-kit-authority}"   # the database mode record and its locks (DB-01-T02)
    # BEGIN enterprise-db purge
    # Local Enterprise PostgreSQL cluster: drop ONLY clusters with the .fk-installed marker and remove ONLY the
    # packages recorded in that marker as installed by Spoolwarden (design §15.3).
    KIT_PG_PKGS=""
    for v in $PG_MAJORS; do
        MARKER="${PG_ETC:-/etc/postgresql}/$v/spoolwarden/.fk-installed"
        if [ -f "$MARKER" ]; then
            PKGS_LINE=$(sed -n 's/^installed_packages=//p' "$MARKER" | head -n 1)
            for p in $PKGS_LINE; do
                case "$p" in
                    "" | *[!a-z0-9.+-]*) continue ;;
                esac
                KIT_PG_PKGS="$KIT_PG_PKGS $p"
            done
            if command -v pg_dropcluster >/dev/null 2>&1; then
                pg_dropcluster --stop "$v" spoolwarden || true
            fi
            rm -f "${PG_COMMON_DIR:-/etc/postgresql-common}/createcluster.d/50-spoolwarden.conf"
        else
            echo "Left PostgreSQL cluster $v/spoolwarden: not installed by Spoolwarden (no .fk-installed marker)."
        fi
    done
    if [ -n "$KIT_PG_PKGS" ] && command -v apt-get >/dev/null 2>&1; then
        # shellcheck disable=SC2086
        DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout="${DPKG_LOCK_TIMEOUT:-300}" remove -y -q $KIT_PG_PKGS </dev/null || true
    fi
    rm -f "${TMPFILES_DIR:-/etc/tmpfiles.d}/spoolwarden-db.conf"
    rm -rf "${RUN_DB_DIR:-/run/spoolwarden-db}"
    if getent group spoolwarden-db >/dev/null 2>&1; then
        groupdel spoolwarden-db || true
    fi
    for d in "${SYSTEMD_DIR:-/etc/systemd/system}"/filament-kit*.service.d "${SYSTEMD_DIR:-/etc/systemd/system}"/postgresql@*-spoolwarden.service.d; do
        [ -e "$d" ] || continue
        rm -rf "$d"
    done
    rm -f "${CREDSTORE_DIR:-/etc/credstore.encrypted}/spoolwarden-enterprise-master-key"
    systemctl daemon-reload 2>/dev/null || true
    # END enterprise-db purge

    # the local label reader's data, under its current and its old name
    rm -rf /var/lib/spoolwarden-vision /var/lib/filament-kit-vision
    rm -rf /var/lib/spoolwarden-inventory
    if [ "$KIT_SPOOLMAN" -eq 1 ]; then
        rm -rf /var/lib/spoolman
    fi
    rm -f "$TMPFILES_DIR/filament-kit-setup.conf"
    # the certbot timer pin (remote.acme_window) is a setting of the kit's
    if [ -f "$SYSTEMD_DIR/certbot.timer.d/acme-window.conf" ]; then
        rm -f "$SYSTEMD_DIR/certbot.timer.d/acme-window.conf"
        rmdir "$SYSTEMD_DIR/certbot.timer.d" 2>/dev/null || true
        systemctl daemon-reload 2>/dev/null || true
    fi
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
    echo "$REMOVED removed, including all data."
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
    echo "Run again with --purge to delete them too."
fi
if [ -n "$REMOTE_DBA_DROP" ]; then
    printf '\nRemote Enterprise PostgreSQL database was not modified. Ask your DBA to run:\n\n%s\n' "$REMOTE_DBA_DROP"
fi
