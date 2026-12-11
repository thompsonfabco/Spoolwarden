#!/usr/bin/env bash
# Installs the Spoolwarden PC sync for this user, no root:
#   ~/.local/opt/spoolwarden-sync/     the program (replaced as a whole on an update)
#   ~/.local/bin/spoolwarden-sync      a symlink to it; ~/.local/bin/filament-kit-sync, the old name, too
#   spoolwarden-sync.timer             a systemd user timer: `spoolwarden-sync run --quiet` every 10 minutes
# The pairing token, config and log stay in ~/.local/share/filament-kit-sync ($XDG_DATA_HOME) across updates, the
# folder's name from before the rename; ~/.local/share/spoolwarden-sync is kept a copy of it.
# A release from before the rename (~/.local/opt/filament-kit-sync and its units) is replaced once the new timer is
# on: install-timer swaps its units for the new ones and its program folder goes.
# Then: spoolwarden-sync pair
set -euo pipefail

die() { echo "error: $*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "run this as your own user, not as root (the sync is per user)"
[ -d "${HOME:-}" ] || die "HOME is not set to your home folder"

here=$(cd "$(dirname "$0")" && pwd)
src="$here/spoolwarden-sync"
[ -x "$src/spoolwarden-sync" ] || die "no spoolwarden-sync program next to this script (unpack the whole tarball)"

opt="$HOME/.local/opt/spoolwarden-sync"
share="${XDG_DATA_HOME:-$HOME/.local/share}"   # where the sync keeps its data (this shell's XDG, as pair used)
old_opt="$HOME/.local/opt/filament-kit-sync"   # the program folder of a release from before the rename
bin="$HOME/.local/bin"
mkdir -p "$HOME/.local/opt" "$bin"

# The new program marks its data copy while it stands aside for a release from before the rename (a rollback). If that
# release's data folder is gone now, it was deleted with it (uninstall.sh --purge): the copy goes too, so the data the
# owner deleted does not come back. Otherwise this install takes over and the mark goes.
if [ -e "$share/spoolwarden-sync/.rolled-back" ]; then
    if [ -d "$share/filament-kit-sync" ]; then
        rm -f "$share/spoolwarden-sync/.rolled-back"
    else
        rm -rf "$share/spoolwarden-sync"
    fi
fi

# copy next to the old install, then swap, so a failed copy leaves the old one working
new=$(mktemp -d "$opt.new.XXXXXX")
trap 'rm -rf "$new"' ERR                 # a failed copy leaves no half-made $opt.new.* folder
cp -a "$src/." "$new/"
install -m 755 "$here/uninstall.sh" "$new/uninstall.sh"
chmod 755 "$new"
rm -rf "$opt.old"
# stop a sync run in progress before its program is swapped (a preset install it stops part-way is picked up
# again by the next run)
systemctl --user stop spoolwarden-sync.service >/dev/null 2>&1 || true
systemctl --user stop filament-kit-sync.service >/dev/null 2>&1 || true
if [ -e "$opt" ]; then
    mv "$opt" "$opt.old"
fi
mv "$new" "$opt"
trap - ERR
rm -rf "$opt.old"
ln -sfn "$opt/spoolwarden-sync" "$bin/spoolwarden-sync"
echo "Installed $("$opt/spoolwarden-sync" --version) in $opt"

# The old release's program and units go only once the new timer is on; until then they keep syncing (and the new
# program stands aside while the old one is there).
if "$opt/spoolwarden-sync" install-timer; then
    rm -rf "$old_opt" "$old_opt".retired-*                       # .retired-*: left if install-timer was killed
    ln -sfn "$opt/spoolwarden-sync" "$bin/filament-kit-sync"   # the old command keeps working for one release line
else
    echo "warning: the timer is not on yet; run 'spoolwarden-sync install-timer' from your desktop session" >&2
    if [ -d "$old_opt" ]; then
        echo "warning: until then the release in $old_opt and its timer stay and keep syncing" >&2
    else
        ln -sfn "$opt/spoolwarden-sync" "$bin/filament-kit-sync"
    fi
fi

case ":$PATH:" in
    *":$bin:"*) ;;
    *) echo "Note: $bin is not on your PATH; log out and in again, or run $bin/spoolwarden-sync" ;;
esac
echo "Next: spoolwarden-sync pair   (paste the link from 'sudo spoolwarden pair --slicer-sync' on the Hub)"
echo "To remove it: $opt/uninstall.sh   (add --purge to delete the token and settings too)"
