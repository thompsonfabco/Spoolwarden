This project will forever be free - but if you want to give me money, I'll take it. https://ko-fi.com/thompsonfabco

# Spoolwarden Printer Station (ESP32-C3)

The Printer Station identifies NFC-tagged spools and assigns them to printer slots. Select a printer and slot with the rotary encoder, then scan the spool's tag. The Hub updates the spool's location and the printer's filament setting. The reader
works with any printer and any AMS layout the server knows: the printer list and the slot list come from the
server, so a new printer or an added AMS unit needs no firmware change.

It has no hard-coded slots or URLs.

## Hardware

An ESP32-C3 Super Mini with a PN532 NFC board, an SSD1306 OLED, a rotary encoder and a buzzer. The parts list, pins,
wiring, board and case are in the [Printer Station guide](https://github.com/thompsonfabco/Spoolwarden-Hardware/tree/main/devices/printer-station) of the
[Spoolwarden-Hardware](https://github.com/thompsonfabco/Spoolwarden-Hardware) repository. Pins and polarities in the firmware are in the CONFIG block at the top of
`src/main.cpp`.

## Using it

- **Turn** the knob: next / previous slot. After a moment the reader keeps it as its choice.
- **Tap** a tag: the reader sends it to the shown slot and shows and beeps the result.
- **Press**: resend the last tag to the selected slot. To correct a slot selection, turn the knob and press.
- **Hold 1 s** (a tick tells you when), then let go: the printer list. Turn to a printer, press to pick it.
  Hold 1 s again, or leave it for 20 s, to close the list without changing printer.
- **Hold 4 s**: check for a firmware update and install it.

The top line shows the printer's name, the middle the slot label, the bottom what is in the slot. Long names
and labels scroll. The lists are read at power-on, every 60 s while the screen is lit, and 5 s after a set. While the server is unreachable it is retried after 10 s, 20 s, 40 s, then every 60 s (screen on or off), one short attempt each.
The screen dims after 2 minutes and turns off after 10; the first turn or press only wakes it.

The reader remembers the printer (by id) and the slot (by label) across power cuts and updates. If the AMS
layout changes, it keeps the slot as long as a slot with that label still exists; otherwise it starts at the
first slot.

| Result | Screen | Sound |
|---|---|---|
| `set` | what was set | two short beeps |
| `queued` (slot is empty) | "Load into ..." for 15 s | short-long beep |
| `unknown_tag`, `unknown_spool`, `archived_spool` | the server's message | one long beep |
| `no_preset`, `offline`, `error`, no reply | the server's message or "Server down" | three high beeps |

At start-up: two short beeps when it reached the server, three high beeps when Wi-Fi or the server failed. Two
long high beeps mean the I2C bus is stuck (a PN532 left mid-transfer): unplug the reader to power-cycle it.

## Server API

The reader talks to the Spoolwarden Hub on the home network. `READER_BASE` (in `src/secrets.h`) is the API's base URL,
for example `https://hub.local:8443/reader`. Every request carries the reader token in the
`X-Auth-Token` header (`spoolwarden reader token` makes one). HTTPS, server certificate checked against the
pinned root (ISRG Root X1 unless `READER_ROOT_CA` is set). When the host of the base is a `.local` name
(`https://<hub>.local:<port>/reader`, what the setup page writes), the reader looks it up by mDNS for up to 2 s and,
if that finds nothing, connects to the settings' `hub_ip` (the Hub's home address at setup time); the certificate is
checked against the root CA and the `.local` name, never the address. A base with another host connects by name.
This contract is fixed; the server side is `server/spoolwarden/reader_api.py`.

`GET <READER_BASE>/printers` → `200`, a JSON list:

```json
[{"id": "h2d", "name": "H2D", "say": "h two d"}]
```

`GET <READER_BASE>/printers/<id>/slots` (id URL-encoded) → `200`, a JSON list in knob order:

```json
[{"label": "A1", "say": ["a", "1"], "kind": "ams", "present": true, "type": "PLA",
  "spool": {"id": 12, "name": "Polymaker Grey"}},
 {"label": "Ext-L", "say": ["external", "left"], "kind": "external", "present": null, "type": "", "spool": null}]
```

- `label` is required (entries without one are skipped) and must be unique per printer: it is what the reader
  saves and sends back. The Hub keeps to this within what the reader keeps: it never sends a label over
  40 bytes (that slot is left out, since a cut label would come back wrong), and never two slots of one printer
  whose labels are equal ignoring case (the Hub matches labels whatever their case; only the first is listed).
- `say` is ignored by the reader (it has no speech).
- `present`: `true`, `false` or `null`/missing (unknown). `type`: filament type the printer reports.
- `spool`: an object with `name` (or just `id`), a name string, an id number, or `null`.
- `can_unload`: `false` for a slot the Hub will not unload (its `auto` row); the quick actions then leave out
  "Unload slot" and the reader does not send it. Missing or any other value: offered as before.
- Other fields are ignored. At most 16 printers and 128 slots are kept.
- Size limits (the C3 has little RAM): a list reply over 20 KB (20480 bytes) is refused and the last good list
  stays; `label`, `name`, `say`, `type` and the spool name are cut to 40 bytes; a printer `id` longer than 64
  bytes is skipped (ids are never cut, they go back in URLs).
- The reader re-selects the saved printer id and slot label after every refresh, so a unit that is missing from
  one reply only moves the selection until it is back. If the slots of a newly picked printer cannot be read, the
  reader shows "No slots" and refuses scans rather than keep the old printer's slots. A tap with no usable slot first tries one quick refresh and, if it works, shows the choice and asks for a second tap (the scan is never sent to a slot you have not seen).

`POST <READER_BASE>/scan` with `{"uid": "4:c7:96:11:9:22:89", "printer": "h2d", "slot": "A1"}`
→ a JSON object `{"status": ..., "message": ..., "filament": ...}`:

- `status` is one of `set | queued | unknown_tag | unknown_spool | archived_spool | no_preset | offline | error`.
  `set` and `queued` count only with a 2xx code; the others are read from any reply. Anything else is an error.
- `message` (optional) is shown on the screen; `filament` (optional) is shown after `set` / `queued`.
- `uid` is lowercase hex, no leading zeros, colon separated (the nfc2klipper `extra.nfc_id` form).
- `printer` is the id from the printer list, always sent as a string (a numeric id `7` comes back as `"7"`);
  `slot` is the slot's `label`.

`GET <READER_BASE>/healthz` → `200` when the server is up. A freshly installed update keeps itself only if this
answers; otherwise the reader rolls back to the previous firmware on the next reset.

`GET <READER_BASE>/fw/manifest.json` and `GET <READER_BASE>/fw/firmware.bin`: the OTA files written by
`tools/ota_publish.py`, served behind the same token (an image built with a `secrets.h` contains its Wi-Fi password
and token; one built without holds no settings, and the reader keeps the ones it has in flash).

<a id="set-it-up-no-toolchain"></a>
## Setup without a toolchain

Plug the Printer Station into the Hub's USB port with a data cable and run:

    sudo spoolwarden reader setup

Alternatively, open **Flash a device** on the Hub to flash a board connected to the Hub or to your computer (Chrome or Edge, using Web Serial).

It finds the board, asks the Wi-Fi name and password and the buzzer's trigger (bare buzzer, high-triggered; buzzer with
driver board, low-triggered), makes the reader's token, writes the reader firmware the Hub ships
(`firmware/printer-station.bin`, which holds no settings) unless the board already runs that build, sends the
settings over USB, and waits for the reader to report that it joined the Wi-Fi and reached the Hub. The command reports success or the reason for failure. Disconnect the reader and power it at the printer; settings persist. `--ssid` and
`--buzzer high|low` skip those questions, `--port` names the board when more than one is plugged in, `--reflash`
writes the firmware even when it is current, and `--ota-pubkey <key.pem>` adds the key OTA images must be signed
with. The settings protocol is in `lib/reader_core/src/settings.h`. Nothing secret is printed.

