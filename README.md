This project will forever be free - but if you want to give me money, I'll take it. https://ko-fi.com/thompsonfabco

# Spoolwarden

Spoolwarden keeps track of your 3D printer filament. It runs on a small computer at home, keeps every spool you
own in its built-in inventory, and connects those spools to your printers: add
a spool from your phone, load it into a printer slot, and the printer gets the right filament setting while the
filament it uses comes off that spool. It also builds Slicer presets for every filament you own.

One command installs Spoolwarden. The Features menu lets you choose features and shows their dependencies.
AI is optional. Bambu Lab printers are supported as listed below; Klipper printers connect through Moonraker, and
Prusa support is planned. Printer specifications are stored in editable data files. Automatic updates are optional. The whole of Spoolwarden is free software (GPL-3.0).

## Designed so you can be lazy

Spoolwarden has all the automation you could want: A fully-realized installation with all the optional features enabled can read your spool with a camera and use local and/or cloud AI to figure out what it is. After it's identified and you confirm, the manufacturer's suggested temperatures are pulled from the local filament catalog and used to automatically build a filament preset. This preset can then be automatically synced to your slicer via a small client program, and all you're left to do manually is select it from the list. 

Ready to load a spool into your printer? Simply scan it on the Tag Reader attached to your printer and stick it in an AMS slot - the software will figure out which one and automatically configure it just like a Bambu spool, but with a full inventory system behind it. Plus: Support to take that same spool over to your Klipper-based printer, tap it against a simple USB RFID reader, and get all the same benefits as on your Bambu printer.

![Spoolwarden architecture showing the Hub, App on Android, Web app, Hub page, Slicer Sync, Home Assistant, Label Reader, Weigh Station, Tag Reader, and Bambu Lab and Klipper printers](docs/images/spoolwarden-architecture.svg)

## Track everything

Use the hub as your one-stop information clearinghouse. You can see camera feeds from your printers all on the same page, regardless of brand. You can see what filaments are currently loaded in each of your printers. The analytics page lets you capture all sorts of interesting information, such as how much filament you've used in the past month, and your spend for that filament. Core operation stays on your network, with no mandatory cloud account or telemetry. Cloud AI, Web Push, explicit correction sharing and external integrations are optional; leave them disabled for local operation. Free, forever.

## Security-minded, without being obnoxious

I've worked a 20-year career in IT and understand that security - even for something like your printer filament inventory - is important for even a home user, and paramount for business. The system has been designed with network security and privacy in mind: From two-way pairing confirmation for devices to HTTPS as the default for all communications, this system is built to help protect your data by default. That said, perhaps you're a home user and aren't worried about others getting on your network. No problem: Many of Spoolwarden's security features are toggleable right from the Hub settings. Turn some off and make your life easier. 

## Business use A-OK

Spoolwarden is always free. Use it in your business - I don't mind.

Plus: Are you a print farm owner and you're worried about having several employees access the system? Install the optional Enterprise feature to add in multi-user login support and role-based security. (Available as an opt-in feature since v0.7.0; see [Enterprise documentation](docs/enterprise.md).)

## What you need

- A computer running **Ubuntu 24.04 or newer** on your home network that stays on (an old laptop or a mini PC).
- An **Android phone** (Android 10 or newer), or an **iPhone** for the web app.
- One or more **Bambu Lab printers** on the same network. Spoolwarden works without a printer too, as a spool list.
- Optional: a Windows PC with Bambu Studio (for Slicer presets), an Anthropic API key (for the Label Reader's Cloud
  engine), a USB scale and a tag reader (for the Weigh Station).

## Install

On the Ubuntu computer, open a Terminal, paste this line and press Enter:

```bash
curl -fsSLO https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh
```

If it says `curl` is not found, use this line instead:

```bash
wget -q https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh
```

It downloads the installer (`get.sh`) and runs it. The installer fetches the newest release, checks its
signature, and asks a few questions (pressing Enter at each one is fine; the first is whether to finish setting up in your browser, **Guided Setup**). At the end it shows a QR code for pairing your phone, or with Guided Setup the Hub's address and its setup code. A new Hub is on port 443, so its address has no port. Step by step, with every question and what you see:
**[Install the Hub](docs/install-server.md)**.

