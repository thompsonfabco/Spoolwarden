#!/usr/bin/env bash
# Build the release tarball dist/spoolwarden-<version>.tar.gz (top folder spoolwarden-<version>/; up to 0.6.12 both
# were filament-kit-<version>, and every updater since 0.6.1 reads either).
# Works on Linux and on the Windows dev PC under Git Bash.
# Contents: install.sh, uninstall.sh, install/ (units, avahi, helper scripts), schema.xml (the Enterprise database
# schema, which the updaters of 0.7.0 and later look for), the program wheel, and app/filament-kit.apk + app/version.txt
# (signed Android release build). While the program's dist is still `filament-kit` that is one wheel,
# filament_kit-<version>-*.whl. Once server/pyproject.toml names another dist (`spoolwarden`) the release holds two:
# spoolwarden-<version>-*.whl and a stub dist built by make_stub_dist, filament_kit-<version>-*.whl, that carries the old package
# name, the schema file and both console scripts (see make_stub_dist below and install/install.sh).
# FK_JDK: the JDK for the Android build when JAVA_HOME is not set (default ../jdk beside the checkout).
# FK_DIST: the output folder (default dist, relative to the checkout). FK_NO_APP=1: no Android build and no
# app/ (the tarball test in server/tests; nothing under android/ is touched).
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
dist=${FK_DIST:-dist}
mkdir -p "$dist"

# The program's dist and package: filament-kit / filament_kit until the package move, then spoolwarden / spoolwarden.
prog_dist=$(sed -n '/^\[project\]/,/^\[/s/^name = "\(.*\)"\r\{0,1\}$/\1/p' server/pyproject.toml)
[ -n "$prog_dist" ] || { echo "error: no project name in server/pyproject.toml" >&2; exit 1; }
pkg=${prog_dist//-/_}
OLD_DIST=filament-kit      # the dist and package that releases up to the package move installed; the stub keeps both
OLD_PKG=filament_kit

version=$(sed -n 's/^__version__ = "\(.*\)"\r\{0,1\}$/\1/p' "server/$pkg/__init__.py")
[ -n "$version" ] || { echo "error: no __version__ in server/$pkg/__init__.py" >&2; exit 1; }

name="spoolwarden-$version"
stage_root="$dist/stage"
stage="$stage_root/$name"
rm -rf "$stage_root"
mkdir -p "$stage/install/strings" "$stage/install/systemd" "$stage/install/avahi" "$stage/install/remote" "$stage/install/panel" "$stage/install/reader"

# ---------- wheel ----------
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) windows=1 ;; *) windows=0 ;; esac
if command -v uv >/dev/null 2>&1; then
    uv build --wheel server --out-dir "$stage"
elif [ "$windows" = 1 ] && command -v uv.cmd >/dev/null 2>&1; then   # Git Bash; WSL sees uv.cmd but cannot run it
    uv.cmd build --wheel server --out-dir "$stage"
else
    python3 -m build --wheel --outdir "$stage" server
fi
rm -f "$stage/.gitignore"
rm -rf server/build
ls "$stage"/"$pkg"-"$version"-*.whl >/dev/null 2>&1 \
    || { echo "error: wheel for $version not built" >&2; exit 1; }
# The wheel bundles no library entries (the library is downloaded on request); a wheel that still carries them
# would ship the old 4 MB snapshot. The listing is read first (python's zipfile: Git Bash may lack unzip), so a
# failed listing stops the build instead of reading as "no match"; and not `grep -q`: it stops at the first
# match, the lister then dies of SIGPIPE and pipefail fails the check.
zpy=python3
command -v "$zpy" >/dev/null 2>&1 || zpy=python
for whl in "$stage"/"$pkg"-"$version"-*.whl; do
    listing=$("$zpy" -m zipfile -l "$whl") || { echo "error: cannot list $whl" >&2; exit 1; }
    if printf '%s\n' "$listing" | grep -E '(^| )spoolwarden/library_data/library/' >/dev/null; then
        echo "error: $whl bundles library entries; they belong in the library-<date>.tar.gz asset" >&2
        exit 1
    fi
done

# ---------- stub dist (two-wheel release) ----------
# The stub generator is tools/make_stub_dist.py (standard library only): `make_stub_dist build|check ...`. It reads
# the program's source folder to find every module that can be run with -m.
make_stub_dist() {
    "$zpy" -I tools/make_stub_dist.py "$@"
}

