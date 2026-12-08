#!/usr/bin/env bash
# Removes the Spoolwarden PC sync of this user: the timer, the program and its symlink.
# The pairing token, config, log and backups in ~/.local/share/filament-kit-sync (and its copy in
# ~/.local/share/spoolwarden-sync) stay, so a reinstall is still
# paired; --purge deletes them too (then also run 'sudo spoolwarden unpair <id>' on the server).
# The slicers' own folders and the presets installed there are never touched.
set -euo pipefail

die() { echo "error: $*" >&2; exit 1; }
usage() { echo "usage: $0 [--purge]" >&2; exit 2; }

PURGE=0
case "${1:-}" in
    "") ;;
    --purge) PURGE=1 ;;
    *) usage ;;
esac
[ $# -le 1 ] || usage
[ "$(id -u)" -ne 0 ] || die "run this as your own user, not as root"
[ -d "${HOME:-}" ] || die "HOME is not set to your home folder"

opt="$HOME/.local/opt/spoolwarden-sync"
old_opt="$HOME/.local/opt/filament-kit-sync"   # a release from before the rename, kept while its timer was the one on
link="$HOME/.local/bin/spoolwarden-sync"
old_link="$HOME/.local/bin/filament-kit-sync"   # the old command, kept as a symlink to this program
share="${XDG_DATA_HOME:-$HOME/.local/share}"     # where pair wrote the token (this shell's XDG)
data="$share/filament-kit-sync"                 # the data folder: its name from before the rename
mirror="$share/spoolwarden-sync"                # its copy under the new name

# the timer first, in shell, so this works even when the program is already gone
if command -v systemctl >/dev/null 2>&1; then
    for name in spoolwarden-sync filament-kit-sync; do       # filament-kit-sync: units of a release before the rename
        systemctl --user disable --now "$name.timer" >/dev/null 2>&1 || true
        systemctl --user stop "$name.service" >/dev/null 2>&1 || true
    done
fi
# the user manager may not see this shell's XDG_* values: look in both its places and the default ones
for units in "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user" "$HOME/.config/systemd/user"; do
    rm -f "$units/spoolwarden-sync.timer" "$units/spoolwarden-sync.service" \
          "$units/filament-kit-sync.timer" "$units/filament-kit-sync.service"
done
for state in "${XDG_DATA_HOME:-$HOME/.local/share}" "$HOME/.local/share"; do
    # Persistent=true keeps the last run time there
    rm -f "$state/systemd/timers/stamp-spoolwarden-sync.timer" "$state/systemd/timers/stamp-filament-kit-sync.timer"
done
if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
fi

for l in "$link" "$old_link"; do
    if [ -L "$l" ]; then
        case "$(readlink "$l")" in
            "$opt"/* | "$old_opt"/*) rm -f "$l" ;;
        esac
    fi
done
rm -rf "$opt" "$opt.old" "$opt".new.* "$old_opt" "$old_opt".retired-*   # .new.*, .retired-*: left by a killed run
echo "Removed the Spoolwarden PC sync (timer, $opt, $link)."

if [ "$PURGE" -eq 1 ]; then
    rm -rf "$data" "$mirror"
    echo "Deleted $data and $mirror (token, settings, log, backups)."
    echo "On the Hub, run 'sudo spoolwarden unpair <id>' so another PC can become the sync PC."
else
    echo "Kept $data (the pairing token and settings); run with --purge to delete it."
fi
