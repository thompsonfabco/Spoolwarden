# Weigh Station button panel

The Weigh Station panel uses an ESP32-C3 Super Mini connected by USB (native serial), or Wi-Fi with firmware 14 or later. Components:

- two illuminated normally-open push buttons: **yellow** (Hold, advance) and **red** (Discard, cancel);
- a 128x64 I2C OLED;
- a 3-wire passive buzzer, and a speaker on a MAX98357 amplifier module that says what happened;
- a BME280 (or BMP280 + AHT20) for room air.

The C3 handles input and output. The station service (`spoolwarden.station`) controls the workflow, display text and speech. Workflow changes do not normally require a panel firmware update. A USB webcam on the station PC photographs new
spools for recognition. The station is installed as the `station` module (`spoolwarden modules`) and runs as
`filament-kit-station.service`.

Panels built on a Wemos D1 mini (ESP8266, firmware 9 and older) still work: the station uses them as they are but
never reflashes them. The following sections describe the C3 panel, with firmware requirements noted for individual features.

## Wiring and parts

The parts list, pin table, wiring, board, enclosure and bench checks for the panel are in the
[intake-panel guide](https://github.com/thompsonfabco/Spoolwarden-Hardware/tree/main/devices/intake-panel) of the
[Spoolwarden-Hardware](https://github.com/thompsonfabco/Spoolwarden-Hardware) repository. Additional hardware configuration:

- **NFC reader (optional, firmware 11).** A PN532 in I2C mode (address 0x24) on the panel is looked for at boot and
  every 5 s after, so it can be plugged in later. The USB PN532 reader keeps working, alone or together with
  this one; the same tag seen by both within 2 s is one tap, and a quick second tap of the same tag on the same
  reader inside that 2 s is merged too.

**Reversed buttons and lamps:** If yellow's button and lamp ended up on the red pins (GPIO 4 and 7) and red's on the
yellow pins (GPIO 3 and 1), set `"panel_swap": true` under `"station"` in the kit config (`STATION_PANEL_SWAP=1`)
instead of rewiring or reflashing. The station then swaps the buttons' roles and the lamp modes. This needs firmware 9
or later, where both buttons report short and long presses alike.

**Speaker volume.** `station.speaker_volume` in the kit config (0-100, default 50; `STATION_SPEAKER_VOLUME`) sets how
loud the panel speaks. The station sends it to the panel once after it finds a C3 panel. Changing the setting
rewrites the station's drop-in, which restarts the station, so the new volume is sent then. If speech is too quiet,
raise `station.speaker_volume`, and mount the speaker sealed in the enclosure with its sound path open to the front.

## Behaviour: the intake flow

Red cancels at any step (except in `camera` with photos taken, where a short red press removes the last photo and a long press cancels; and in `weigh`/`ready` after an AI match, where a long red press rejects the match and returns to `camera`). Yellow advances: a short press does the step's job, and a long press (0.8 s) recognises or saves.

| Step | What you do next | Yellow lamp | Red lamp | Display |
|---|---|---|---|---|
| idle | scan a spool's tag | off | off | "Ready" |
| lookup (the server checks the tag) | wait | rapid blink | off | "Tag scanned" |
| camera (a new tag) | show the spool to the camera, press yellow to add a photo, hold yellow (0.8 s) to recognise; short red removes last photo, long red cancels | blinking | off | "New Tag Scanned" / photo count |
| recognising | wait | rapid blink | on | "Recognising..." |
| weigh (a recognised or linked spool) | spool on the scale, let it settle, press yellow (long red rejects AI match) | blinking | on | the spool, its colour, live scale state |
| ready (weight taken) | hold yellow to save (or press it again to re-weigh; long red rejects AI match) | on | on | "1042 g", the spool, its colour |
| saving | wait | rapid blink | off | "Saving..." |
| done | nothing: back to idle after 10 s | three blinks | off | "Saved" and the server's text |
| phone (recognition unavailable or unsuccessful) | use the phone app; red starts over | off | on | "Use phone" and why |

- A linked tag (already on a spool in the inventory) skips the camera, from lookup straight to weigh.
- A linked tag whose spool is checked out (loaded into a printer, not yet returned) is returned instead: where it waits to
  be weighed the display reads "Returning", a short press of yellow weighs it and a long press returns it. See
  [Checked-out spools](../docs/user-guide.md#at-the-weigh-station).
- The Hub performs recognition using the configured Label Reader engine order. With neither, the panel
  says "use phone". With no match it goes back to the camera step with "No match", so you can try again.
- Weighing needs a settled reading (the scale says stable, over 20 g). Otherwise the display says
  "Scale not settled".
- Any step except idle goes back to idle after 10 minutes with no progress (`STATION_FLOW_TIMEOUT`, seconds). A
  recognition waits up to 90 s (`STATION_RECOGNISE_TIMEOUT`).
- A new scan restarts the flow from any step. A server answer that comes back after red or a new scan is dropped.
- The buzzer beeps on a scan, on each step done (two high), on cancel (one low), and on a refused press (low buzz).
  The speaker says what to do next.
- `/state` gains `flow` (`step`, `message`, `spool`, `filament`). Its `last_weight` is the taken weight with
  `"held": true` at the ready step, so the phone app keeps working.
- The camera picture is at `/photo` (listed in `/state` as `photo`). `STATION_CAMERA` is a `/dev/video*` path,
  `auto` (the first USB camera) or `off`.
- The display's bottom line is the panel's own: room air, always shown, even with the station offline.
- The station calls the kit server it was paired with (`sudo spoolwarden station pair`, which restarts the station itself when it needs to):
  by IP, over TLS with the server's certificate pinned, with the pairing token. Every answer can carry `display`, a
  list of OLED lines (a 16-character title and two 21-character lines; rows 3-4 are the station's own).

  | Call | Answers |
  |---|---|
  | `GET /api/station/tag/{uid}` | `known`, with the `spool` if it is linked |
  | `POST /api/station/recognize` (multipart: `image`, `uid`) | 200 with `item` (the label read); 409 when there's no recognizer (use the phone) |
  | `POST /api/station/save` with `{uid, gross_g, spool_id or filament}` | 200 with `spool_id` and `created`; 409 with the reason |

  `filament` is recognize's `item`, passed back unchanged (the server also takes it as `item`).
- Room air is in `/state` as `air` (`temp_c`, `rh`, `hpa`), read every 10 s, and `air` is null once the reading is
  over a minute old. The sensor can be a BME280, or a BMP280 + AHT20 combination board: the
  BMP280 gives temperature and pressure and the AHT20 (I2C 0x38) gives humidity. A sensor that isn't there reads
  null: `rh` on a lone BMP280, `hpa` on a lone AHT20.
- Without the panel, a scan beeps and phrases are spoken through the PC's audio output instead.
  `STATION_SPEECH=0` turns speech off and `STATION_BEEP=0` turns beeps off.

## Serial protocol (115200 baud, one line each)

| Direction | Line | Meaning |
|---|---|---|
| PC → panel | `?` | answer with HELLO |
| PC → panel | `L <hold> <discard>` | lamp modes: 0 off, 1 on, 2 flash, 3 three fast blinks then off, 4 rapid blink |
| PC → panel | `D <row> [text]` | display text: row 0 the title (big, ~16 characters), rows 1-4 the body (21 characters); no text clears the row |
| PC → panel | `B <hz> <ms> [count]` | beep(s) |
| PC → panel | `V <percent>` | speech volume, 0-100 (firmware 10; the station sends it once after finding a C3 panel, and a changed `station.speaker_volume` restarts the station, so it is sent again then) |
| PC → panel | `A <n>` + n raw bytes | speech, unsigned 8-bit mono at 8 kHz (n ≤ 1024): each byte is one sample, 128 is silence (on firmware 9 and older it is the speaker MOSFET's duty, 0 = off) |
| panel → PC | `HELLO intake-panel <version> [<chip>]` | at boot and after `?`; firmware 13 answers `HELLO intake-panel 13 esp32c3`, and the chip token is missing on firmware 9 and older, which are ESP8266 (2: speaker and BME280; 3: PWM speaker; 4: AHT20; 5-6: whine-free PWM, 160 MHz; 7: OLED, long press; 8: "Waiting for PC" boot title; 9: long press on both buttons; 10: ESP32-C3, I2S speech, V volume, chip token; 11: PN532 on I2C, TAG and NFC lines; 12: loop clock read after the serial lines, so the 5 s watchdog cannot trip spuriously; 13: a dropped OLED is probed again and redrawn) |
| panel → PC | `P H` / `P D` | the yellow / red button pressed: sent on release, if held under 0.8 s |
| panel → PC | `L H` / `L D` | the yellow / red button held 0.8 s (a long press; its release sends nothing). Long red cancels in `camera` and rejects an AI match in `weigh`/`ready`. With station.panel_swap (`STATION_PANEL_SWAP=1`), H is red and D is yellow, and the `L` lamp modes go out swapped. |
| panel → PC | `AIR <°C> <RH%\|-> <hPa\|->` | room air every 10 s; `-` = that sensor isn't fitted |
| panel → PC | `TAG <hex>` | firmware 11: a tag read by the panel's PN532, its UID in lowercase hex, sent once per presentation (again only after no tag was seen for 1 s, or for a different tag). The station formats it like the USB reader's tags. |
| panel → PC | `NFC ok` / `NFC none` | firmware 11: whether a PN532 answers on the I2C bus; sent after every HELLO and when that changes. `curl http://127.0.0.1:5003/state` shows it as `"panel_nfc"`. |

The PC resends `L` every second, and `D` rows when they change. Until the first `L` since boot the title reads
"Waiting for PC" (firmware 8: the station may be about to reflash the panel, and an older firmware leaves the OLED as
it is). After 5 s without an `L` (service stopped), the panel turns its lamps off and the display shows
"Station offline" above the room air.

**Speech.** The PC makes each phrase with Piper, using its `en_US-libritts_r-medium` voice, speaker 0 (see the
third-party notices below). The voices the kit knows are one table in
`spoolwarden/station/voice.py`, with their download address, pinned SHA-256 hashes and licence; the default voice is
one line at its top, and `station.voice` (or `STATION_PIPER_VOICE`, a model path) picks another. The service loads the voice once at start, which takes about a second, and then makes each phrase in about
0.1 s. Without Piper or its voice model, or with `station.tts` set to `espeak` (`STATION_TTS=espeak`), it uses
espeak-ng instead. For a C3 panel, ffmpeg then filters the phrase with a high-pass at 150 Hz, a low-pass at 3.6 kHz
and light compression, and resamples it to 8 kHz unsigned 8-bit. The PC streams the result in 256-byte `A` frames in
real time, 0.25 s ahead, between the lamp lines. A newer phrase cuts the current one off with a fade.

The C3 plays the bytes over I2S to the MAX98357. Each byte is a sample with 128 as silence; the panel converts it to
signed 16-bit, applies the volume from the `V` line, and writes it to both channels. The samples wait in a ring buffer
(1 s). When the stream runs dry, the panel fades to silence over 50 ms instead of holding the last sample, so there is
no click. Bluetooth is never started. Wi-Fi is off unless the panel was set up for it with `sudo spoolwarden weigh-station panel-wifi` (firmware 14; see [The panel over Wi-Fi](#the-panel-over-wi-fi)); until then the panel only talks over its USB cable.

For an older ESP8266 panel the station keeps its original speech path: a headset driver in open air, so everything
below 450 Hz is cut, 2.5 kHz is lifted 8 dB and the result is compressed hard. The bytes are a PWM duty (16-240
around 128, 0 = off) with a 150 ms ramp from 0 at each end, and the panel fades to off over half a second if a stream
stops without its ramp. The `V` line and `station.speaker_volume` do not apply to those panels.

**Finding the panel.** The station looks at `ttyACM` ports whose USB vendor ID is `303a` (the C3's native USB), then
at `ttyUSB` ports (older panels on a CH340), and takes the first that answers HELLO. It gives the panel's serial port
a 1 s write timeout, so a stalled panel can't hang the service. An old CH340 panel and the PN532 reader both have no
USB serial number, so their `ttyUSB` numbers can swap between boots. The service finds the panel by its HELLO and
gives nfcpy the other port (`NFC_DEVICE=auto`).

## The panel over Wi-Fi

By default the panel talks to the Weigh Station over its USB cable. Optionally it can join your Wi-Fi network and talk
to the Weigh Station over that, so it then only needs power. It is **off until you set it up**, and the USB cable keeps
working: while the Weigh Station is talking to the panel over a cable plugged into it, the panel uses the cable.

Wi-Fi support has been tested on the host, but physical-panel testing, including link stability during speech, remains unconfirmed. See the [bench validation plan](panel/BENCH-14.md).

**Requirements.**

- Panel firmware **14 or later**. The Weigh Station carries firmware 14 and writes it to an ESP32-C3 panel on older
  firmware over USB by itself (once per version, unless `"panel_flash"` is `false`); firmware 13 and older has no Wi-Fi. A panel that
  is not on firmware 14 yet is refused by the set-up with **This panel's firmware is too old for Wi-Fi.**
- A 2.4 GHz Wi-Fi network (the panel's chip has no 5 GHz). The name is 1 to 32 characters. The password is 8 to 63
  characters, or empty for an open network; a 64-digit key cannot be used.
- The panel plugged into the Weigh Station's computer by USB for the set-up, a Terminal on that computer, and a Weigh
  Station that has started at least once (it makes its certificate then).
- The Weigh Station's computer on the same network. The panel dials it at one address and a port, the panel port
  (`station.panel_port` in `/etc/filament-kit/config.json`, default 5004; `STATION_PANEL_PORT`), which has to differ from the Weigh
  Station's own port. The panel keeps the address you set up with: if the computer gets a new address, run the set-up
  again.

**Set it up.** Run, on the Weigh Station's computer:

```
sudo spoolwarden weigh-station panel-wifi
```

It stops the Weigh Station (it holds the panel's USB port) and looks for the panel, then asks two questions:

1. **Wi-Fi name:**
2. **Wi-Fi password (empty for an open network):** (each character shows as a star)

It then writes two lines to the panel over USB: the network's name and password, and the Weigh Station's address, the
panel port, the SHA-256 fingerprint of the Weigh Station's certificate and a new token. The panel answers each line with
OK and stores them in its own memory. The Weigh Station keeps the token in its state folder (`panel_link.xml`, readable
by its own user only), sets `station.panel_link` to `wifi` (`STATION_PANEL_LINK`) and applies the change, which restarts
it. The command ends with **The panel is set up for Wi-Fi.**

`--address ADDRESS` is the address the panel is to reach the Weigh Station at, a name or a number of at most 64
characters with no spaces. Without it the command uses the computer's first usable IPv4 address (not the loopback or a
link-local one).

If the set-up cannot go on it says why and leaves the Weigh Station's settings and token as they were: for example
**The Wi-Fi name must be 1 to 32 characters.**, **The Wi-Fi password must be 8 to 63 characters, or empty for an open
network.**, **The panel did not answer over USB. Check the cable and try again.**, **The panel did not accept the Wi-Fi
settings.**, **The panel could not save the Wi-Fi settings. Run this again; if it fails again, flash the panel: sudo
spoolwarden weigh-station flash-display** and **The panel's port must differ from the Weigh Station's own port (5003).**
With no panel answering on USB it says `no panel answered on USB.`, and the command needs a Terminal to ask its
questions.

**What the panel shows.** With Wi-Fi set up and the cable quiet, the panel joins the network, calls the Weigh Station
and checks its certificate, then speaks the same lines as over USB. While it is not linked, the display reads **No Weigh
Station service** (over two rows) and then:

| Third row | Meaning |
|---|---|
| **Wi-Fi: joining** | joining the network |
| **Wi-Fi: no network** | still not joined after 10 seconds |
| **Wi-Fi: connected** | joined, but the Weigh Station is not reached |

The fourth row is **Net:** and the first 16 characters of the network's name, or, when the Weigh Station refused the
panel, **Refused: wrong token** (the token it holds is not the stored one, for example after the set-up was done
against another panel), **Refused: USB in use** (a panel on USB is in use; USB wins) or **Refused: busy** (another
Wi-Fi panel is connected; one at a time). When the certificate it meets is not the one it was set up with, the display
reads **Wrong certificate** and **Set up again by USB**: run the set-up again with the panel plugged in. Once the link
is up the display is as over USB. `sudo spoolwarden status` shows **Panel: on Wi-Fi** (or **Panel: on USB**), and, when
the link is set to Wi-Fi and the Weigh Station has no panel, **The Weigh Station's panel is not connected.** with what to
check.

**How the link is secured.**

- It is TLS, with the Weigh Station's own certificate (the one its HTTPS uses). The panel does not check a certificate
  chain; it pins the fingerprint it was given at the set-up and checks it before it sends anything, so the token never
  goes to another computer.
- The panel's first line is `HELLO` with the token. The Weigh Station compares it in constant time with the stored one.
  A wrong or missing token, a first line that is not a `HELLO`, a panel on USB, or a second Wi-Fi panel gets one
  `REFUSED` line, after a second's wait, and the connection is closed. A connection has 5 seconds for its handshake and
  `HELLO`, and at most 8 can wait at once.
- While the link is `wifi` the Weigh Station answers connections from the home network ranges (the private IPv4 ranges,
  link-local and the IPv6 local ranges), because a panel dials in from an address the router hands out; the token and the
  pinned certificate decide who gets in.
- The Wi-Fi password is stored in the panel only. It is never written to the settings, the state folder or a log; it
  appears only in the line that goes down the USB cable.
- The set-up lines are accepted over USB only.

**Return to USB.** `sudo spoolwarden weigh-station panel-wifi --off` removes the token, sets `station.panel_link` back to
`usb` and applies it. With the panel plugged in by USB it also tells the panel to forget its Wi-Fi settings; it ends
with **The panel is back on the USB cable.** If the panel does not confirm that, the command says so (**The panel did
not confirm that it forgot its Wi-Fi settings; its token is gone, so it can no longer connect.**). Without the panel on
USB it only removes the token: the panel keeps its Wi-Fi settings but can no longer connect. To make it forget them,
plug it in and run the command again.

**What still needs the USB cable.** The set-up, `--off` telling the panel to forget, and every firmware write: the Weigh
Station writes firmware only to a panel it finds on USB. A panel on firmware 14 or later that already has the bundled
layout gets the program image alone and keeps its Wi-Fi set-up. A panel that gets the whole image (one on firmware 13 or
older, a blank board, one whose version cannot be read, or one older than a firmware that changes the flash layout)
loses its stored Wi-Fi set-up; after that the Weigh Station reports **The panel was flashed from
scratch, so its Wi-Fi set-up is gone. On the Weigh Station's computer, run: sudo spoolwarden weigh-station panel-wifi**

## Build, flash and test

Paths in this section are relative to `station/` in the repository.

The station keeps a C3 panel's firmware current itself. `panel/firmware/intake-panel.bin` (a merged image written at
address 0) and `panel/firmware/VERSION` ship in each release and are installed to `/opt/filament-kit/resources/panel/`.
When a C3 panel's HELLO reports a different version, the service flashes the bundled build over USB with esptool,
then finds the panel again. That includes going back to an older version after a rollback. It tries once per bundled
version per run; if the flash doesn't take, it logs that and uses the panel as it is. `station.panel_flash` set to
false (`STATION_PANEL_FLASH=0`) turns this off. `/state` shows the running version as `panel_version`. A panel whose
HELLO has no chip token is an ESP8266 on firmware 9 or older: the station logs it as old firmware, uses it, and never
flashes it.

**First flash of a blank C3 board.** A new board has no firmware, so it can't answer HELLO. Plug it into the station
PC and run:

```
sudo spoolwarden station flash-panel
```

It stops the station, lists the C3 ports that give no HELLO, and asks before flashing each one. After each flash it
checks for HELLO, then it restarts the station. A board that already answers is left alone.

To build and release updated firmware:

1. Edit `panel/src/`, and bump `VERSION` in `main.cpp`.
2. Run `sh panel/build.sh`. It builds the `esp32-c3-supermini` PlatformIO environment and writes the merged image
   (bootloader, partition table and application at 0x0) as `panel/firmware/intake-panel.bin`. It needs esptool 5.6.0;
   see the header of `build.sh`.
3. Commit the source and the refreshed `panel/firmware/` together; a release carries them. After
   `sudo spoolwarden update` on the station, the service restarts and reflashes the panel within seconds. The journal
   shows `flashing button panel on /dev/ttyACMn with firmware N`, then `button panel on /dev/ttyACMn (firmware N)`.

`modules apply` (run by `install.sh`, and by `spoolwarden modules enable station` when the station module is switched
on later) installs piper-tts (the `[station-tts]` extra) and the Piper voice wherever the station module is on: into
`/opt/filament-kit/resources/voice` (60-80 MB), from one pinned piper-voices commit and checked against the pinned
hashes, skipped when offline (run `sudo spoolwarden modules apply` again later). A file that doesn't match is a
warning, never a failed install: espeak-ng speaks. Nothing is downloaded with `station.speech` off, with `station.tts`
set to `espeak` (`sudo spoolwarden config`, then **7) Station voice**), or with `SPOOLWARDEN_STATION_TTS=espeak` (the old name `FK_STATION_TTS` works too). It also
installs espeak-ng and ffmpeg and gives the service the `video` group for the webcam.

Offline tests (Linux / WSL):

- `panel/test/test_core/test_main.cpp`: the panel_core logic (line parser, lamp and button timing, speech conversion and volume), the BME280
  compensation against the datasheet example, and the AHT20 CRC and decoding (`pio test -d station/panel -e native`).
- `server/tests/test_station_flow_panel.py` drives the flow and the panel relay against a fake
  server and a recording serial port; `test_station_flow_e2e.py` runs the flow against the real kit API (TLS, fake
  inventory, fake Claude); `test_station_panel.py` covers speech framing and timing, the photo and AIR; and
  `test_station_voice.py` the Piper voice and its download.

## Third-party notices

**Speech voice.** Piper (piper-tts, GPL-3.0-or-later) speaks with `en_US-libritts_r-medium` from the Piper voices
repository (rhasspy/piper-voices). Its model card gives the dataset as LibriTTS-R (Koizumi et al., 2023,
http://www.openslr.org/141/), licensed CC BY 4.0. To use the public-domain `en_US-ljspeech-medium` voice (LJ Speech)
instead, set `station.voice` to it and run `install.sh` again, or point `STATION_PIPER_VOICE` at its model.

**Panel firmware.** It is built with the ESP32 Arduino core (LGPL-2.1) and uses the U8g2 library by olikraus (BSD-2-Clause) and two of its fonts:

- `u8g2_font_6x10_tf` (body text and the air line): X11 Misc-Fixed 6x10, "Public domain terminal emulator font".
- `u8g2_font_helvB10_tf` (titles): derived from the X11 font HELVB10.BDF. Its licence asks for this notice:

  > Copyright 1984-1989, 1994 Adobe Systems Incorporated.
  > Copyright 1988, 1994 Digital Equipment Corporation.
  >
  > Adobe is a trademark of Adobe Systems Incorporated which may be registered in certain jurisdictions. Permission to
  > use these trademarks is hereby granted only in association with the images described in this file.
  >
  > Permission to use, copy, modify, distribute and sell this software and its documentation for any purpose and
  > without fee is hereby granted, provided that the above copyright notices appear in all copies and that both those
  > copyright notices and this permission notice appear in supporting documentation, and that the names of Adobe
  > Systems and Digital Equipment Corporation not be used in advertising or publicity pertaining to distribution of
  > the software without specific, written prior permission. Adobe Systems and Digital Equipment Corporation make no
  > representations about the suitability of this software for any purpose. It is provided "as is" without express or
  > implied warranty.