# While the program is still the dist `filament-kit` there is one wheel and nothing to stub. When server/pyproject.toml
# names another dist, the old name must stay installed as a thin dist: it requires the program at the same version,
# carries the old package folder as forwarding stubs and the Enterprise schema file (the 0.7.x updaters look for
# filament_kit/enterprise/store/schema.xml in a filament_kit-*.whl), and owns BOTH console scripts. The program's
# dist declares none, so no two dists own one script file; install.sh installs the two wheels in one pip command.
schema_rel=enterprise/store/schema.xml
if [ "$prog_dist" != "$OLD_DIST" ]; then
    requires_python=$(sed -n '/^\[project\]/,/^\[/s/^requires-python = "\(.*\)"\r\{0,1\}$/\1/p' server/pyproject.toml)
    make_stub_dist build --pkg-src "server/$pkg" --old-pkg "$OLD_PKG" --new-pkg "$pkg" \
        --old-dist "$OLD_DIST" --new-dist "$prog_dist" --version "$version" --out "$stage" \
        --schema-rel "$schema_rel" ${requires_python:+--requires-python "$requires_python"} \
        --script "$OLD_DIST=$pkg.cli:main" --script "$prog_dist=$pkg.cli:main" \
        || { echo "error: stub dist for $version not built" >&2; exit 1; }
    ls "$stage/$OLD_PKG-$version"-*.whl >/dev/null 2>&1 \
        || { echo "error: stub wheel for $version not built" >&2; exit 1; }
fi

