# Spoolwarden Hub User & Administrator Manual

The **Spoolwarden Hub** console is the browser-based management interface for your Spoolwarden server, served over HTTPS on your local network at:

```text
https://<hostname>.local/setup
```

New installations use HTTPS port 443 when available. Existing installations retain their configured port; include it in the address when it is not 443. Hub access is restricted to your local area network (LAN). Every page shares a consistent layout:

- Top bar: Displays the Hub name and installed version (for example, `Spoolwarden / Workshop hub 0.8.0`), the **Setup Code / Unlock** badge (`Unlocked · Changes allowed` when a browser session is authorized), and the **Theme mode switcher** (`Light`, `Dark`, or `System`).
- Unlocking changes: Read-only browsing is available immediately, while configuration changes, device pairing, and system actions require unlocking the browser with your **Setup Code** (or signing in with an Enterprise account when the Enterprise module is enabled). Once unlocked, the header displays `Unlocked · Changes allowed` and a confirmation banner (`Unlocked. Changes are allowed in this browser.`).
- Left-hand navigation: Organized into two main groups:
  - **Everyday** (`01`–`07`): *Overview*, *Printers*, *Spools*, *Analytics*, *Recently added*, *Devices*, and *Slicer presets*.
  - **System** (`08`–`13`): *Features*, *Settings*, *Flash a device*, *Updates*, *Logs*, and *Enterprise* (when enabled).

---

For step-by-step stock planning, reporting, alert delivery and recovery workflows, see the [workshop operations guide](workshop-operations.md).

## Table of Contents