## Build it yourself

Needs [PlatformIO](https://platformio.org/) (`pip install platformio`). `platformio.ini` pins the pioarduino
platform (Arduino core 3.1.3) and exact library versions. The platform zip,
`https://github.com/pioarduino/platform-espressif32/releases/download/53.03.13/platform-espressif32.zip`, has
SHA-256 `e42240daaba9d4dfb9cec7ec702b6c84a0605d34c7f03e1ad342bbee74fc1db8` (1,472,729 bytes, checked 2026-11-03).

`sh build.sh` (with no `src/secrets.h`) rebuilds `firmware/printer-station.bin` and `firmware/VERSION`, the image the
Hub ships; commit both. To build one with the settings compiled in instead (the reader copies them into its flash on
start whenever they differ from the ones it copied last, so a rebuilt `secrets.h` with a new token or password
takes over; settings the Hub writes over USB later win until a build with other compiled ones):

1. `cp src/secrets.example.h src/secrets.h` and fill in Wi-Fi, `READER_BASE`, `READER_TOKEN` and `OTA_PUBKEY`
   (see below), and `READER_BUZZER_ACTIVE_LOW`: 0 for a bare buzzer behind a MOSFET (high-triggered), 1 for a buzzer
   with driver board (low-triggered; also what a `secrets.h` without the line means). Optionally `READER_HUB_IP`
   (the Hub's home IPv4 address, used when the `.local` name in `READER_BASE` does not resolve); like the other
   settings it is copied into the reader's flash, so it survives an update built without `secrets.h`; a `hub_ip` the
   Hub writes over USB later wins. `secrets.h` is ignored by git;
   never commit it.
2. `pio run -e esp32-c3-supermini` builds; `pio run -e esp32-c3-supermini -t upload` flashes over USB (the first
   time only; updates go over Wi-Fi).

**Build and flash from the Hub:** on the Hub, with the reader plugged in by USB and PlatformIO installed,
`sudo spoolwarden reader setup --name printer-station --source <checkout>/reader --ota-pubkey <key.pem>` makes the token,
works out `READER_BASE` (the Hub's own `https://<hub>.local:<port>/reader`), asks you to confirm the USB board to flash (`[y/N]`; pass `--port` to skip the question, and a script that pipes the Wi-Fi name in must do that or answer it first), asks the Wi-Fi name and password, and builds and flashes a private copy
of this folder (the checkout never holds `secrets.h`). Install PlatformIO as yourself, not with sudo
(`python3 -m pip install --user platformio`): under sudo the build and flash run as you, with your PlatformIO, and
you need to be in the `dialout` group for the serial port. With `--out secrets.h` instead of `--source`, it only writes
the file (mode 600) for a build on another PC. On a PC that is not the server, pass `--token-file` (a token from
`reader token`) and `--base https://<hub>.local:<port>/reader`. `--buzzer low` is for a reader with a buzzer with driver board
(low-triggered); the default is a bare buzzer (high-triggered). Nothing secret is printed.

Tests: `pio test -e native` runs the host unit tests of `lib/reader_core` (list parsing, scan statuses,
knob and menu, saved choice, scrolling). Needs a host C++ compiler (on Windows, run it in WSL).
`pytest reader/tools` tests the publish tool. CI (`.github/workflows/reader.yml`) runs both and builds the
firmware with the example secrets.

## Updates over Wi-Fi (OTA)

A reader set up with `sudo spoolwarden reader setup` and no `--ota-pubkey` refuses every update over Wi-Fi: to update
it, run `reader setup` again with it plugged into the Hub's USB port (it keeps its settings and writes the newer reader
firmware the Hub ships). A reader built with a `secrets.h` copies those settings into its flash on its first start with this
firmware (and again after a build whose compiled settings changed), so a later image without them keeps working; one still on firmware from before that needs `reader setup`
once before it takes such an image, or it starts as "Not set up yet".

1. Once: `py tools/ota_publish.py --init-key` creates the signing key (`~/.filament-kit/reader-ota-key.pem`,
   keep it on that PC) and prints the public key. Paste it into `src/secrets.h` as `OTA_PUBKEY` and flash once
   over USB. Until then the reader refuses every update ("bad signature").
2. Each release: `py tools/ota_publish.py --host <ssh host of the server>` builds with a fresh build number,
   signs, copies `firmware.bin` + `manifest.json` into `--remote-dir` (default `/var/lib/filament-kit/reader-fw`,
   group `filament-kit`, mode 0640) and checks that `<READER_BASE>/fw/manifest.json` shows the new build.
   `--dry-run` builds and signs only. `--help` lists the rest.
3. Hold the knob 4 s. The reader checks the manifest, downloads into the spare slot while hashing, verifies
   size, SHA-256 and the ECDSA signature (which covers the build number too, so an older signed image can't be
   served as a newer build), installs and restarts. The manifest also keeps the old
   hash-only `sig`, so readers flashed before this check still update (once) over the air; after that they
   require `sig2`. An older published image (no `sig2`) is refused by the new firmware. "UPD" on the top line means a newer build is
   waiting (checked at power-on and daily).

## Moving from the H2D-only reader

Updating from the earlier H2D-only firmware requires one USB flash. In `src/secrets.h`: keep `WIFI_SSID`/`WIFI_PASS`, replace `AUTH_TOKEN` by `READER_TOKEN` (a new
token from `spoolwarden reader token`), add `READER_BASE`, and set `OTA_PUBKEY` (the old public key from the old
`main.cpp` still works with the old signing key: pass `--key` with its path). The saved slot index of the old
firmware is dropped; the reader starts on the first slot of the first printer once.

## License

GPL-3.0, like the rest of Spoolwarden.
