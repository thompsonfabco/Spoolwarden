This project will forever be free - but if you want to give me money, I'll take it. https://ko-fi.com/thompsonfabco

# Spoolwarden

Spoolwarden keeps track of your 3D printer filament. It runs on a small computer at home, keeps every spool you
own in its built-in inventory, and connects those spools to your printers: add
a spool from your phone, load it into a printer slot, and the printer gets the right filament setting while the
filament it uses comes off that spool. It also builds Slicer presets for every filament you own.

One command installs Spoolwarden. The Features menu lets you choose features and shows their dependencies.
AI is optional. Bambu Lab printers are supported as listed below; Klipper printers connect through Moonraker, and
Prusa CORE One L has an experimental local PrusaLink integration; physical validation is pending. Printer specifications are stored in editable data files. Automatic updates are optional. The whole of Spoolwarden is free software (GPL-3.0).

## Designed so you can be lazy

Add a spool by hand or use the optional local or cloud Label Reader to identify it from a photo. Confirm the result, build a slicer preset from the Filament Catalog and let Slicer Sync install it on your PC. Load a spool from the app or tap its NFC tag at a configured printer. Spoolwarden records its location and deducts filament usage from the inventory when the printer reports it.

![Spoolwarden architecture showing the Hub, apps, Slicer Sync, Home Assistant, Label Reader, Weigh Station, Tag Reader, and Bambu Lab and Klipper printers](docs/images/spoolwarden-architecture.svg)

## Track everything

See supported printer status and camera feeds, loaded spools, usage and costs in one place. Core operation stays on your network without a mandatory cloud account or telemetry. Cloud AI, Web Push, explicit correction sharing and external integrations are optional.

<a id="business-use-a-ok"></a>
## Security-minded, without being obnoxious

HTTPS, device pairing and configurable security controls protect the Hub on your network. For business use, the optional [Enterprise feature](docs/enterprise.md) adds user accounts, roles, authentication policies and audit logging. Spoolwarden is free for home and business use.

## What you need

- A computer running **Ubuntu 24.04 or newer** on your home network that stays on (an old laptop or a mini PC).
- Optional: an Android phone (Android 10 or newer), or a phone or computer with a browser for the web app.
- Optional: supported Bambu Lab or Klipper/Moonraker printers on your network, or a Prusa CORE One L for experimental PrusaLink support. Inventory works without printers.
- Optional: a Windows or Linux PC for Slicer Sync, an Anthropic API key for cloud label recognition, and compatible scale and tag reader hardware for the Weigh Station.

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

Your spools are managed in the app, the web app and the Hub page. Port 7912 is the
Klipper and Spoolman-compatible API port, which has no sign-in and answers only the Klipper printers you register and the
clients you list, never the rest of the network; a browser that opens it gets one short page with the way to the Hub. If
something doesn't work, `sudo spoolwarden status` on the Hub checks everything and says what to do about a failing line.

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
  Slicer Sync installs supported Slicer presets on your Windows or Linux PC. [PrusaSlicer and SuperSlicer](docs/user-guide.md#prusaslicer-and-superslicer) have separate installation and recovery workflows.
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
| `printers` | Bambu Lab printer integration; experimental Prusa CORE One L status and job controls | `server` |
| `presets` | Slicer presets and Slicer Sync | `server`; Windows or Linux PC for the desktop client |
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
| `print_management` | Opt-in Enterprise print management; available controls depend on the selected capabilities and printer qualification | `server`, `enterprise`, reachable Enterprise PostgreSQL store |

## The phone app

On Android, install `spoolwarden.apk` from the Releases page (Android 10 or newer), run `sudo spoolwarden pair`
on the Hub and scan the QR code it prints: [Install the app](docs/install-android-app.md), then [Using the app](docs/android-app.md) for printers and spools. On an iPhone
or in any phone browser, the Hub serves the same tasks as a web app you can put on the home screen (on your home network):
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
there. It talks to the Hub at its home address (`https://<hub>.local:<port>/reader`): make its token with `sudo spoolwarden tag-reader new-token --name printer-1`. For
no-toolchain setup, run `sudo spoolwarden tag-reader flash` or use **Flash a device** on the Hub page (see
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
not yet confirmed on a printer. Klipper printers that run Moonraker work too (v0.4.0): [Klipper printers](docs/klipper.md). Prusa CORE One L has experimental PrusaLink discovery, progress and pause/resume/stop support. Physical printer validation is pending; other Prusa models are not claimed. [Configure a Prusa CORE One L](docs/user-guide.md#prusa-core-one-l).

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
- `sudo spoolwarden update --rollback`: goes back to the retained version for ordinary updates. It cannot reverse the 0.8.0 migration from Spoolman; follow the [migration recovery guide](docs/going-back-to-spoolman.md).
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
`--purge` deletes those too (it asks you to type `purge`). A Hub on PostgreSQL is purged only when shown a [proven backup or export](docs/enterprise.md#proof-before-a-purge). What stays behind, and what to do if there is no kept copy of the release: [Install the Hub, Uninstall](docs/install-server.md#uninstall).

<a id="more"></a>
## Documentation

- [docs/install-server.md](docs/install-server.md), [docs/install-android-app.md](docs/install-android-app.md), [docs/android-app.md](docs/android-app.md),
  [docs/install-iphone-web-app.md](docs/install-iphone-web-app.md): the how-tos.
- [docs/user-guide.md](docs/user-guide.md): Setups, every command, printers and slot mapping, Slicer presets,
  the Weigh Station, the Claude connector and the web app, remote access, order history, troubleshooting.
- [docs/klipper.md](docs/klipper.md): Klipper printers (Moonraker), the Klipper add-on and Spool Sync.
- [docs/compatible-inventory-api.md](docs/compatible-inventory-api.md): the compatible inventory API for your other tools, and who may use it.
- [Hub manual](docs/hub-manual.md): browser-based Hub operation and administration.
- [Workshop operations guide](docs/workshop-operations.md) covers spool history, stock planning, reports, maintenance, storage monitoring, alert delivery, backups and update checks.
- [Security settings](docs/security-settings.md) and [Enterprise administration](docs/enterprise.md): access, security and recovery.
- [Datastore modes and storage contracts](docs/architecture/datastore-mode.md): database mode selection, recovery commands and boundaries.
- [Print Management configuration and safe shutdown](docs/print-management-release-runbook.md).
- [Known limitations](docs/known-gaps.md): current restrictions and hardware validation.

Contributor and integrator references: [architecture diagrams](docs/diagrams/index.html), [extensibility contracts](docs/architecture/EXTENSIBILITY_FRAMEWORKS.md), [maintainability standards](docs/architecture/MAINTAINABILITY_STANDARDS.md).
- [The Filament Catalog](#the-filament-catalog): the Hub's own library is the catalogue; SpoolmanDB is not used.

Spoolwarden is GPL-3.0 (see [LICENSE](LICENSE)). What else a release contains or installs, and under what
terms: [THIRD-PARTY.md](THIRD-PARTY.md).

## Project website

Visit the [Spoolwarden project repository](https://github.com/thompsonfabco/Spoolwarden) for feature overviews, documentation and project architecture.
