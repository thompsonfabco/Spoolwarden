# CrowPanel unstable firmware updates

The default build has no OTA trust key. It rejects installation locally. The
firmware never fetches GitHub releases or runs a Linux station update. Remote
installation requires a paired Hub with the two routes below, a qualified board,
a stable power source and explicit approval at an idle station. The Hub implements these routes for explicitly staged, per-device unstable packages. The device does not measure supply
stability.

## Prepare a test build

1. Use an isolated disposable Hub and the matched service/recovery procedure
   from the project guide. Preserve a known-good image, matching bootloader,
   partition table and restorable configuration. Do not change the C6 image.
2. Use an offline P-256 signing key dedicated to the unstable channel.
   Keep its encrypted PEM outside the checkout and the Hub. Install Python
   3.10+ and `cryptography` on the signing machine. Obtain the public key
   with the following command.

   ```sh
   python3 tools/sign_update.py public-key --key "$KEY"
   ```
3. In the ESP-IDF configuration for **both** images set
   `CONFIG_WS_OTA_PUBLIC_KEY` to the printed 130 lowercase hex characters.
   Keep software rollback enabled and eFuse anti-rollback disabled. Build
   the existing and candidate applications with identical board, chip range,
   USB profile, public key and A/B layout. Initial provisioning and key
   changes require supervised service access. Do not place the private key
   in a project configuration, CI artifact or station.
4. Bump `PROJECT_VER` in the candidate build. For example, `0.1.1-dev`
   upgrades `0.1.0-dev`. Each of the three decimal components must be
   0–65535 with no leading zeros. The only accepted suffix is `-dev`,
   which precedes a release with identical numbers. An equal version is
   refused even when the binary changes.
5. Choose the minimum compatible Hub release and an exact qualified
   ESP-Hosted C6 major.minor.patch from integration tests. Package the
   **application** image in a fresh directory. Set the variables below to
   actual tested values. Use `usb-bench` only for the qualified bench
   profile. A standard station rejects a bench image and vice versa.

```sh
python3 tools/sign_update.py sign --key "$KEY" \
    --image build/spoolwarden_cp5.bin --profile standard \
    --min-hub "$MIN_HUB" --c6 "$C6_VERSION" --out "$STAGING"
```

The signer checks the image header, appended digest, application descriptor
and a marker embedded by the firmware. It accepts the 100–199 ESP32-P4
revision range for this target. It produces `manifest.json` and
`images/<sha256>.bin`. Keep staged packages separate from production feeds.
The script does not upload or deploy anything.

## Stage a package on the Hub

Stage the signer output under the installed configuration directory, normally
`/etc/filament-kit/station-p4-updates/<paired-device-id>/`. Add the matching
130-character lowercase public key as `public-key.hex` alongside `manifest.json` and
`images/<sha256>.bin`. The configuration directory and feed directories and files
must be root-owned, readable by the Hub, and not writable by group or other users.
The Hub never accepts a signing private key or a station-supplied package path.
Withdraw the manifest to disable an offer. Publish the manifest after the complete
image and public key are staged. Each request verifies the signature, board profile,
running and minimum Hub version, image descriptor and digest; the device still
checks its own installed trust key and actual C6 version. No package is staged
or enabled automatically.

## Paired Hub contract

Both requests go to the paired origin under `/api/station/p4/v1/update/`.
The Hub must authenticate the station and select an allowed package for that
station. It should return 204 if there is no available update.

| Method and relative path | Successful response |
| --- | --- |
| `GET manifest.json` | 200 with the staged JSON extended by a single `hub_version` string giving the actual running Hub version. Return at most 767 bytes in a flat JSON object using ASCII without escapes. |
| `GET images/<sha256>.bin` | 200 with the exact bytes named by the 64-character lowercase SHA-256. No redirects, content transformation, compression or range responses. |

The manifest object has two signed-package fields. `signature` is the raw
P-256 ECDSA signature, encoded as lowercase hex of two 32-byte big-endian
integers `r` and `s` concatenated in that order. The signed input is SHA-256
of the exact ASCII bytes of the `manifest` string, without surrounding
quotes, newline or NUL. Its field order is fixed.

```text
sw-ota-v1|crowpanel-p4-5-v1|spoolwarden_cp5|unstable|esp32p4|100|199|<profile>|<candidate>|<min-hub>|<c6>|<bytes>|<sha256>
```

The signed digest authenticates the full application file, including its
appended hash. The paired transport authenticates the Hub's current version.
The signed minimum Hub version is checked against that claim. The firmware
queries the connected radio for its own version and checks the chip locally.
A missing version blocks installation. Hub version compatibility still
depends on a truthful paired Hub.

## Device checks and recovery

The installer stages at most 4 MiB in PSRAM and checks the signed digest,
header, project, version and board/profile/key marker before opening flash.
An incomplete network transfer leaves both slots untouched. It writes the
inactive 5 MiB slot in 4 KiB increments, runs IDF image validation and hashes
the flash readback before changing the boot selection. Loss of power during
writing can leave that inactive copy incomplete. The current application
remains the recovery image until the new one passes its local startup checks.

The bootloader's pending-verification state triggers one local self-test.
The application checks initialization of the display/touch path, local
journal, radio and, when enabled, USB host. The candidate confirms its slot
on success or asks IDF to revert on failure. A crash or reset before
confirmation also exercises IDF rollback. The test must not require a
reachable Hub, a connected scale, or a visible camera. If no bootable
recovery slot remains, use the previously verified service procedure and
matched backups. Do not burn eFuses or overwrite the C6 as an OTA repair.

This mechanism authenticates packages installed by the running application.
It does not enable hardware Secure Boot or prevent physical reflashing.
The running version provides downgrade protection for this update path.
After a failed trial the previous version can accept a corrected, newer
version. Withdraw a failing package from the isolated feed.

## Verification

Run `python3 tests/test_update.py -v` from this directory with Python
`cryptography`, a C compiler and OpenSSL development headers. The host suite
exercises the actual C policy parser, signer and signature verification with
ephemeral keys and synthetic, non-bootable descriptors.

On dedicated hardware, first exercise an absent key, wrong signature,
wrong profile, older or equal version, mismatched Hub/C6, interrupted
transfer and wrong digest. Verify that the active slot stays unchanged.
Next install a newer signed test candidate and confirm boot state and
settings. Finally use an isolated signed fault-injection build that reports
a failed startup self-test. Confirm the prior slot boots with compatible
settings. Count these as hardware passes only after recording observations.
