#!/usr/bin/env bash
# Daily Spoolwarden backup (run by filament-kit-backup.service as root).
# Writes /var/backups/filament-kit/<date>.tar.gz with a consistent copy of the
# inventory database, /etc/filament-kit and /var/lib/filament-kit; keeps backup.keep_days days (default 14).
# The setup page offers each as the same zip `spoolwarden backup create` writes (spoolwarden/backup.py).
set -euo pipefail
umask 077

DEST=/var/backups/filament-kit
PYTHON=/opt/filament-kit/venv/bin/python

why="nightly backup failed"    # what the failure record says; the Python steps record their own reason
failed_reported=0
on_err() {
    if [ "$failed_reported" -eq 0 ]; then
        failed_reported=1
        "$PYTHON" -I -m spoolwarden.backup event-failed "$why" true 2>/dev/null || true
    fi
}
trap 'on_err' ERR

why="the backup folder cannot be written"
mkdir -p "$DEST"
# root only: a backup holds the setup code and the TLS key; the setup page gets one through the root helper
chmod 700 "$DEST"
# a killed run leaves its unencrypted temporary: removed when no other run is there, each of which holds the folder
exec 9< "$DEST"
if flock -n -x 9; then
    rm -f -- "$DEST"/.nightly-????????.tar.gz.tmp "$DEST"/.nightly-????????.tar.gz.tmp.enc || true
fi
flock -s 9 || true
# empty: the setting could not be read, and no old backup is removed
KEEP=$("$PYTHON" -I -m spoolwarden.backup keep-days 2>/dev/null) || KEEP=
case "$KEEP" in *[!0-9]*) KEEP= ;; esac

base="$DEST/$(date +%F).tar.gz"
tmp=$(mktemp "$DEST/.nightly-XXXXXXXX.tar.gz.tmp")
trap 'rm -f -- "$tmp" "$tmp.enc"' EXIT
why="nightly backup failed"
# The run works in a folder of its own inside $DEST, never in /tmp (small, or in memory); the next backup removes
# that folder when a run was killed.
# One walk writes the archive (spoolwarden/backup.py nightly-tar, the walk its zip uses), never a list of names that
# find makes and tar reads later: the inventory database by an online copy, opened by descriptor and refused when it is
# a link or another user's file (F-101); every folder entered below its parent without following a link; a file read
# through its own descriptor, and left out when it is not a regular file with one name (a hard link, whatever
# fs.protected_hardlinks says, F-098); the names backup.EXCLUDE lists left out (data that is downloaded again,
# half-written builds, the backup password, the session seals, the reader's Wi-Fi answers and the enterprise master
# key, which is in no backup: `enterprise key-export` moves it, I14); ACLs and extended attributes kept as GNU
# tar's --acls --xattrs keep them (the web unit's grants, spoolwarden/web_access.py).
# Epoch warnings apply only to Enterprise dumps, which always require encryption.
"$PYTHON" -I -m spoolwarden.backup nightly-tar "$tmp" "$DEST" "$base.enc" \
    || { rc=$?; [ "$rc" -eq 3 ] || on_err; exit 1; }    # 3: the reason is recorded already
# A program that does not know these words (an older one put back under this script) answers 0 and writes nothing:
# an empty archive is no backup, and takes no good one's place.
[ -s "$tmp" ] || { why="the backup came out empty"; echo "error: $why" >&2; on_err; exit 1; }

rc=0
"$PYTHON" -I -m spoolwarden.backup encrypt "$tmp" "$tmp.enc" || rc=$?
if [ "$rc" -eq 0 ]; then
    rm -f "$tmp"
    out="$base.enc"
    sync -- "$tmp.enc"
    mv -f "$tmp.enc" "$out"
    encrypted=true
elif [ "$rc" -eq 2 ]; then
    # no backup password (base install only; Enterprise requires one and exits 1): archive stays plain (F-097)
    out="$base"
    sync -- "$tmp"
    mv -f "$tmp" "$out"
    encrypted=false
else
    rm -f "$tmp" "$tmp.enc"
    failed_reported=1
    [ "$rc" -eq 3 ] || "$PYTHON" -I -m spoolwarden.backup event-failed "encryption failed" true 2>/dev/null || true
    exit 1
fi
# The file was synced before its new name, the folder is synced here: "backup written" below is only said, and an old
# backup only removed, once a power cut can no longer take the new one away. A failed sync ends the run.
sync -- "$DEST"

# Keep backup.keep_days days (14 unless set on the setup page): the nightly ones, the page's and a restore's own.
if [ -z "$KEEP" ]; then
    echo "warning: backup.keep_days could not be read: no old backup was removed" >&2
elif ! find "$DEST" -maxdepth 1 -type f \( -name '*.tar.gz' -o -name '*.tar.gz.enc' -o -name 'filament-kit-backup-*.zip' -o -name 'filament-kit-backup-*.zip.enc' -o -name 'spoolwarden-backup-*.zip' -o -name 'spoolwarden-backup-*.zip.enc' -o -name 'pre-restore-*.zip' -o -name 'pre-restore-*.zip.enc' \) \
    -mtime +$((KEEP - 1)) -delete; then
    echo "warning: backup retention could not finish" >&2
fi
# A restore's kept Enterprise dumps age out the same way, each with its manifest, but the newest one that holds
# anything stays whatever its age.
if [ -n "$KEEP" ]; then
    newest=$(find "$DEST" -maxdepth 1 -type f \( -name 'enterprise-restore-*.dump' -o -name 'enterprise-restore-*.dump.enc' \) \
        -size +0c -printf '%f\n' | LC_ALL=C sort | tail -n 1) && find "$DEST" -maxdepth 1 -type f -name 'enterprise-restore-*' \
        ! -name "$newest" ! -name "$newest.manifest.xml" -mtime +$((KEEP - 1)) -delete \
        || echo "warning: the restore's old database dumps could not be removed" >&2
fi
# Reclaim interrupted nightly work, without touching another run's active files.
if ! find "$DEST" -maxdepth 1 -type f \( -name '.nightly-*.tar.gz.tmp' -o -name '.nightly-*.tar.gz.tmp.enc' -o -name '????-??-??.tar.gz.tmp' -o -name '????-??-??.tar.gz.tmp.enc' \) \
    -mmin +1440 -delete; then
    echo "warning: could not remove interrupted backup files" >&2
fi

size=$(stat -c %s "$out" 2>/dev/null || wc -c < "$out")
"$PYTHON" -I -m spoolwarden.backup event-finished "$(basename "$out")" "$size" "$encrypted" true 2>/dev/null || true

echo "backup written: $out"
