#!/usr/bin/env bash
# reader_ota_files.sh <reader firmware folder> <stage folder>: the release step (tools/make_release.sh) that copies the
# reader's signed OTA image, its manifest and the public key (firmware.bin, manifest.json, ota.pub) into the release.
# Only files committed to the checkout, unchanged since, are taken: a copy left in the folder (an older build, a test
# signing) is left out with a note. The image and its manifest go together or not at all, and the manifest must name
# the image's size and SHA-256; anything else stops the release. Outside a git checkout nothing is taken.
set -euo pipefail

src=$1
dest=$2

committed() {   # the file is in the checkout's HEAD and has not changed since
    git -C "$src" ls-files --error-unmatch -- "$1" >/dev/null 2>&1 \
        && git -C "$src" diff --quiet HEAD -- "$1" >/dev/null 2>&1
}

take=()
for f in firmware.bin manifest.json ota.pub; do
    [ -f "$src/$f" ] || continue
    if committed "$f"; then
        take+=("$f")
    elif git -C "$src" ls-files --error-unmatch -- "$f" >/dev/null 2>&1; then
        echo "error: $src/$f changed since it was committed; commit it or put it back" >&2
        exit 1
    else
        echo "note: $src/$f is not committed: left out of the release" >&2
    fi
done

has() { local x; for x in "${take[@]+"${take[@]}"}"; do [ "$x" = "$1" ] && return 0; done; return 1; }

if has firmware.bin || has manifest.json; then
    if ! has firmware.bin || ! has manifest.json; then
        echo "error: $src holds only one of firmware.bin and manifest.json; a release needs both or neither" >&2
        exit 1
    fi
    py=python3
    command -v "$py" >/dev/null 2>&1 || py=python
    "$py" - "$src/firmware.bin" "$src/manifest.json" <<'EOF'
import hashlib
import json
import sys

image = open(sys.argv[1], "rb").read()
with open(sys.argv[2], encoding="utf-8") as fh:
    manifest = json.load(fh)
if manifest.get("size") != len(image) or manifest.get("sha256") != hashlib.sha256(image).hexdigest():
    sys.exit("error: manifest.json does not name firmware.bin (its size or SHA-256 differs)")
EOF
fi

for f in "${take[@]+"${take[@]}"}"; do
    cp "$src/$f" "$dest/"
done
