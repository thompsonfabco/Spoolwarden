# Spoolwarden weigh station for the Elecrow CrowPanel P4

**Engineering build 0.1.0-dev · unstable-crowpanel-p4 · 800 × 480 · V1.0 only**

The station runs on the CrowPanel Advance ESP32-P4 5.0. It uses a PN532 to identify individual spools, a DYMO M10 USB postal scale (1772057) for gross weight and a UVC webcam for label photos. The local Spoolwarden Hub owns recognition, the proposed remaining weight, inventory and checkout. The CSI connector stays unused. There is no ADC or external scale controller in this target.

**Keep J16 disconnected on an unqualified panel.** The V1.0 schematic has two 5.1 kΩ pull-downs on CC and incoming diode paths on VBUS. A powered hub alone does not establish a valid host attach or a safe power path. Neither firmware profile can change that circuit. The standard image omits USB host startup. It cannot read the M10 or camera.

| Profile | Intended use |
|---|---|
| `standard` | Display, touch, PN532, audio, Wi-Fi and Hub integration. USB host disabled in the binary. |
| `usb-bench` | Supervised qualification only, after independent verification of connector roles, attach, protected power, current limits and absence of backfeed. Forces full/low speed on the P4 HS controller. Requires one powered hub tier. |

The images target **P4 silicon revisions 1.0 through 1.99**, 16 MiB flash, 32 MiB PSRAM and the Elecrow 5-inch RGB wiring. V1.0 on a PCB does not identify the silicon. Keep the original panel backup, C6 companion and service recovery path. Verify the physical chip, memory and board before choosing an image. No board, scale, camera, hub, NFC reader, installed C6 version or OTA rollback has been physically qualified. Neither image is a release.

## What works with the existing Hub

In **Set up**, enter the Wi-Fi name, password and trusted Hub host or IPv4 address with its HTTPS port. The default port is 443. An empty password selects an open WLAN. Use **Pair** and compare all six digits, including leading zeros, with the trusted Hub setup page before approval. The device stores a SHA-256 pin of the exact leaf certificate and a station token. **Settings → Network** repairs Wi-Fi without changing a paired origin. After an intentional certificate change, use **Forget** and revoke the old credential at the trusted Hub. A pending action disables this reset.

At Spoolwarden `c478cb07` the Hub offers station pairing, hello and tag lookup. The Hub on this unstable branch additionally supports inspection sessions, label uploads and recognition, correction review and gross-weight preview. A missing P4 session route (404/405) followed by a valid authenticated hello selects **read-only** lookup. An authentication or pin failure stops automatic attempts. An expired Hub session discards the local review and reconnects; scan the spool again. A conflicting nonmutating event requests a fresh snapshot without reinstating a local weight hold. While offline the display can still show local tag IDs and qualified scale readings. **Settings → Tools** allows a local camera test on a qualified bench setup. Test captures stay local.

The [P4 v1 contract](PROTOCOL.md) supports existing-spool weight updates, new-spool intake with NFC linking, and weighed or unweighed returns on explicitly provisioned native v2 inventories. Default v1 and contributed inventories remain inspection-only. Inventory and its receipt are committed atomically; audit, intake history, profile and printer follow-up effects remain pending. The firmware never sends a legacy save, return or recognition request. Hub-generated speech requires the configured synthesis engine and FFmpeg; optional local microphone transcription supports label name, vendor and material corrections; coordinated phone label handoff is available through the Hub Devices page. The screen sequence is exercised with synthetic data and native Hub transactions have server integration tests. Physical end-to-end intake, USB and voice qualification remain outstanding. The optional local recognizer setup and spoken correction contract are in [PROTOCOL.md](PROTOCOL.md). Embedded stations now register on the Hub Devices page without an inbound station URL. Voice preferences are shared with the existing Hub voice settings; a test phrase can be queued for a selected idle station.

## Board connections