Spoolwarden is in beta. See [Known limitations](docs/known-gaps.md).

Then, on your phone:

- **Android:** [Install the app](docs/install-android-app.md) and pair it with the Hub, then see [Using the app](docs/android-app.md) for printers and adding spools.
- **iPhone** (or any phone browser): [Use the web app on an iPhone](docs/install-iphone-web-app.md).
- **Then, in the app:** set up your printer, map its slots and load a spool:
  [Set up a printer](docs/android-app.md#2-set-up-a-printer).

Optional afterwards: Slicer Sync for Slicer presets in Bambu Studio ([Pair your PC](#pair-your-pc)), a Weigh Station with
a scale and a tag reader ([Weigh Station](docs/user-guide.md#intake-station)), and a
[Tag Reader](#tag-reader).

Your spools are managed in the app, the web app and the Hub page. Port 7912 is not a web page: it is the
Klipper and Spoolman-compatible API port, which has no sign-in and answers only the Klipper printers you register and the
clients you list, never the rest of the network. If something doesn't work, `sudo spoolwarden status` on the Hub checks everything and says
what to do about a failing line.

A Hub that still runs Spoolman is moved to the built-in inventory by an update you start yourself; turn its automatic
updates off first (`sudo spoolwarden features off updates`):
[Update a Hub that still runs Spoolman](docs/update-from-spoolman.md), and [Going back to Spoolman after a migration](docs/going-back-to-spoolman.md).

Everything else (every command, printers and slot mapping, Slicer presets, the Weigh Station, the Claude connector, remote
access) is in the **[user guide](docs/user-guide.md)**.

## What it does

- **Add spools** from the app (Android) or the web app: type them in, or pick a filament you already have.
  The optional **Label Reader** identifies filament from photos using a local reader or the cloud reader (which requires an Anthropic API key). Manual entry works without either.
- **Load a spool into a printer slot** from the app, or tap its NFC tag on a Tag Reader: the printer gets the
  right filament setting and the inventory the spool's new location. Filament used in a print comes off the right
  spools, after a one-time slot mapping.
- **Build Slicer presets**: a Bambu Studio (and, if you like, OrcaSlicer) preset for every filament line you own
  (a line is a brand's product, without the colour);
  Slicer Sync installs them on your Windows PC.
- **Weigh a spool and read its tag** at a Weigh Station (USB scale and tag reader), **back up** every night, and
  **update** from signed releases (by hand, or daily with the Automatic updates Feature).

<a id="modules"></a>
## Features

Spoolwarden is made of Features. A **Setup** is a ready-made set: **Hub** (the default) is the Hub service with its built-in inventory,
printers, Slicer presets and backup; **Weigh Station only** is only the Weigh Station; **Hub with Weigh Station** is both. AI, web access,
remote access, orders, the Filament Catalog and automatic updates are off until you turn them on. Change them any time with
`sudo spoolwarden features menu`: a checklist where each Feature says what it needs. Turning a Feature off never deletes its data.

| Feature | What it is | Needs |
|---|---|---|
| `server` | Hub service: pairing, inventory, API, Hub page, avahi announcement | nothing |
| `ai_intake` | **Optional AI**: Label Reader: Cloud (Claude) reads spool labels from photos | `server`, an Anthropic API key |
| `printers` | Bambu Lab printers: discovery, usage, slot mapping, camera | `server` |
| `presets` | Slicer presets: builds for Bambu Studio and OrcaSlicer, and Slicer Sync | `server`, a Windows PC with Bambu Studio |
| `library` | Filament Catalog: downloaded on request, then a daily update | nothing |
| `backup` | Nightly backup of the inventory database, settings and state | nothing |
| `station` | Weigh Station: USB scale and PN532 reader, read-only HTTP | a DYMO M10 USB scale and a PN532 tag reader |
| `web` | Web access: the web app and the Claude connector (MCP), on top of the Hub service | `server`, an https address (`web.public_url`) |
| `remote` | Remote access: nginx in front of web access, and a public https name (certbot) | `web`; for a public name: DNS, ports 443 and 80 |
| `orders` | Order history file for the shop tools | `ai_intake` (order matching needs the Claude reader), an order history file (`orders.file`) |
| `updates` | Automatic updates: a daily check for a new signed release; installs it and keeps the one before | nothing |
| `klipper` | Klipper printers through Moonraker: discovery, spool loads, usage log, camera ([docs/klipper.md](docs/klipper.md)) | `server`, a Klipper printer with Moonraker |
| `local_intake` | **Optional AI**: Label Reader: On this Hub, a label reader on your own network reads spool photos, no cloud | `server`, the local reader service (local_intake.url) |
| `enterprise` | Multi-user logins, custom roles, LDAP/LDAPS, SAML and OIDC SSO, SCIM provisioning, local-account MFA, user activity tracking with SIEM forwarding, ACME certificates, an optional client-certificate (mTLS) requirement on the Hub port, and an outbound firewall ([docs/enterprise.md](docs/enterprise.md)) | `server` |
| `environment_monitoring` | Optional storage observations, material policies and manual drying history | `server` |
| `print_management` | Opt-in Enterprise print management: job submission, print queues, fleet planning, work orders, native gateways, and analytics | `server`, `enterprise` |

## The phone app

On Android, install `spoolwarden.apk` from the Releases page (Android 10 or newer), run `sudo spoolwarden pair`
on the Hub and scan the QR code it prints: [Install the app](docs/install-android-app.md), then [Using the app](docs/android-app.md) for printers and spools. On an iPhone
or in any phone browser, the `web` Feature (Web access) gives the same tasks as a web app you can put on the home screen:
[Use the web app on an iPhone](docs/install-iphone-web-app.md). `sudo spoolwarden devices` lists paired phones, and `sudo spoolwarden devices forget <device>` removes one.
Both apps and the Hub page show **alerts** (filament ran out, print paused, failed or finished, printer error, storage almost full, spool running low, device
stopped answering), and the app (Android) can notify you with the app closed: [Alerts](docs/user-guide.md#alerts).

## Pair your PC

For Slicer presets in Bambu Studio: install `spoolwarden-sync-setup-<version>.exe` from the Releases page on the
Windows PC with Bambu Studio, run `sudo spoolwarden pair --slicer-sync` on the Hub and paste the link it prints into
the setup's console. It keeps both stable and Beta Bambu Studio current (v0.4.0). Step by step: [Pair your PC](docs/user-guide.md#pair-your-pc) in the guide. On Linux, use
`spoolwarden-sync-linux-x86_64-<version>.tar.gz` instead: [Slicer Sync on Linux](docs/user-guide.md#pc-sync-on-linux).

<a id="the-reader"></a>
## Tag Reader

A Tag Reader is a small ESP32-C3 box next to the printer: tap a spool's tag, turn the knob to a slot, and the spool is loaded
there. It talks to the `web` Feature: make its token with `sudo spoolwarden tag-reader new-token --name printer-1`. For
no-toolchain setup, run `sudo spoolwarden tag-reader setup` or use **Flash a device** on the Hub page (see
[reader/README.md](reader/README.md)); its API and firmware build are in [reader/README.md](reader/README.md), and its
parts and wiring in the [hardware guide](https://github.com/thompsonfabco/Spoolwarden-Hardware/tree/main/devices/printer-station).

## Home Assistant

Install the HACS-ready `spoolwarden-home-assistant` custom integration in Home Assistant to bring Hub health, printers,
slots, cameras, and live alerts into your dashboards and automations. Run `sudo spoolwarden pair --home-assistant` on
the Hub for a read-only `viewer` pairing, or add `--control` if you want Home Assistant services to pause, resume, or
stop prints, toggle the chamber light, and load or unload spools.

## Supported printers

Every Bambu Lab printer the hardware data file describes: H2D, H2D Pro, H2S, H2C, X2D, P2S, X1 Carbon, X1, X1E,
P1P, P1S, A1 mini, A1 and A2L, with any number of AMS, AMS 2 Pro, AMS HT and AMS Lite units and the external
spool holders. Slots are labelled by unit and position: A1 ... Z4, then AA1 ..., HT-A ... for AMS HT units, and
Ext (or Ext-L / Ext-R) for the external holders. Slot mapping has been physically validated on the H2D, X2D and P2S; on the other models it is
not yet confirmed on a printer. Klipper printers that run Moonraker work too (v0.4.0): [Klipper printers](docs/klipper.md). Prusa printers are planned.

The facts about each model and unit live in a data file (`bambu_hardware.xml`), not in the program, and updates
bring new versions of it. To correct or add something yourself, see
[Your own printer data](docs/user-guide.md#your-own-printer-data-override).

Printers are found on the network (the computer must be on the same network segment; allow UDP 2021 and 1990 if
it runs a firewall). Add one by hand with `sudo spoolwarden printer add`. See
[Bambu Lab printers](docs/user-guide.md#bambu-lab-printers).

## Updates and rollback

- `sudo spoolwarden update --check`: says whether a newer release is out.
- `sudo spoolwarden update`: downloads it, checks its signature and hash as the installer does, and installs it.
  Your spools, settings and paired phones stay, and the version it replaced is kept. It does nothing while a
  printer is mapping slots or loading a spool. When the release carries a newer app (Android), paired phones
  offer it on their home screen.
- `sudo spoolwarden update --rollback`: goes back to that version.
- `sudo spoolwarden features on updates`: checks every day and installs on its own. Details:
  [Update](docs/user-guide.md#update).

<a id="the-filament-library"></a>
## The Filament Catalog

Published filament specs (temperatures, speeds) for Slicer presets. It is optional and nothing needs it: ask for it
with `sudo spoolwarden catalog update`, or turn on the `library` Feature to also check daily. See
[Filament Catalog updates](docs/user-guide.md#spec-library-updates).

## Where your data lives

| Path | What |
|---|---|
| `/etc/filament-kit` | Settings (`config.json`), the Hub's certificate, the API key, the web passphrase, your hardware file |
| `/var/lib/filament-kit` | Paired phones, printers, slot maps, usage, the Hub's events and alert settings, Slicer presets, the Filament Catalog, Tag Reader tokens |
| `/var/lib/filament-kit-web` | The web app's own state (v0.4.0): Claude connector sign-ins, its token, push keys |
| `/var/lib/spoolwarden-inventory` | The inventory database (your spools) |
| `/var/backups/filament-kit` | Nightly backups (14 days) |
| `/opt/filament-kit` | The program; `/opt/filament-kit/releases` keeps the verified releases for rollback |

## Uninstall

`sudo spoolwarden uninstall` removes the programs and keeps your spools, settings and backups;
`--purge` deletes those too (it asks you to type `purge`). What stays behind, and what to do if there is no kept copy of the release: [Install the Hub, Uninstall](docs/install-server.md#uninstall).

## More

- [docs/install-server.md](docs/install-server.md), [docs/install-android-app.md](docs/install-android-app.md), [docs/android-app.md](docs/android-app.md),
  [docs/install-iphone-web-app.md](docs/install-iphone-web-app.md): the how-tos.
- [docs/user-guide.md](docs/user-guide.md): Setups, every command, printers and slot mapping, Slicer presets,
  the Weigh Station, the Claude connector and the web app, remote access, order history, troubleshooting.
- [docs/klipper.md](docs/klipper.md): Klipper printers (Moonraker), the Klipper add-on and Spool Sync.
- [docs/compatible-inventory-api.md](docs/compatible-inventory-api.md): the compatible inventory API for your other tools, and who may use it.
- [Hub manual](docs/hub-manual.md): browser-based Hub operation and administration.
- [Workshop operations guide](docs/workshop-operations.md) covers spool history, stock planning, reports, maintenance, storage monitoring, alert delivery, backups and update checks.
- [Known limitations](docs/known-gaps.md): limitations and outstanding validation.
- [The Filament Catalog](#the-filament-catalog): the Hub's own library is the catalogue; SpoolmanDB is not used.

Spoolwarden is GPL-3.0 (see [LICENSE](LICENSE)). What else a release contains or installs, and under what
terms: [THIRD-PARTY.md](THIRD-PARTY.md).

## Project website

Visit the [Spoolwarden project repository](https://github.com/thompsonfabco/Spoolwarden) for feature overviews, documentation and project architecture.