# ---------- scripts and units ----------
cp install/install.sh install/uninstall.sh "$stage/"
# The Enterprise schema also sits at the top of the release folder: updaters of 0.7.0 and later read it from there
# when no wheel carries it, and the two-wheel release's program wheel does not hold the old package path.
cp "server/$pkg/enterprise/store/schema.xml" "$stage/schema.xml"     || { echo "error: no server/$pkg/enterprise/store/schema.xml for the release" >&2; exit 1; }
cp LICENSE THIRD-PARTY.md "$stage/"    # the GPL text and the third-party notices travel with every release
cp install/backup.sh install/spoolwarden-cli.sh install/filament-kit-wrapper.sh "$stage/install/"
cp install/migrate_preflight.py "$stage/install/"   # the update-time migration unpacks this release and runs it with the system python3
cp "server/$pkg/pg_release.py" "$stage/install/"    # the preflight loads it: which PostgreSQL this Ubuntu has
cp install/systemd/*.service install/systemd/*.timer install/systemd/*.path install/systemd/*.socket "$stage/install/systemd/"
cp install/avahi/filament-kit.service "$stage/install/avahi/"
cp install/remote/* "$stage/install/remote/"
cp strings/languages.xml strings/*.json "$stage/install/strings/"
cp station/panel/firmware/intake-panel.bin station/panel/firmware/intake-panel-program.bin station/panel/firmware/VERSION "$stage/install/panel/"
cp reader/firmware/printer-station.bin reader/firmware/VERSION "$stage/install/reader/"
# the signed OTA image, its manifest and the public key (firmware.bin, manifest.json, ota.pub), when they were
# published into reader/firmware and committed
bash tools/reader_ota_files.sh reader/firmware "$stage/install/reader"
# A Windows checkout may have CRLF line endings; Linux needs LF.
find "$stage" -type f \( -name '*.sh' -o -name '*.service' -o -name '*.timer' -o -name '*.path' -o -name '*.socket' -o -path '*/install/remote/*' \) \
    -exec sed -i 's/\r$//' {} +
chmod 755 "$stage/install.sh" "$stage/uninstall.sh" "$stage/install/backup.sh" \
    "$stage/install/spoolwarden-cli.sh" "$stage/install/filament-kit-wrapper.sh"

# ---------- Android app (optional) ----------
# versionCode: FK_VERSION_CODE is passed to the Gradle build AND written to app/version.txt, so the update check on
# phones compares like with like. Unset, it is the release workflow's formula on this tree's version
# (MAJOR*10000 + MINOR*100 + PATCH, as android/app/build.gradle.kts computes it), so a tarball built by hand carries
# an app every earlier release's phones update to; a fixed default of 1 never was one.
if [ -z "${FK_VERSION_CODE:-}" ]; then
    IFS=. read -r v_major v_minor v_patch <<< "$version"
    case "$v_major.$v_minor.$v_patch" in
        *[!0-9.]*|.*|*.|*..*) echo "error: version $version is not MAJOR.MINOR.PATCH, so no versionCode follows from it" >&2; exit 1 ;;
    esac
    FK_VERSION_CODE=$((10#$v_major * 10000 + 10#$v_minor * 100 + 10#$v_patch))
fi
case "$FK_VERSION_CODE" in
    ""|*[!0-9]*|0*) echo "error: FK_VERSION_CODE must be a whole number above 0 (got '$FK_VERSION_CODE')" >&2; exit 1 ;;
esac
export FK_VERSION_CODE
# Signed release build runs when the keystore env is set (FK_KEYSTORE + FK_KEYSTORE_PASSWORD), or on the
# Windows dev PC when tools/android_keystore.ps1 has created the keystore; the password goes only into an
# env var of this process (never echoed, never on a command line).
if [ "${FK_NO_APP:-}" = 1 ]; then
    FK_KEYSTORE=""
fi
if [ -z "${FK_KEYSTORE:-}" ] && [ "${FK_NO_APP:-}" != 1 ] && command -v powershell >/dev/null 2>&1 \
        && command -v cygpath >/dev/null 2>&1; then
    # shellcheck disable=SC2016  # $env:LOCALAPPDATA is PowerShell's, expanded by PowerShell
    localapp=$(powershell -NoProfile -Command 'Write-Output $env:LOCALAPPDATA' | tr -d '\r')
    default_ks="$localapp\filament-kit\release.jks"
    if [ -f "$(cygpath -u "$default_ks")" ]; then
        FK_KEYSTORE=$(cygpath -m "$default_ks")
        FK_KEYSTORE_PASSWORD=$(powershell -NoProfile -ExecutionPolicy Bypass -File tools/android_keystore.ps1 -Print | tr -d '\r') \
            || { echo "error: could not read the keystore password" >&2; exit 1; }
        export FK_KEYSTORE FK_KEYSTORE_PASSWORD
    fi
fi
apk_dir="android/app/build/outputs/apk/release"
if [ -n "${FK_KEYSTORE:-}" ]; then
    [ -n "${FK_KEYSTORE_PASSWORD:-}" ] || { echo "error: FK_KEYSTORE set without FK_KEYSTORE_PASSWORD" >&2; exit 1; }
    # no JAVA_HOME: FK_JDK, default a jdk folder beside this checkout; with neither, Gradle looks on PATH
    if [ -z "${JAVA_HOME:-}" ] && [ -d "${FK_JDK:-$ROOT/../jdk}" ]; then
        export JAVA_HOME=${FK_JDK:-$ROOT/../jdk}
    fi
    rm -f "$apk_dir"/*.apk
    if command -v timeout >/dev/null 2>&1; then
        (cd android && timeout --kill-after=30 "${FK_GRADLE_TIMEOUT:-25m}" ./gradlew --no-daemon assembleRelease </dev/null) \
            || { echo "error: assembleRelease failed; release NOT signed or packaged" >&2; exit 1; }
    else
        (cd android && ./gradlew --no-daemon assembleRelease </dev/null) \
            || { echo "error: assembleRelease failed; release NOT signed or packaged" >&2; exit 1; }
    fi
elif [ "${FK_NO_APP:-}" = 1 ]; then
    echo "FK_NO_APP=1: no Android build; the tarball has no app/"
else
    echo "FK_KEYSTORE not set; skipping the Android release build"
    # A stale APK from an earlier build must not be packaged with this release's version.txt.
    rm -f "$apk_dir"/*.apk
fi
apk=""
if [ "${FK_NO_APP:-}" != 1 ] && [ -f "$apk_dir/app-release.apk" ]; then
    apk="$apk_dir/app-release.apk"
fi
if [ -n "$apk" ]; then
    version_code=$FK_VERSION_CODE   # the value the APK above was just built with
    mkdir -p "$stage/app"
    cp "$apk" "$stage/app/filament-kit.apk"
    printf '%s\n' "$version_code" > "$stage/app/version.txt"
    echo "including app: $apk (versionCode $version_code)"
else
    echo "no signed Android release build found in $apk_dir; tarball has no app/"
fi

# ---------- tarball ----------
out="$dist/$name.tar.gz"
tar -czf "$out" --owner=0 --group=0 --numeric-owner \
    --mode='u+rwX,go+rX,go-w' -C "$stage_root" "$name"
rm -rf "$stage_root"

echo "built $out"
tar -tzf "$out"

# ---------- hardware data asset ----------
# The updater's hardware data feed (updates.hardware_feed) takes bambu_hardware.xml from the release, checked
# against the signed SHA256SUMS like the tarball; it is the same file the wheel bundles.
cp server/spoolwarden/bridge/bambu_hardware.xml "$dist/bambu_hardware.xml"
echo "built $dist/bambu_hardware.xml"
# klipper_hardware.xml the same way (Klipper printers, updates.HW_ASSETS).
cp server/spoolwarden/bridge/klipper/klipper_hardware.xml "$dist/klipper_hardware.xml"
echo "built $dist/klipper_hardware.xml"

# ---------- Klipper printer pack ----------
# The verified bootstrap tar and Moonraker's update zip have the same payload.
pack_python=python3
command -v "$pack_python" >/dev/null 2>&1 || pack_python=python
"$pack_python" -I tools/build_printer_pack.py --output "$dist" --version "$version"
echo "built $dist/fk-printer-pack.tar.gz and $dist/spoolwarden-printer-pack.zip"

# ---------- library asset (optional) ----------
# The filament-library data is a separate release asset, library-<date>.tar.gz, plus library.tar.gz under the
# fixed name the default `library.url` points at (releases/latest/download/library.tar.gz). Built from a
# filament-library checkout (FK_LIBRARY_SRC, default: beside this checkout) after the same validation the
# program applies on download; skipped when there is no checkout. Nothing is uploaded here.
lib_src=${FK_LIBRARY_SRC:-$ROOT/../filament-library}
if [ -f "$lib_src/index.json" ]; then
    py=python3
    command -v "$py" >/dev/null 2>&1 || py=python
    lib_out="$dist/library-$(date +%Y-%m-%d).tar.gz"
    "$py" -I tools/build_library_asset.py --from "$lib_src" --out "$lib_out" \
        || { echo "error: library asset not built" >&2; exit 1; }
    cp "$lib_out" "$dist/library.tar.gz"
    echo "built $lib_out and $dist/library.tar.gz"
else
    echo "no filament-library checkout at $lib_src; no library asset built"
fi