- [Part I — Everyday Operations](#part-i--everyday-operations)
  - [1. Overview](#1-overview)
  - [2. Printers](#2-printers)
  - [3. Spools](#3-spools)
  - [4. Analytics](#4-analytics)
  - [5. Recently Added](#5-recently-added)
  - [6. Devices](#6-devices)
  - [7. Slicer Presets](#7-slicer-presets)
- [Part II — System & Administration](#part-ii--system--administration)
  - [8. Features](#8-features)
  - [9. Settings](#9-settings)
  - [10. Flash a Device](#10-flash-a-device)
  - [11. Updates](#11-updates)
  - [12. Logs](#12-logs)
  - [13. Enterprise](#13-enterprise)
- [Related Documentation](#related-documentation)

---

## Part I — Everyday Operations

### 1. Overview

![Spoolwarden Hub — Overview](images/hub/01-overview.png)

The **Overview** page displays Hub health, setup tasks, low-filament warnings, devices and system checks.

- Header summary: Shows the active Spoolwarden version, current Setup mode (for example, `Setup: Custom`), and how recently the Hub checked its subsystems (`Checked 0 s ago`).
- Getting started checklist: Tracks initial setup progress (`Getting started: 2 of 11 done`) with a **Show** toggle to expand or collapse the full checklist.
- Still to do: Lists pending configuration tasks, such as setting an Anthropic API key for Cloud Label Reader or configuring a Web passphrase—each with an **Open settings** shortcut button.
- Running low: Lists spools whose remaining filament has fallen below your configured alert threshold, showing the spool number, material, remaining weight (e.g., `Spool 5 · 35 g left · Rack 1`), and whether backup stock is available (`1 more in stock` or `▲ Last one`).
- Summary cards:
  - **Printers**: Count of currently connected printers (`2 connected`).
  - **Recently added**: Most recently added spool and timestamp (`Spool 1 · 3 s ago`).
  - **Devices**: Paired devices, Tag Readers, and firmware update status (`2 paired · 2 Tag Readers · ▲ 2 out of date`).
  - **Label Reader**: Daily Cloud Label Reader quota usage (`0 of 60 Cloud reads used today`).
- **Checks**: Displays automated health checks with **Show history** and **Show 30 days** toggles, a summary count (e.g., `▲ 4 need a look · 5 OK`), and a table of `STATUS`, `CHECK`, `FIX`, and `LAST 7 DAYS` history.

---

### 2. Printers

![Spoolwarden Hub — Printers](images/hub/02-printers.png)

The **Printers** page manages both **Bambu Lab** (MQTT over TLS, FTPS, and camera feed) and **Klipper** (Moonraker API) printers.

- Toolbar actions:
  - **Find Klipper printers**: Scrolls to or opens the subnet scanner.
  - **+ Add a printer**: Opens the manual printer setup form (name, printer type, IP/hostname, serial/access code for Bambu Lab, or Moonraker port/API key for Klipper).
- Printer table: Lists each printer with expandable rows (`>`), `Printer`, `Address`, `State` (`Connected`), `SLOTS`, and `CONNECTION` details:
  - Live slot swatches: Displays colored squares for each AMS/MMU/extruder slot (for example, `3 of 4 loaded` on a Bambu Lab X1C or `1 of 1 loaded` on a Klipper Voron) to identify loaded filament and empty slots.
  - Connection status: Notes missing credentials or security items (e.g., `Moonraker API key · Not set` or `Certificate not pinned yet`).
  - **Test connection** and **`...` menu**: Verifies live communication with the printer, pins TLS certificates, or opens slot-mapping controls to bind physical printer bays to Spoolwarden spools.
- **Find Klipper printers**: Bambu Lab printers announce themselves on the LAN, while Klipper printers are discovered by scanning. Enter an optional CIDR in **Subnet (optional)** (up to a `/24`, or leave blank to scan the Hub's own subnet) and click **Scan**.
- **Klipper add-on**: Click **Show the commands** to copy the setup commands that install Spoolwarden's spool macros and Moonraker settings onto a Klipper host.

---

### 3. Spools

![Spoolwarden Hub — Spools](images/hub/03-spools.png)

The **Spools** page provides a searchable, filterable view of your entire spool inventory without leaving the Hub console.

- **Find a spool**: Instant search box matching brand, filament name, material, storage place, spool number, or NFC/RFID tag ID.
- **Filters**: One-click filters for `Sealed`, `Opened`, `In a printer`, `Checked out (0)`, `Running low`, and `Reorder`.
- Spool table:
  - Columns: selection checkbox, expand toggle (`>`), color swatch, `Number` (`#1`, `#2`, ...), `Spool`, `Material`, `Left` (remaining grams), `Where` (storage location), and `State` (`Opened`, `Running low`, and tag status such as `No tag`).
  - Expanding a row reveals full spool metadata, tag association, weight history, and quick actions.

---

### 4. Analytics

![Spoolwarden Hub — Analytics](images/hub/04-analytics.png)

The **Analytics** page tracks filament consumption, print costs, waste, and historical purchases.

- **Filament used per month**: Displays a monthly chart of filament consumed across all connected printers once prints have been logged.
- **Cost and waste**: Summarizes material cost and purge/waste metrics for spools that have a purchase price recorded.
- **Order history**: Allows importing past filament orders as CSV data. Select the **Format** (`Detect automatically` or a specific vendor format) and paste or upload CSV rows matching `date,seller,material,weight_g,price,currency,qty` to record spool prices and purchase history.

---

### 5. Recently Added

![Spoolwarden Hub — Recently added](images/hub/05-recent.png)

The **Recently added** page lists recent spool additions, including manual entries and Label Reader results.

- Retention & status bar: Shows how many recent additions keep their label photos (`The newest 20 additions are kept with their photos`), a **Change** link to adjust retention, and whether **Label Reader** is `On`.
- Filter tabs: Switch between `All` and `To check` (entries flagged for low confidence or manual verification).
- Additions table: Columns for `PHOTO` thumbnail, `Filament` (brand/line and source such as `From a phone photo`), `Added` timestamp, `STATE` (e.g., `As detected`), `SPOOL` link (`Spool 1`), and `CONFIDENCE` (`Not read` or recognition confidence).
- **Row expansion (`>`)**: Inspect the extracted label specifications, verify or correct the matched filament/spool, or undo an incorrect entry.

---

### 6. Devices

![Spoolwarden Hub — Devices](images/hub/06-devices.png)

The **Devices** page manages phones, tablets, PC Sync clients, Weigh Stations, and ESP32 Tag Readers connected to your Hub.

- Summary line: Displays counts of paired mobile/client devices, Tag Readers, and trusted computers (`2 paired · 2 Tag Readers · 0 trusted computers`).
- Paired devices table: Lists each device with `DEVICE`, `PAIRED` timestamp, `LAST SEEN` timestamp, and actions:
  - **Phones & tablets**: Include **Open** (device details) and **Unpair** buttons.
  - **Tag Readers**: Show firmware version (`Tag Reader · Version ...`) and an alert when firmware is behind the Hub's bundled build (`▲ Out of date. Hold the knob for 4 seconds to update.`). Clicking **Open** lets you view or update per-reader settings, issue/rotate device tokens, trigger OTA updates, or reboot the reader.
- **Weigh Stations asking to pair**: Displays pending pairing requests from remote Weigh Station hosts so an administrator can approve or deny them.
- **The web app on a phone**: Provides the Hub's home address with a **Copy** button, **Open** link, and a **QR code** you can scan with a phone camera to launch the Spoolwarden web app.
- **Trusted Devices & PC Sync**: Administrators can review trusted browser/computer sessions and pair **PC Sync** for automated slicer preset synchronization.

---

### 7. Slicer Presets

![Spoolwarden Hub — Slicer presets](images/hub/07-presets.png)

The **Slicer presets** page builds filament preset bundles for **Bambu Studio** and **OrcaSlicer** from your Spoolwarden catalog and inventory.

- Build card: Shows the latest build ID, preset count, and any build warnings or errors (for example, `Slicer Sync is not set up. Link it in Devices.` or missing parent-profile mappings). Includes a **Bring back deleted presets** option to restore previously removed presets.
- Updates card: Shows pending catalog preset updates; Spoolwarden never overwrites presets already installed in your slicers without your approval.
- Product lines: Searchable table (`Brand, colour, material`) listing each filament product line, `Material`, generated `Presets` count, and `BAMBU STUDIO PARENT` profile. Click **Set parent** to map a product line to an appropriate base profile (such as `Generic PLA (material)`) and rebuild the presets for Slicer Sync.

---

## Part II — System & Administration

### 8. Features

![Spoolwarden Hub — Features](images/hub/08-features.png)

The **Features** page controls the Hub's operating mode and enables or disables optional Spoolwarden modules.

- Setup modes: Choose a setup:
  - **Hub**: Runs the built-in inventory, printers, Slicer presets, and the Hub console.
  - **Hub with Weigh Station**: Runs the Hub plus a directly attached USB scale and PN532 tag reader.
  - **Weigh Station only**: Runs only the scale and tag reader, connecting to a Hub on another machine (configured via `sudo spoolwarden features setup weigh-station --hub <address>`).
  - **Custom**: Enables individual features one by one.
- Features table: Filter by `On`, `Off`, or `All` to inspect each module's `STATE`, `WHAT IT DOES`, and `NEEDS` dependencies, and toggle modules such as:
  - **Hub service** (always on while this page is open)
  - **Label Reader: Cloud (Claude)** and local Label Reader engines
  - **Printers**, **Slicer presets**, **Filament Catalog**, **Web Access**, **Remote Access**, **Automatic Updates**, and **Enterprise**.
- After toggling features, apply the pending configuration changes (**Apply**) so the Hub starts or stops the corresponding services.

---

### 9. Settings

![Spoolwarden Hub — Settings](images/hub/09-settings.png)

The **Settings** page organizes Hub configuration into **11 groups** listed in the left sub-navigation. Most groups save together via a single **Save** button per group, while **Appearance** and **Weigh Station voice** apply immediately as you choose.

1. **Appearance**:
   - **Light, dark or system**: Switch between `Light`, `Dark`, and `System` (follows your device OS).
   - **Theme**: Choose from four visual themes—**Console** (*Dense and technical*), **Workbench** (*Calm cards*), **Palette** (*Colourful and roomy*), or **Panes** (*Simple lists*).
   - **Language**: `Automatic` (uses the browser's language when supported, otherwise the Hub's language) or an explicit language selection.
   - **Theme for new devices**: Sets the default theme applied to newly connected browsers and phones.
2. **General**: Sets the Hub's display name (shown in the top bar, e.g., `Workshop hub`).
3. **Storage locations**: Defines your workshop storage zones—such as **Bulk**, **Containers**, **Sealed stock**, and **Overflow**—used when checking spools in and out.
4. **Inventory**: Says which store holds your spools (`Native SQLite`, or `Spoolman or another provider`) and has the inventory screens: import, report, old data, Klipper, fields, currency, vendors and API clients.
5. **Alerts**: Configures low-spool weight thresholds and **Web Push** notification preferences.
6. **Label Reader**: Controls **Cloud vs. Local** recognition priority, your **Anthropic API key** (`sk-ant-...`), spool **tare hints**, and optional sharing of label corrections. Review queued corrections and photos before sending.
7. **Backups and restore**: Configures the nightly backup schedule and lets you download or upload backup archives (encrypted when configured or required by Enterprise).
8. **Network and addresses**: Sets the Hub listening port (443 by default when available), your **public HTTPS URL** and the **Weigh Station** address, and shows the state of Remote Access.
9. **Security**: Turns **Trusted computers** on or off, and sets the **home network ranges** that may open the Hub page and web app, the other **names for this page**, and the **Web passphrase** (used by web clients and connectors). It also shows backup encryption and automatic updates. With Enterprise sign-in on, Trusted computers is set by Enterprise policy. [Security settings](security-settings.md) lists everything else on this page, such as the setup code, private addresses only and push.
10. **Filament Catalog**: Manages GitHub catalog updates, catalog rollback to an earlier snapshot, and custom filament catalog entries.
11. **Weigh Station voice**: Selects the text-to-speech engine (**Piper** neural voice vs. **espeak-ng**) for spoken Weigh Station feedback.

---

### 10. Flash a Device

![Spoolwarden Hub — Flash a device](images/hub/10-flash.png)

The **Flash a device** page provisions ESP32 hardware directly from the Hub using bundled firmware—nothing is downloaded from the internet during flashing.

1. **Device**: Select the target hardware and bundled firmware image:
   - **Tag Reader** (ESP32 Printer Station Tag Reader, using Web Serial `esptool` in supported browsers)
   - **Weigh Station display**
2. **Plugged into**: Choose whether the ESP32 is connected via a USB data cable to **This computer** (flashed through your browser via Web Serial) or **The Hub** (flashed directly by the server).
3. **Settings**:
   - **Wi-Fi name** and **Wi-Fi password (optional)** (2.4 GHz networks only, with confirmation field and **Show** toggle).
   - **Buzzer**: Select **Bare buzzer** or **Buzzer with driver board** to match your hardware build.
   - **Printer & Hub URL binding**: Bind the Tag Reader to a specific printer and Hub address and issue its authentication token automatically during provisioning.

---

### 11. Updates

![Spoolwarden Hub — Updates](images/hub/11-updates.png)

The **Updates** page manages signed Spoolwarden server releases.

- Version card: Displays the currently **Installed** version (`0.7.2`), the **Latest release** status, and the **Checking** schedule (`Checked by itself daily (Automatic updates)`). When an update is available, you can review the release notes and install the signed release directly from this card.
- Roll back card: Keeps the previous release on disk after an upgrade so you can revert if needed (displays `No earlier version is kept, so there is nothing to roll back to.` on a fresh install).
- Uninstall command: Provides the copyable Hub CLI command (`sudo spoolwarden uninstall`) to remove Spoolwarden from the host.

---

### 12. Logs

![Spoolwarden Hub — Logs](images/hub/12-logs.png)

The **Logs** page provides both workshop activity and Hub service diagnostics.

- Activity tab:
  - Filters by **Who** (`Anyone`, specific paired devices, or `The Hub itself`) and **What kind** (`Everything` or specific event categories).
  - Displays a chronological table with `WHEN`, `WHO`, `WHAT`, and `WHERE` columns (for example, `Loaded into A1.`, `AMS_Bracket_v4.3mf: 42.5 g from spool 2.`, `Spool 3 was added.`, or `Saved spoolwarden-2026-12-02.tar.zst.`).
- Service logs tab: Switches to Hub service log output for troubleshooting daemon, printer, or network errors. The background jobs (backup, update and others) are in the same list, for the people who may start that job.
- What is taken out of a log when it is shown (the log files themselves are not changed):

  | Where | Secrets | Addresses, host names, serial numbers, e-mail addresses | Names of printers, devices and locations |
  | --- | --- | --- | --- |
  | Service logs, and `sudo spoolwarden logs` | Removed | Shown | Shown |
  | Service logs of a background job | Removed | Removed | Shown |
  | The log of a running or finished job, page locked | Removed | Removed | Shown |
  | The whole log of a job, with the setup code | Removed | Shown | Shown |
  | Hub report | Removed | Removed | Replaced (`printer-1`, `device-2`) |

  - **Secrets** are passwords, passphrases, tokens, API keys, setup, pairing and access codes, sign-in headers, cookies, private keys, and the user and password inside an address. `<hidden>` stands in their place. They are recognized by the name before them (`password=`, `"token": "..."`, `DB_PASSWORD=`, `--api-key ...`) or by their own form. In an address without an `@`, such as one that was cut (`http://hub:pass...`), what stands in the place of a password goes too, unless it is a port.
  - A secret that stands in a sentence without such a name and sign (`the password is ...`), or under a name of its own, is **not** recognized, nor is the second line of a password without quotes. A file name or a job name is not changed either. Read a log before you give it to somebody else.
  - More than the secret can go. After a name such as `password:`, the rest of the line and the lines below it that are indented more are hidden, because a password can have several words and lines. Of those lines only a whole line of the Hub's own advice, word for word as the Hub prints it (`Fix: sudo spoolwarden catalog update`), stays, so the rest of a long error message can be missing. In a terminal at the Hub, `journalctl` shows it.
  - Alerts, notifications, the activity list and its export lose their secrets in the same way. The Enterprise audit export and the events sent to a SIEM do not: they hold each event exactly as it was stored, because the hash chain is checked against it. Give them only to people who may read the audit trail.
  - In a terminal at the Hub, `journalctl` shows the log as it was written, with nothing taken out.
- **Collect a Hub report**: Click **Collect a Hub report** to generate a redacted diagnostic file containing versions, system checks, settings, and recent logs (with addresses, serial numbers, and names stripped) and download it via **Download the latest report**.

---

### 13. Enterprise

The **Enterprise** page appears in the System navigation when the Enterprise module is enabled. Use it to configure users, external identity providers, TLS certificates, and PostgreSQL-backed audit logging.

If Enterprise reports that its database is unavailable, expand **Details** to inspect the connection error. Check the Hub's status with `sudo spoolwarden status`, restore the Enterprise database connection using the [Enterprise guide](enterprise.md), then select **Try again**.

The Enterprise console is organized into five sub-tabs:

- **Overview & Toggles**: Shows Enterprise service status, PostgreSQL health, outbound firewall state, and feature toggles.
- **Users & Roles**: Manage local user accounts, passwords, **WebAuthn Passkeys**, **TOTP MFA** with recovery codes, and custom **RBAC** roles and permission grants.
- **SSO**: Configure external identity providers—**LDAP / LDAPS**, **SAML 2.0**, and **OIDC**—plus **SCIM 2.0** provisioning and group-to-role mapping rules.
- **Certificates**: Manage Hub TLS certificates via **ACME** or a **custom CA**, as well as optional mutual TLS (mTLS) client certificate settings.
- **User Activity**: Browse the PostgreSQL-backed, hash-chained audit trail and configure **SIEM** log forwarding targets.

Before using **Renew Now**, [set up HTTP-01 forwarding](enterprise.md#http-01-forwarding-for-hub-certificates)
for each domain. Forward public HTTP requests on port 80 for `/.well-known/acme-challenge/` to the Hub's
configured HTTPS port, preserving the full token path. Saving ACME settings does not check reachability.
Enterprise renews the Hub certificate only. Manage any certificate presented by a proxy separately.

For PostgreSQL cluster administration, break-glass recovery procedures, and security hardening details, see the [Enterprise Guide](enterprise.md).

---

## Related Documentation

- [User Guide](user-guide.md) — Complete feature reference, CLI commands, and everyday workflows.
- [Server Installation](install-server.md) — Step-by-step Hub and Weigh Station installation instructions.
- [Enterprise Guide](enterprise.md) — PostgreSQL architecture, RBAC, SSO, ACME/mTLS, and break-glass recovery.
- [Architecture Diagrams](diagrams/index.html) — Interactive system and data-flow diagrams.