Reference inputs are the Elecrow `ESP32-P4 Display 5.0 inch V1.0.sch` drawing (SHA-256 `70865021c5de51ee927285572b14609079ea7588e5f79243e919a41fdc6cd669`) and the [Elecrow V1.0 examples](https://github.com/Elecrow-RD/-CrowPanel-Advanced-5inch-ESP32-P4-HMI-AI-Display-800x480-IPS-Touch-Screen/tree/7fb059ac5129030a22e022d65f61383bda6867ac/example/V1.0/idf-code).

| Circuit | Wiring and initialization |
|---|---|
| J1 service | CH340K serial bridge for P4 diagnosis and recovery. J16 is the native USB interface. |
| J13 PN532 | 1 SCL GPIO46, 2 SDA GPIO45, 3 3.3 V, 4 ground. Use I²C mode, verify orientation, 3.3 V compatibility, pull-ups and rail margin. No IRQ or reset wire. |
| Shared bus | Controller 0, PN532 at 100 kHz, STC8 at 0x2F, GT911 at 0x5D or 0x14. GPIO42 interrupt and open-drain reset on GPIO36 shared with BOOT. |
| RGB | 18 MHz starting clock, RGB565, double framebuffer in PSRAM. Display data and timings in `main/board.c`. |
| Audio | PDM clock/data on 24/25, I²S WS/BCLK/data on 21/22/23. STC8 controls the amplifier. |
| Wi-Fi | ESP-Hosted C6 SDIO slot 1, CMD 54, CLK 53, D0–D3 52/51/50/49, reset 20. This build leaves the companion image untouched. |

## Reproduce the builds

Use a clean Linux shell from this directory in a complete Spoolwarden checkout. The reader includes the existing `../panel/lib/panel_core/src/pn532.h` codec. Install Git, GCC, CMake, Ninja, Flex, Bison, gperf, Python 3.12, Python venv support and the OpenSSL, libffi and libusb development packages. The build extracts both pairing format strings from the Hub source in this checkout. It checks their argument order without importing the server or installing server dependencies. Use a fresh location for the SDK.

```bash
export IDF_PATH="$HOME/sdk/esp-idf-crowpanel"
export ESP_USB_PATH="$PWD/.deps/esp-usb"
mkdir -p "$HOME/sdk" .deps
git clone --no-checkout https://github.com/espressif/esp-idf.git "$IDF_PATH"
git -C "$IDF_PATH" checkout --detach f055aa2808c74600d73215977dc53365f2b4010d
git -C "$IDF_PATH" submodule update --init --recursive --depth 1
git clone --no-checkout https://github.com/espressif/esp-usb.git "$ESP_USB_PATH"
git -C "$ESP_USB_PATH" checkout --detach ffbf600fed48d03f80132e8ab3fe38c74ca72fe8
bash "$IDF_PATH/install.sh" esp32p4
source "$IDF_PATH/export.sh"
idf.py -B build build
idf.py -B build-bench -DSDKCONFIG=sdkconfig.usb \
  -DSDKCONFIG_DEFAULTS='sdkconfig.defaults;sdkconfig.radio;sdkconfig.bench' build
grep -Fx '# CONFIG_WS_USB_BENCH is not set' sdkconfig
grep -Fx 'CONFIG_WS_USB_BENCH=y' sdkconfig.usb
bash tests/run.sh
```

The pinned IDF identifies as 6.1.1. Use `dependencies.lock`, the specified USB checkout and its HID/UVC components together. Host tests need OpenSSL development headers, Python `cryptography`, and the managed cJSON and LVGL 9.3.0 trees populated by IDF. The scripts compile the production core and mock only the controller's platform boundaries. LVGL writes 800 × 480 reference screens to `build-host/*.ppm`. To instrument host application code, set `SANITIZE=1`. The separately built LVGL static library and Python crypto tests are outside that instrumentation.

Each build directory has its own `flash_args`, `flasher_args.json`, bootloader, partition table, initial OTA data and `spoolwarden_cp5.bin`. Do not mix sets or overwrite an active unit's partition table, NVS or OTA state for an application update. The image uses two 5 MiB app slots, with a separate 4 MiB OTA policy limit. See [OTA.md](OTA.md) for the signature and rollback design. Installation over the network is disabled with the default empty key. The firmware CI creates isolated short-lived artifacts, without release tags, stable feeds, private keys or deployment.

## Driver behavior and remaining qualification

- The reader reports one Type A UID per presentation. A one-second observed absence rearms the same UID. A different UID prompts before discarding work. The read-only format matches the Hub, including unpadded bytes.
- The M10 candidate is low-speed `0922:8003` with a matching scale report descriptor. A six-byte ID 3 report carries status, unit, signed decimal exponent and unsigned little-endian reading. The display shows gross. Keep physical HOLD off. Require zero before placement, stable and in range, sample age at most 3 seconds and local review at most 30 seconds. The Hub supplies the minimum and computes tare. Confirm actual VID/PID, raw format, idle behavior, physical HOLD and reporting cadence on the owned M10.
- The webcam must advertise full-speed MJPEG. Tools selects 1920 × 1080, 1280 × 720 or 640 × 480 explicitly. The driver examines interval, negotiated size, endpoint, framing and transfer budget. A missing mode fails visibly. The P4 decodes the captured JPEG to a thumbnail. The actual $6 camera's focus, format and ability to operate concurrently with the M10 are unknown.
- Host validation cannot establish panel timing, RF, electrical loading, PSRAM contention, microphone polarity, power loss during flash, live TLS, Hub authorization or usable recognition quality. Bench qualification and independent review remain open.
- Prototype credentials use ordinary unencrypted NVS. Use isolated test credentials. English controls and bundled Montserrat glyphs have limited language coverage. Brightness, volume and requested mode reset at boot. Each transfer opens its own pinned HTTPS connection. Control and binary transfers share one worker, so a slow transfer can delay commands. Keep the board unqualified for production pending timing, credential protection, localization and recovery testing.
