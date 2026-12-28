# Spoolwarden user guide

Reference for installation modes, CLI commands, inventory, printers, slot mapping, slicer presets, Weigh Station operation, web access, the Claude connector and order history. See the [Hub manual](hub-manual.md) for browser-based operation and administration.

For a new installation, start with:
[Install the Hub](install-server.md), [Install the app](install-android-app.md) and
[Use the web app on an iPhone](install-iphone-web-app.md). The README has the Feature list and where your data
lives.

## What you need

- A computer running **Ubuntu 24.04 or newer**, on your home network, that stays on.
- Optional: an **Anthropic API key** (starts with `sk-ant-`), only for the Label Reader's Cloud engine. Manual entry and local recognition do not require a cloud API key. To enable the cloud reader later, set the key with `sudo spoolwarden config`, then run
  `sudo spoolwarden features on label-reader`.
- Optional: an Android phone (Android 10 or newer) for the app, or a browser for the web app.
- Optional: a Windows or Linux PC running a supported slicer, for Slicer presets.
- Optional: a **Weigh Station**: a DYMO M10 USB scale and a PN532 tag reader on the same computer or on a second
  one (see [Weigh Station](#intake-station)).

<a id="install-the-server"></a>
## Install the Hub

See [Install the Hub](install-server.md) for installation requirements and options. On the Ubuntu computer, run:

```
curl -fsSLO https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh
```

Options go after `get.sh` (or after `./install.sh` from an unpacked release): `--mode hub|weigh-station|hub-with-weigh-station`,
`--hub <address>` for a Weigh Station, `--modules a,b` with `--set key=value` for the settings a Feature needs
(for example `--modules server,web --set web.public_url=https://filament.example.com/filament`), and
`--version 0.8.0` to install a specific release. Without a terminal it asks nothing and installs the Hub Setup unless told otherwise.

A first install at a Terminal asks first whether to finish setting up in your browser (**Guided Setup**): yes installs the Hub
with the usual choices and asks nothing more, and the install ends with the Hub's address and the setup code. A new Hub
takes port 443, so its addresses have no port (`https://<computer name>.local/setup`); if 443 is in use the installer
asks for another port (8710 is offered). A Hub that was installed earlier keeps its port, and this guide shows `:8710` after
the name for it. Both are in [Install the Hub](install-server.md#the-questions).

You can run the installer again; it never deletes your spools or settings.
Running it again for an ordinary update keeps the Setup and Hub port. If the Hub still uses Spoolman, follow the [dedicated migration procedure](update-from-spoolman.md) instead.

<a id="install-modes"></a>
## Setups

Spoolwarden is made of parts called **Features** (the Hub service with its built-in inventory, the Label Reader, printers, Slicer presets, the Filament
Catalog, the nightly backup and the Weigh Station). A **Setup** is a ready-made set of them. The installer asks
for the Setup on the first install (it calls the question "Install mode"):

| Setup | What it installs | Use it when |
|---|---|---|
| **Hub** (1, the default) | The Hub service with its built-in inventory, printers, Slicer presets, backup (the Label Reader and the Filament Catalog are switched on when you want them) | One computer runs Spoolwarden. |
| **Weigh Station only** (2) | Only the Weigh Station (USB scale and tag reader) | The Weigh Station is a second computer and the Hub runs on another one. It asks for the **Hub's address**. |
| **Hub with Weigh Station** (3) | Everything, Weigh Station included | The scale and reader are plugged into the Hub computer. |
| **custom** (4) | One checklist of Features: type a number to switch one, and what it needs goes on too (what depends on it is listed when you switch it off). The same checklist is in `sudo spoolwarden features menu` | You know which parts you want. |

The Label Reader's Cloud engine (the `ai_intake` Feature) is in no Setup: the installer asks about it on the first install, and
`sudo spoolwarden features on label-reader` turns it on later. Without it, spools are added by hand in the
app and the web app, unless you use the [Label Reader on this Hub](#local-label-reading) instead. A Weigh Station only computer needs no API key or certificate, and no inventory.

You can also give the Setup on the command line, so the installer asks no Setup question. `--mode` takes
`hub`, `weigh-station` or `hub-with-weigh-station`; for `custom`, answer 4 at the question, give `--modules server,printers` (what they need is added; for web, orders or a Weigh Station add the setting they need with `--set web.public_url=https://...`, `--set orders.file=PATH` or `--set station.allow=ADDRESS`), or switch Features afterwards with
`sudo spoolwarden features on <feature>` and `sudo spoolwarden features off <feature>`:

```
sudo ./install.sh --mode hub
sudo ./install.sh --mode hub-with-weigh-station
sudo ./install.sh --mode weigh-station --hub 192.0.2.10
```

`--hub` is the Hub's name or IP address, for example `kit-server.local` or `192.0.2.10`. Give one
address, not a range. The Weigh Station answers only that address and the Weigh Station computer itself.

Running `sudo ./install.sh` again later (an update) asks no questions and keeps the Setup you have. An install
from before Features existed counts as the Hub Setup and works exactly as before, the Label Reader included.

### The Hub with Weigh Station on one computer

Plug the USB scale and the tag reader into the Ubuntu computer, then:

```
sudo ./install.sh --mode hub-with-weigh-station
```

Answer the label reading, display name, storage and API key questions as in
[Install the Hub](#install-the-server). Besides
the usual Hub, this sets up:

- the Weigh Station service `filament-kit-station`, which reads the scale and the reader and answers over HTTPS on port
  5003, for this computer only (`https://127.0.0.1:5003/state`; see [Is it working?](#is-it-working));
- the Hub's link to it, so `sudo spoolwarden status` shows a line `station answering at
  https://127.0.0.1:5003`, and the app can read the scale and the last tag;
- the computer changes the Weigh Station needs (see [Weigh Station](#intake-station)): brltty removed, ModemManager
  off, sleep and suspend off, audio unmuted, and a rule that lets the Weigh Station read the DYMO scale.

Until a tag has been read and the scale has been switched on, `status` shows `station reader not seen` and
`station scale not seen`. Those lines are information, not failures.

<a id="change-the-mode-later"></a>
### Change the Setup later

Use the feature menu, setup command or individual feature commands. The Hub installs and starts required services and stops unused services:

- `sudo spoolwarden features menu`. Move with Up/Down (or
  `k`/`j`), switch a Feature on or off with Space, press `h`, `w` or `b` for the Hub, Weigh Station only or Hub with Weigh Station Setup,
  `s` to apply (Enter only switches a row), `q` or Esc to cancel. A Feature's needs are switched on with it, and switching one off switches off
  what needs it. Choosing Weigh Station only asks for the Hub's address. Without a usable
  terminal a numbered list runs instead: type numbers and Enter to switch rows, `s` applies, `q` cancels.
- `sudo spoolwarden features setup <setup>`, for example `sudo spoolwarden features setup hub-with-weigh-station`. For the Weigh Station only
  Setup, add the Hub's address: `sudo spoolwarden features setup weigh-station --hub 192.0.2.10`.
  A Setup never turns `web`, `remote` or `orders` on or off: the ones you turned on stay on, unless the new Setup
  lacks a Feature they need (then they go off, and the command says so).
- One Feature at a time: `sudo spoolwarden features on <feature>` or `sudo spoolwarden features off <feature>`,
  for example `sudo spoolwarden features off printers`. `sudo spoolwarden features list` shows the names and
  which are on. At a terminal, turning one off offers to turn off what needs it too, and turning one on offers to turn
  on what it needs and asks for any setting those need; it says what else changed. A script gets a refusal that names them.

Turning a Feature off **never deletes its data**. The inventory's spools, settings and paired phones stay where they
are and come back when you turn the Feature on again. Only `sudo spoolwarden uninstall --purge` deletes data. While a
Feature is off, the app gets the message that it is turned off for anything that needs it.

The older names still work wherever a Setup name is asked for: `server` for `hub`, `station` for `weigh-station` and `all-in-one` for `hub-with-weigh-station` (`install.sh --mode`, `sudo spoolwarden features`). `sudo spoolwarden features setup` and `features on` take `--hub` beside `--server`. Nothing stored changes.

## Install the app and pair your phone

See [Install the app](install-android-app.md). To pair a phone, install `spoolwarden.apk` from the
Releases page (or from your Hub at `https://<computer name>.local/app.apk`; `:8710` after the name on a Hub that kept that port), run `sudo spoolwarden pair`
on the Hub, and scan the QR code it prints, or pick the Hub in the app, compare the fingerprint, tap
**It matches** and type the 6-digit code. (If you type the address, leave **Port** empty: the app tries 443 and then 8710.) The code expires after about 10 minutes and works once;
`sudo spoolwarden pair` makes a new one. The switch **Check the fingerprint when pairing by address** in the app's **Settings**, **Security**, is on by default. On Android 17 and newer the app needs **Local network** access.

The app updates itself: after `sudo spoolwarden update` to a release with a newer app, the home screen offers
it. `sudo spoolwarden devices` lists the paired phones; `sudo spoolwarden devices forget <device>` removes one. Using the app (printers, adding spools by hand or from label photos): [Using the app](android-app.md).

The web app ([Use the web app on an iPhone](install-iphone-web-app.md)) does the same
tasks in any phone browser.

## Pair your PC

Do this once, on the PC where you use Bambu Studio (Windows below; Linux in [Slicer Sync on Linux](#pc-sync-on-linux)). Slicer Sync sends your Bambu Studio filament
list to the Hub and installs the Slicer presets the Hub builds. One Hub works with **one** Slicer Sync PC: the
first PC that syncs is the one. To move to another PC, remove the first one with `sudo spoolwarden devices forget <device>`
(see [Everyday commands](#everyday-commands)); the next PC that syncs then starts fresh, like a first install.

1. On the PC, download `spoolwarden-sync-setup-<version>.exe` from the same GitHub Releases page and run it.
   It does not need administrator rights. Windows may first show **Windows protected your PC** and say it
   prevented an unrecognized app from starting. That is because the program is not code-signed. If you downloaded
   it from the project's Releases page, click **More info**, then **Run anyway**. To check that the download is
   intact, run this in PowerShell in the folder where you saved it, and compare the result with the line for this
   file in the release's `SHA256SUMS`:

   ```
   Get-FileHash .\spoolwarden-sync-setup-<version>.exe -Algorithm SHA256
   ```

   That check only shows the file arrived whole; it does not show who made it.
2. On the Ubuntu computer, run:

   ```
      sudo spoolwarden pair --slicer-sync
   ```

   It prints a long link that starts with `fkit://pair?`, the certificate fingerprint and a 6-digit code.
3. Click **Finish** in the setup with **Pair this PC with the Hub now** ticked. A console window
   opens. (Missed it? Start menu, **Pair Slicer Sync**.)
4. In that console, paste the link and press Enter. (No link? Type the Hub's name or address instead; with no port,
   Slicer Sync tries 443 and then 8710 and uses the one where the Hub answers. The
   window shows the Hub's certificate fingerprint. Check that it matches the one on the Ubuntu computer and
   type `y` to confirm it. Then it asks for the 6-digit code.) From then on the PC syncs every 10 minutes. While
   Bambu Studio is open it waits and tries again later (see [While Bambu Studio is open](#while-bambu-studio-is-open-v040)).

The link and the code expire after about 10 minutes. If they do, run `sudo spoolwarden pair --slicer-sync` again. Pairing again
keeps the pairing that works until the new one is proven: a refused link changes nothing.

### Stable and Beta Bambu Studio (v0.4.0)

From v0.4.0 Slicer Sync keeps **every** Bambu Studio folder on the PC current: on Windows both
`%APPDATA%\BambuStudio` (stable) and `%APPDATA%\BambuStudioBeta`; on Linux the native, Beta and both Flatpak
folders.

**Primary and other folders.** One folder is the **primary**: its Slicer presets are sent to the Hub, and the Hub's
builds are made from them. The other folders receive every build too.

- **The primary is sticky.** The first sync picks it: the folder you pinned in the sync's `config.json`, otherwise
  the one whose `BambuStudio.conf` is newest. After that it stays that folder, whichever Bambu Studio you open
  last. `spoolwarden-sync status` shows the `Primary:` line.
- **Changing the primary.** Set `"variant"` (and `"user_id"`) in the sync's `config.json` to the other folder, or
  remove the primary's folder. The change is logged, and the new primary starts like a first sync: its Slicer presets are
  uploaded as they are, the Hub lists the ones that differ as updates, and nothing in it is replaced. The Hub
  must be on v0.4.0 too.
- **Install only into the primary** (the old behaviour): set `"secondaries": false` in `config.json`. The default is
  on, and the setting survives pairing again.

**Slicer presets are never replaced unless you accept an update.** In every folder only **new** Slicer presets are added.

- In the **primary**, the updates you accept with `sudo spoolwarden presets accept-updates` are written.
- In the **other folders**, an accepted update is written only over a preset Spoolwarden itself put there and that you have
  not changed. Your own Slicer presets there are never replaced. Same-name Slicer presets that differ from the build are kept and
  listed: one line per folder in the log, and `Kept, differ:` lines in `spoolwarden-sync status`.
- To take the build's copy in one of the other folders yourself, on the PC, with Bambu Studio closed:

  ```
  spoolwarden-sync apply-updates --folder BambuStudioBeta-1234567890 --all
  ```

  Use `--name "<preset>"` (repeat it for more Slicer presets) instead of `--all` to pick Slicer presets, and `--dry-run` first to
  see what would be written. The folder is **named** `<variant>-<user id>`, as `status` shows it. The folder is backed up
  first, and only the listed Slicer presets are written.

**Backups.** Each folder has its own backups (the 5 newest are kept). The other folders' backups are in
`%LOCALAPPDATA%\filament-kit-sync\folders\<variant>-<user id>\backups`.

**A folder that fails.** If installing into one folder fails, Slicer Sync tries that folder again after 6 hours, or at
once when a new build arrives. `status` shows the error. The other folders are not held up.

`spoolwarden-sync status` also shows, for each other folder, `Also installs: <folder>, user <id>: build <stamp>` (or
"nothing installed yet", or "last try failed: ...").

**Caution: two cloud copies.** The Slicer presets that Slicer Sync writes into the second Bambu Studio are **local** Slicer presets of that app
(its own user id, no cloud id). The first time that Bambu Studio syncs with its account, it may create a second cloud
copy of a preset that has the same name, as it does for any preset you save by hand there.

### While Bambu Studio is open (v0.4.0)

Slicer Sync never changes Slicer presets while Bambu Studio is open. It waits and tries again at the next run. It also
waits while Orca Slicer is open, but only while the Hub makes Orca Slicer presets; when it makes none, Slicer Sync leaves
Orca Slicer alone and goes on with Bambu Studio while Orca Slicer runs.
Any running `bambu-studio.exe` blocks **all** folders, because the program's path does not say whether it is stable or
Beta. Close Bambu Studio to let new Slicer presets in.

You can see the wait: `spoolwarden-sync status` shows `Waiting: for Bambu Studio to close since <date> (<n> runs
skipped)`. After 24 hours the log line becomes a warning saying how long it has waited. The Hub is told too (at
most once an hour): `sudo spoolwarden status` and `sudo spoolwarden presets status` show "Slicer Sync waiting for
Bambu Studio to close since <date>", and so does the preset status in the app and Claude's connector. It is
shown only for the PC that is paired as the Slicer Sync PC, and clears at the first sync after Studio closes.

### When uploads are paused

After an install, Slicer Sync tells the Hub which build is now in your Slicer. If the Hub refuses that report for good,
Slicer Sync **pauses the uploads of that Slicer** (Bambu Studio or Orca Slicer), because the Hub does not know what your
Slicer presets were made from. They stay installed, newer builds still arrive, and the other Slicer goes on as before.
A Hub that is away, busy or answering with a server error pauses nothing: the report is sent again later.

`spoolwarden-sync status` shows `Uploads paused:` with the Slicer, the build and the Hub's answer, and so does the
Slicer Sync settings window. The report is kept until you choose:

* **Send it again:** `spoolwarden-sync retry-report`, or **Send Report Again** in the settings window. Do this after the
  cause is gone, for example after you updated the Hub. Slicer Sync also tries by itself, with a longer wait each time, up to a day.
* **Give it up:** `spoolwarden-sync dismiss-report`, or **Dismiss Report**. The Slicer presets stay installed, the Hub keeps no
  record of that install, and uploads go on with the next run. Add `-y` to skip the question.

A report of a newer install that the Hub accepts ends the pause too.

A Hub older than Slicer Sync may only take the report after its update. That pauses nothing: `status` says so under
`Install report:`, and the report is sent again by itself after you updated the Hub.

### Undo an update, unpair, or remove Slicer Sync

**Undo an installed update.** Before Slicer Sync writes Slicer presets, it copies your Bambu Studio filament folder to
`%LOCALAPPDATA%\filament-kit-sync\backups\<date and time>` (Orca Slicer's copy is in `backups-orca` under the same
name; the 5 newest of each are kept; a second Bambu Studio folder has its own under `folders\<name>\backups`). On
Linux they are under `~/.local/share/filament-kit-sync`. To go back, close Bambu Studio, copy the Slicer presets from the
backup folder over the ones in the slicer's filament folder, and start Bambu Studio again.

**Warning.** Slicer Sync runs exactly when Bambu Studio is closed, so it can run again between your closing Studio and
your copy. Copy the files back quickly, or stop the sync first (Task Scheduler on Windows, `systemctl --user stop spoolwarden-sync.timer` on Linux). The Hub still holds the newer build, so the restored Slicer presets show as
"differing" there; they are not reverted on the Hub.

**Unpair this PC.** `spoolwarden-sync unpair` deletes the PC's token and settings and prints the PC's id. It does not
turn off the scheduled sync, which keeps running every 10 minutes and logging that the PC is not paired. The Hub still
counts this PC as the Slicer Sync PC, so also run `sudo spoolwarden devices forget <device>` on the Ubuntu computer. Until you do, another
PC's sync is refused with "Other PC".

**Remove the program on Windows.** **Uninstall Spoolwarden Slicer Sync** (Start menu, or Windows Settings, Apps) removes the
scheduled sync and the program's entry on your PATH. It then asks whether to delete the sync's data (pairing token,
settings, backups, log) and lists the folders a Yes deletes: `%LOCALAPPDATA%\filament-kit-sync` and its copy
`%LOCALAPPDATA%\spoolwarden-sync`. No is the default and keeps both, so a later install is still paired; a silent
uninstall also keeps them. Slicer presets already in the slicers stay. To
leave the Hub for good, run `spoolwarden-sync unpair` first and then `sudo spoolwarden devices forget <device>`, as above.

<a id="pc-sync-on-linux"></a>
### Slicer Sync on Linux

Slicer Sync also runs on Linux (x86_64) with Bambu Studio and Orca Slicer, whether they are installed natively, as an
AppImage or from Flathub. It installs for your user only, without root. The Hub side is the same as above: one
Hub works with one Slicer Sync PC.

**Install.** Download `spoolwarden-sync-linux-x86_64-<version>.tar.gz` from the release (check it against the
release's `SHA256SUMS`), then:

```
tar -xzf spoolwarden-sync-linux-x86_64-<version>.tar.gz
bash spoolwarden-sync-linux-x86_64-<version>/install.sh
```

This puts the program in `~/.local/opt/spoolwarden-sync`, links `~/.local/bin/spoolwarden-sync`, and turns on a
systemd user timer (`spoolwarden-sync.timer`) that runs Slicer Sync a couple of minutes after you log in and every 10
minutes after that. If `~/.local/bin` is not on your PATH yet, log out and in again. Run the same `install.sh` again
to update. Installing over a release from before the rename removes the old program and its timer; the data folder
keeps its earlier name, with a copy beside it under the new one.

**Pair.** On the Hub run `sudo spoolwarden pair --slicer-sync`. On the PC run `spoolwarden-sync pair` and paste the link
(or type the Hub address and the 6-digit code), as on Windows.

**Status.** `spoolwarden-sync status` shows the Hub, the Bambu Studio and Orca Slicer folders it found, the last run
(what stopped it, if it failed) and the installed build. `systemctl --user list-timers spoolwarden-sync.timer` shows the next run. The log is
`~/.local/share/filament-kit-sync/sync.log`. `spoolwarden-sync run` runs one sync now.

**While logged out.** The timer runs only while you are logged in. To run it while you are logged out too, run
`loginctl enable-linger` once (the install does not do this).

**Uninstall.** `~/.local/opt/spoolwarden-sync/uninstall.sh` turns the timer off and removes the program. Your pairing
token and settings stay in `~/.local/share/filament-kit-sync`, so a reinstall is still paired. Add `--purge` to delete
them too, then run `sudo spoolwarden devices forget <device>` on the Hub. Slicer presets already installed in the slicers stay.

**Flatpak and AppImage.**

- Flathub Bambu Studio (`com.bambulab.BambuStudio`) keeps its Slicer presets in
  `~/.var/app/com.bambulab.BambuStudio/config/BambuStudio`. Flathub Orca Slicer keeps them in
  `~/.var/app/<id>/config/OrcaSlicer`. The sync finds these by itself.
- Native installs and AppImages use `~/.config/BambuStudio` (or `BambuStudioBeta`) and `~/.config/OrcaSlicer`
  (or `$XDG_CONFIG_HOME` if you set it).
- From v0.4.0 Slicer Sync installs into all of them. One is the primary (see
  [Stable and Beta Bambu Studio](#stable-and-beta-bambu-studio-v040)). To choose it, set `"variant"` in
  `~/.local/share/filament-kit-sync/config.json` to `BambuStudio`, `BambuStudioBeta`, `Flatpak BambuStudio` or
  `Flatpak BambuStudioBeta`.
- Slicer Sync waits while Bambu Studio is open, and while Orca Slicer is open when the Hub makes Orca Slicer presets,
  including the Flatpak and AppImage versions. If it cannot list the running programs (it cannot read `/proc`), it counts a slicer as running and waits. The log then says
  Bambu Studio is open even if it is not, and closing Studio will not help. Check with `ps` that no slicer is running
  and that `/proc` is readable by your user.
- With the Orca AppImage, Orca's own list of filaments is read from its own copy under its data folder, because the
  AppImage's files can only be read while it runs.

Physical Linux testing with the slicers running remains unconfirmed.

<a id="the-setup-page-v040"></a>
## The Hub page (v0.4.0)

The Hub has a web page for setup at `https://<computer name>.local/setup` (`https://<computer name>.local:8710/setup` on a
Hub that kept port 8710), on the home network only.
It does what the Terminal's `config` menu, `pair` and the key commands do: the Anthropic key, printers and their
Access Codes, the web passphrase and Catalog token, pairing a phone, Slicer Sync or a Weigh Station, Tag Reader
tokens, the storage locations, and switching Features on or off. How to find the code, what it asks for, the lock-out after wrong codes
and the full list: [Install the Hub, The Hub page](install-server.md#the-setup-page-v040).

`sudo spoolwarden setup-code` shows the page's address and its 8-digit setup code (at a Terminal);
`sudo spoolwarden setup-code --new` makes a new one. Viewing needs no code; every change does, unless the computer
is trusted: after the code works once, the page offers **Trust this computer** (v0.4.3), and that browser then needs
no code for 90 days after its last use (**Settings > Security** changes the number, 1 to 365) (a question like "Roll back?" is still asked). **Settings > Security** can also turn the code off
for the whole page: [Security settings](security-settings.md#changes-on-the-hub-page). **Devices** lists the trusted
computers, with Rename, Revoke and Revoke all, and a switch that turns the feature off and forgets them all. A new
setup code keeps trusted computers trusted; `sudo spoolwarden setup-code --revoke-trusted` forgets them, alone or
with `--new`.

**Security.** **Settings > Security** holds the Hub's safeguards in one place: trusted computers, the home network
ranges, the names for this page, the web passphrase, and what is always on. What each one does
and what off means: [Security settings](security-settings.md).

**Light, dark or system.** The page header has a switch with three choices: Light, Dark and System (the default, which follows your device). The choice is kept in that browser only.

**Languages.** English (`en`), German (`de`), and Russian (`ru`) ship with the Hub (`de` and `ru` are machine-translated and unreviewed). Set the Hub's default language or install/remove language packs in **Settings > Language** on the Hub page (or per-browser/app in the phone or web app's Settings); language settings are managed in the Hub page and apps rather than the CLI.

**Moving around.** The sections are a list down the side on a wide screen. On a phone the page has a bar at the bottom with Overview, Printers, Recent and Settings, and a **More** button that opens the other sections.

## Everyday commands

Run these in a Terminal on the Ubuntu computer, with `sudo spoolwarden` in front (for example `sudo spoolwarden status`). Without `sudo` nearly every command is refused, and the message shows the line to type.

| Command | What it does | Hub page place |
| --- | --- | --- |
| `status` | Checks everything and prints one row per check | Overview |
| `printer list` | All printers, set up and found | Printers |
| `printer show <printer> [--watch]` | One printer: details and slots; `--watch` shows live state and temperatures | Printers, expanded row |
| `printer test <printer>` | Test connection | Test connection |
| `printer add [--klipper] [options]` | Add a printer; asks for what is missing | Add a printer |
| `printer use <printer>` | Add a Klipper printer that a scan found | Use this printer |
| `printer dismiss <printer>` | Drop a found printer from the list | Dismiss |
| `printer rename <printer> <new name>` | Rename | Rename |
| `printer address <printer> <address>` | Change address | Change address |
| `printer access-code <printer>` | Replace the Access Code (Bambu) | Replace Access Code |
| `printer api-key <printer> [--clear]` | Set, replace or clear the Moonraker API key (Klipper) | Set Moonraker API key / Replace Moonraker API key / Clear Moonraker API key |
| `printer lane-data <printer> auto\|on\|off` | Klipper lane data | Lane data |
| `printer detect <printer>` | Detect model and slots (Klipper) | Detect model and slots |
| `printer scan [--subnet CIDR]` | Find Klipper printers on the network | Find Klipper printers |
| `printer map <printer> [--by-loading]` | Map slots, or map by loading filament | Map slots / Map by loading filament |
| `printer report <printer>` | Collect a report | Collect a report |
| `printer reports <printer>` | List saved reports | Saved reports |
| `printer forget-certificate <printer>` | Forget certificate (Bambu) | Forget certificate |
| `printer forget <printer>` | Forget printer | Forget printer |
| `printer live <printer>` | Prints where the live view is | Open the live printer view |
| `printer load <printer> <slot> <spool> [-y]` | Load a spool into a slot (asks); with the slot `auto`, into whichever slot gets a spool next; `printer load <printer> auto --stop` ends the waiting | Open the live printer view, Load / Load a spool |
| `printer unload <printer> <slot> [-y]` | Unload the spool of a slot (asks) | Open the live printer view, Unload |
| `printer clear <printer> <slot> [-y]` | Clear slot: the Hub forgets the spool recorded there (asks) | Open the live printer view, Clear slot |
| `printer usage <printer> [--days N]` | Filament used by the printer, newest first (default: the last 7 days) | Open the live printer view, Filament used (last 7 days) |
| `printer menu` | The Printers screen | Printers |
| `klipper add-on` | Prints the commands that install the Klipper add-on | Klipper add-on |
| `recent` (same as `recent history`) | Recently added records | Recently added |
| `recent show <record> [--photos]` | One record: fields, confidence, revisions | Record detail |
| `recent revise <record> --note TEXT [--item N]` | Ask the Label Reader to correct it | Ask the Label Reader to correct it |
| `recent edit <record> field=value... [--item N] [--spools 41,42]` | Edit by hand | Edit by hand, Save changes |
| `recent undo <record>` | Undo the newest revision that is not undone | Undo revision N |
| `spool` | Prints where spools are opened, tagged and moved | (none) |
| `spools low` | The opened spools at or under the running-low threshold | Overview, Running low |
| `spools [<words>] [--sealed \| --opened \| --loaded \| --low \| --checked-out]` | The spools, searched by words; `--checked-out` lists the spools taken out of a printer and not yet returned | Spools |
| `spool show <n>` | One spool's facts | Spools |
| `spool weigh <n> <grams> [-y]` | Set a spool's weight from a weighing with the spool on the scale (asks) | Spools |
| `spool move <n> <location\|auto> [-y]` | Put a spool in a place (asks) | Spools |
| `spool empty <n> [-y]` | Mark a spool empty (asks) | Spools |
| `spool return <n>` | Send a checked-out spool back to its home (undoable, so it asks nothing) | Spools |
| `spool home <n> <location> [-y]` | Change the home of a checked-out spool (asks) | Spools |
| `spool label <number>... [--size 62x29\|50x30\|a4-63x34\|a4-70x37\|letter-66x25] --out <file.svg>` | Write the labels of these spools as one SVG file | Spools, Print a label |
| `events [--since ID\|TIME] [--kind PREFIX] [--follow]` | The Hub's events, newest last; `--follow` keeps printing new ones | Settings > Alerts > Recent alerts (alerts only) |
| `devices` (same as `devices list`) | Paired devices | Devices |
| `devices show <device>` | One device's detail; for a Weigh Station its status and settings | Devices, Open |
| `devices set <device> <setting> <value> [-y]` | Change a Weigh Station setting through the Hub (previews, asks) | Devices, Open, Settings |
| `devices forget <device>` | Unpair a device | Unpair |
| `pair [--slicer-sync \| --weigh-station] [--text] [--no-wait]` | Pairing code, QR and fingerprint | Pair a phone / Link Slicer Sync / Link a Weigh Station |
| `weigh-station pair [--local]` | Run on the Weigh Station: pair it with the Hub | Pair the Weigh Station on this Hub |
| `weigh-station flash-display` | Write the Weigh Station display firmware over USB | Flash a device |
| `weigh-station voice-test` | Play the voice test sentence on the Weigh Station | Settings > Weigh Station voice |
| `weigh-station panel-wifi [--off] [--address ADDRESS]` | Set the display panel up to reach the Weigh Station over Wi-Fi, or with `--off` back to the USB cable (root) | (none) |
| `weigh-station pairing-state` | Paired, not paired or not checked yet | (none) |
| `tag-reader list` | Tag Reader tokens | Devices, Tag Readers |
| `tag-reader new-token [--name NAME]` | Make a token | Make a token |
| `tag-reader revoke <reader>` | Revoke a token | Revoke |
| `tag-reader flash [options]` | Write a Tag Reader over the Hub's USB | Flash a device |
| `presets status` | Build, Slicer Sync and update state | Slicer presets |
| `presets build` | Build now | Build now |
| `presets lines` | Filament lines and their parents | Product lines |
| `presets set-parent <line> <parent> [--orca]` | Set the Bambu Studio or Orca Slicer parent | Set parent |
| `presets restore-deleted` | Bring back presets deleted in Bambu Studio | Bring back deleted presets |
| `presets updates [--line ID \| --all]` | Show what would be accepted (changes nothing) | Show what would change |
| `presets accept-updates [--line ID \| --all]` | Accept updates (asks) | Accept these |
| `features` (same as `features list`) | Features, on or off | Features |
| `features menu [--numbered] [--raw]` | The Features checklist | Features |
| `features on <feature> [--hub ADDRESS]` / `features off <feature>` | Switch one feature (`--hub` when switching on the Weigh Station without the Hub service) | Turn on / Turn off |
| `features setup <setup> [--hub ADDRESS]` | Choose the setup | Setup |
| `features apply [--no-pair] [--trail-word CODE]` | Apply the features again | Apply the features again |
| `features units` | The service files the features need, one per line | (none) |
| `config [--numbered]` | The settings menu | Settings |
| `config show` | All settings, in menu order | Settings |
| `config set <key> <value>` (or `<key> --file PATH`) | Change one setting; a list or an object as JSON | Settings, one field |
| `config get <key>` | One setting's value, as `config set` takes it | Settings, one field |
| `config theme [<theme>]` | Show or set the theme for new devices | Settings > Appearance > Theme for new devices |
| `locations` (same as `locations list`) | The storage locations in fill order | Settings > Storage locations |
| `locations add <name> [--type bulk\|containers] [--limit N] [--count N] [--takes any\|none\|MATERIALS] [--overflow]` | Add a location | Add a location |
| `locations edit <name> [--name NEW] [same options as add] [--no-overflow]` | Change a location; a new name also renames it on its spools; `--no-overflow` switches overflow off | Edit |
| `locations move <name> (--first \| --last \| --before <other>)` | Change the fill order | Move up, Move down |
| `locations remove <name>` | Remove a location (asks) | Remove |
| `locations default-overflow <name>` | Make it the default overflow (a Bulk storage location that is not overflow becomes overflow as well) | Make default overflow |
| `locations sealed <name>` | Sealed spools go here | Sealed spools go here |
| `alerts` (same as `alerts list`) | The alert switches and thresholds | Settings > Alerts |
| `alerts set <type> on\|off` | Switch one alert type | The type's switch |
| `alerts set running-low <grams>` | Running low under | Running low under |
| `alerts set storage-warning <percent>` | Storage warning at | Storage warning at |
| `alerts test` | Send a test alert | Send a test alert |
| `alerts rules` | Show queued rule actions (root) | Settings > Alerts > Inspect rule queue |
| `alerts rules discard <event> <rule> [--yes]` | Remove one claimed or denied entry; it is not run again (root; asks) | Discard |
| `label-reader status` | Label Reader engines and their health | Settings > Label Reader |
| `label-reader test <photo>... [--engine cloud\|local]` | Read label photos without adding anything | Test |
| `catalog status` | Filament Catalog version and last check | Settings > Filament Catalog |
| `catalog update [--scheduled]` | Update now | Update now |
| `catalog rollback` | Go back to the version before | Go back to the version before |
| `catalog add <file \| ->` | Add your own entry | Add entry |
| `catalog add --ask` | Add your own entry: asks Brand, Name, Material and the optional values | Add entry |
| `catalog local` | Your own entries | See custom entries |
| `catalog local remove <id>` | Remove one of your own entries (asks) | Remove |
| `catalog adopt <folder>` | Take over a catalog folder from an older install | (none) |
| `catalog token [--remove]` | Set, replace or remove the catalog token | Catalog token (optional) |
| `backup create [--out DIR]` | Back up now | Back up now |
| `backup list` | Backups on this Hub | Backups on the Hub |
| `backup keep <days>` | Keep nightly backups for N days | Keep nightly backups for |
| `backup password [--remove \| --show]` | Set the backup password (typed twice), remove it (asks) or print it; new backups are encrypted while one is set (root) | Set a backup password / Change the backup password / Remove the backup password |
| `restore <zip> \| --uploaded [--password-file FILE] [--with-host-files]` | Restore (asks for the typed word); `--password-file` holds the password of an encrypted backup; `--with-host-files` also brings back this Hub's host-bound files (database settings, TLS and mTLS keys, the setup code, trusted computers, the audit spools; a restore of a Hub on PostgreSQL leaves the database settings as they are), for moving to a new host | Restore |
| `web status` | Access from outside: rows as in `status` | Settings > Network and addresses |
| `web passphrase` | Set or replace the web passphrase | Settings > Security, Web passphrase |
| `remote firewall` | Print the firewall rules (changes nothing) | Show the firewall rules |
| `remote get-certificate` | Get the public certificate now | Get the certificate |
| `setup-code [--new] [--revoke-trusted]` | Hub page address and setup code | Setup code, Trusted computers |
| `port [<number>]` | Show the Hub's port, or move the Hub to another | Settings > Network and addresses, Hub port |
| `certificate` | Make the Hub's certificate if missing; print its fingerprint | (none) |
| `certificate --renew` | Make a new certificate for this Hub: every paired phone, PC and Weigh Station must trust it again or be paired again (root; asks) | (none) |
| `spoolman fields` | Ensure Spoolwarden's extra fields exist in the built-in inventory (legacy command name) | Overview, Make the fields |
| `spoolman address [<url>]` | Say that the inventory is built into the Hub: it has no address to set (an address is refused) | (none) |
| `update [--check \| --rollback] [--scheduled]` | Updates | Updates |
| `uninstall [--purge [--backup FILE] [--backup-password-file FILE] [--accept-older TIME] [--discard-database CLUSTER]]` | Remove Spoolwarden (asks) | Updates, footer line |
| `logs [<service>] [--lines 50\|100\|200]` | The end of a service's log | Logs |
| `add` | Prints where spools are added | (none) |
| `help [<command> \| aliases \| --markdown]` | Help; `--markdown` prints the command table for the user guide | (none) |
| `activity [--spool N] [--who WHO] [--days N]` | Show what was done on the Hub | Logs |
| `undo [<event id>] [-y]` | Undo a spool or slot change (root; asks) | (none) |
| `usage [--by month] [--printer PRINTER]` | Show filament used by printers | (none) |
| `export <dataset> [--out FILE] [--days N] [--printer PRINTER]` | Export Hub data as CSV (root) | Spools |
| `import spools\|locations <file> [--again] [-y]` | Import spools or locations from CSV (root; asks) | Spools |
| `report [--out FILE]` | Collect a redacted Hub report (root) | Logs |
| `status --history [--days 7\|30]` | Show check changes in the last 7 or 30 days | (none) |
| `pair --home-assistant [--control] [--text] [--no-wait]` | Pair Home Assistant (`--control` grants printer and slot control) | (none) |
| `local-intake status` | Does the local reader answer, which tiers it can use, the reader order | (none) |
| `local-intake install [--tier auto\|cpu\|gpu] [--version VERSION] [--planned] [-y]` | Install or upgrade the local reader from its signed release on this machine (root; sizes are shown first) | (none) |
| `local-intake update [--tier auto\|cpu\|gpu] [--version VERSION] [--planned] [-y]` | Upgrade the local reader to its latest signed release (root; sizes are shown first) | (none) |
| `local-intake share-corrections [on\|off] [--delete-waiting] [--status]` | Share corrections: `on` or `off` sets it (root); no word sets the reader to the saved value; `--status` shows both | (none) |
| `local-intake token [--remove]` | Set the local reader's bearer token (root; asked hidden, never shown), or remove it | (none) |
| `local-intake plan` | What installing the latest reader release needs, per tier (saved when run as root) | (none) |
| `local-intake remove [-y]` | Uninstall the local reader from this machine and switch the local reader off (root; its settings are kept) | (none) |
| `local-intake test <photo>...` | Read photos with the local reader only and print the result (nothing saved) | (none) |
| `label-reader corrections [list]` | The corrections waiting to be shared | (none) |
| `label-reader corrections remove <id>...` | Take corrections out of the list; nothing is sent (root) | (none) |
| `label-reader corrections retry <record>...` | Queue the corrections of records again that `list` shows as not waiting (root) | (none) |
| `label-reader corrections package <file>` | Save the exact zip that `send` would send, to look at it first | (none) |
| `label-reader corrections send [--reviewed CODE]` | Show the corrections waiting, then have the Label Reader send exactly those; `--reviewed` sends the list that `list` showed with that code, without asking (root) | (none) |

### Notes on some commands

- **`printer map <printer> --by-loading`** needs the running Hub: it works on the same session as the Hub page and the
  apps (see [When mapping fails](#when-mapping-fails-map-by-loading-filament-v050); the usual way is
  [Map slots](#map-slots)). It names each slot and you load it. At **Answer:** type `y` (or the slot you loaded, for
  example `A2`), `s` to skip it or `q` to stop; `?` lists the keys. When the printer does not report what was loaded, it
  asks for a number from a list instead; a printer with two nozzles wants `y right` or `y left`. A Klipper printer is
  mapped only this way.
- **`printer report <printer>`** (Bambu Lab printers only) makes a short file to attach to an issue when a printer is not
  known or its mapping
  failed. It holds no serial number, address, name or account id; read it first. When the printer can't be reached,
  the report is built from what the Hub saved and says so. **Collect a report** on the Hub page does the same.
- **`printer load`, `printer unload` and `printer clear`** need the running Hub. Each prints what will change and asks
  first; `-y` skips the question. `<slot>` is the slot's label as `printer show <printer>` gives it, and `load` also needs
  the spool's number. `unload` and `clear` send the spool recorded in the slot back to its place; `clear` also ends a wait
  for that slot. With the slot `auto`, `load` makes the Hub watch the printer's slots until you put the spool in an empty
  one; a spool already waiting on that printer is replaced, and `printer load <printer> auto --stop` ends the wait
  without asking.
- **`spool label`** needs the running Hub and `--out`; it writes one SVG file with a label for each spool number. The
  sizes `a4-63x34`, `a4-70x37` and `letter-66x25` are sheets: print them at actual size (100%), not fitted to the page. The
  codes hold the Hub's address: if the Hub is renamed or moves to another port, old labels stop opening from a phone's
  camera, but **Scan a label** in the app (Android) still reads them.
- **`devices show <device>`** lists a Weigh Station's settings with their ids; **`devices set <device> <setting> <value>`**
  checks the value against that setting, shows the change and asks first (`-y` skips the question).
- **`tag-reader flash`** writes the Tag Reader plugged into the Hub's USB (see [Flash a device](#flash-a-device)).
  `--port <port>` names its USB port. `--source <folder>` builds the firmware from the `reader` folder of a checkout with
  PlatformIO and flashes it; `--out <file>` only writes its `secrets.h` (mode 600) so you can build elsewhere
  ([reader/README.md](../reader/README.md)).
- **`events`** prints the newest 50 events, oldest first, as `Id`, `Time`, `Kind`, `Subject` and `What`; `--since` takes an
  event number or a time such as `'2026-11-17 04:00'`, `--kind print` keeps the kinds that start with it, and `--follow`
  keeps printing until Ctrl-C. If it says the events could not be read, run it with `sudo`. See [Alerts](#alerts).
- **`alerts set`** and **`alerts test`** need `sudo`. The types are `runout`, `paused`, `failed`, `printer_error`, `finished`,
  `storage`, `running_low` and `device_down`. `running-low` takes grams from 10 to 2000 and `storage-warning` a percent used
  from 1 to 99. See [Alerts](#alerts).
- **`weigh-station pairing-state`** prints one line: `paired with <address>:<port>`, `not paired`, or `not checked yet`
  (when you are not root, so it can't read the pairing).

Your spool inventory is in the Hub page, the web app and the apps. Port 7912 of the Hub (`http://<computer name>.local:7912`,
where `<computer name>` is the Ubuntu computer's own name; type `hostname` in a Terminal to see it) is the Klipper and
Spoolman-compatible API port: a browser that opens it gets one short page with the way to the Hub. It answers only the
Klipper printers you registered and the clients you list.

**Currency.** A new Hub's currency is EUR. Change it on the Hub page under **Settings**, **Inventory**, or with
`sudo spoolwarden inventory set currency USD` (any three-letter code).

## Storage locations

A **location** is a place where spools are kept: a shelf, a rack, a drawer, a row of boxes. Spoolwarden keeps one
ordered list of them. When you add a spool and do not say where it goes, the Hub walks that list and puts the spool in
the first place that suits it and has room. The name of the place is saved as the spool's location in the inventory.

Each location has:

- **Name.** Up to 100 characters; no two locations share a name (capitals are ignored).
- **Type.** **Bulk storage** is a shelf, rack or drawer that holds many spools, for example `Rack 1`. Its **Spool
  limit** is the most spools it takes; leave it empty for no limit. **Individual containers** are boxes or bags that
  hold one spool each, for example `Dry box`: you give the **Number of containers** (1 to 999) and the Hub names them
  `Dry box 01`, `Dry box 02`, and so on. A container with a spool in it is taken; the next spool goes to the lowest
  free one.
- **Filled automatically with.** **Nothing, only when you choose it**, **Any material**, or **These materials**
  (separated by commas, for example `PLA, PETG`). A material also takes its variants: PLA takes PLA+ and PLA-CF.
- **Use as overflow.** The location takes spools when their own places are full. Exactly one overflow location is the
  **Default overflow**.
- **Sealed spools go here.** Exactly one Bulk storage location takes the spools that are still sealed.

A fresh install starts with four Bulk storage locations: **Sealed stock** (takes the sealed spools), **Rack 1** (takes
PLA), **Storage box** (only when you choose it) and **Overflow** (the default overflow). Change, add or remove them as
you like.

### Where a new spool goes

For a spool you gave no location, the Hub decides in this order:

1. A spool that is **still sealed** goes to the location for sealed spools. Its limit does not apply. (A spool you add
   as opened is placed by the steps below.)
2. A location whose materials name the spool's material comes next. If several do, the one with the longest matching
   name wins (a PLA-CF spool goes to a `PLA-CF` location before a `PLA` one), and among equals the first in the list
   with room.
3. When no location names the material, the first location set to **Any material** that has room takes it.
4. When there is no room there, or the places that name the material are full, the spool goes to an overflow
   location: the default overflow first, then the other overflow locations in list order. When all are full, the
   default overflow takes it anyway, over its limit.

Example: **PLA rack 1** takes PLA and has a limit of 20; **PLA rack 2** takes PLA too. The first 20 PLA spools go to
rack 1. The 21st goes to rack 2, because rack 1 is full. A PETG spool is not named by either rack, so it goes to the
first place set to **Any material**, or to the overflow when there is none. Put the racks in the order you want them to
fill.

A location with a limit counts the spools whose location is its name, and the default overflow's limit counts too. If
there are two or more overflow locations and the default overflow has no limit, the others are never reached; the Hub
says so under the list.

### Choosing a place yourself

The location field of the add screens and **Move** on a spool offer the same list. **Automatic** (an empty location)
lets the Hub choose as above; the preview shows where each spool would go and why, for example `Rack 1 (the first
place for PLA with room)`. Choosing a place by hand works even when it is full: the limit only steers the automatic
choice. The name of an Individual containers location means its lowest free container; the lists offer the location
as one entry, not each container. To put a spool in one particular container, type that container's name (for example
`Dry box 04`) in the app's location field; the web app's list has no entry for a single container.

### What an upgrade does to the old settings

Earlier versions had five settings: **Locations**, **PLA rack**, **Box location prefix**, **Number of storage boxes**
and **Overflow location**. The first time the Hub starts on this version, it builds the list from them, so that spools
are placed where they were before. Nothing is lost, and spools already stored keep their place.

- The old locations become Bulk storage locations in their order. The PLA rack takes PLA. The storage boxes become one
  Individual containers location that takes any material. The overflow location becomes the default overflow, and
  the sealed-stock location takes the sealed spools.
- The old settings stay in `/etc/filament-kit/config.json`, untouched, but are no longer read. The list lives in
  `/var/lib/filament-kit/storage.xml`, which is part of a backup. A release from before the list reads
  its old settings again, without the changes made to the list; 0.8.2 has the list and keeps it, changes included.
- When one name had two jobs, the upgrade keeps the two apart and shows **Storage locations were converted. Check
  them.** under the list on the Hub page and in `sudo spoolwarden locations`. This happens when the box prefix is also
  the name of the PLA rack, the overflow or the sealed location (the boxes are then called `<name> (containers)`),
  when the prefix is empty (the boxes are called `Container`), or when the PLA rack, the overflow or the sealed
  location is the name of one of the boxes. Look at the list and save it; the notice then goes.

If the Hub cannot save or read `storage.xml`, it keeps running and places spools with the list the old settings give. It
says so as a **Hub** row (**Needs a look**) in `sudo spoolwarden status` and in the Hub page's Overview, for example
`Storage locations could not be saved (...)`, with the folder to check or the file to restore.

### Edit the list on the Hub page

Open **Settings**, then **Storage locations**. The list shows each location's **Location**, **How full** and **Takes**, with
the marks **Overflow**, **Default overflow** and **Sealed spools**. Use **Add a location** and a row's **Edit**; the up
and down arrows move a row (the list is the fill order); the menu at the end of a row has **Make default overflow**,
**Sealed spools go here** and **Remove**. **Where a new spool goes** under the list shows the order for each material
and follows your edits. Nothing is saved until you tap **Save storage locations**, which takes the setup code, or a
trusted computer.

The page enforces some rules. You cannot change a location's type while spools are stored in it. You cannot lower the
number of containers below the highest one that holds a spool. A new name cannot be the name of one of a set's containers (a clash that an upgrade carried over may stay).
Individual containers cannot be overflow or take the sealed spools, and an overflow location cannot take **Any
material** (it already takes any material when the other places are full). **Remove** asks first: the spools recorded
there keep that location until you move them, and the place is no longer offered for new spools. You cannot remove the
default overflow or the location for sealed spools; name another one first.

Renaming a location renames it on its spools in the inventory (`Renamed Rack 1 to Shelf A. 3 spools updated.`); a large
rename runs as a short job. The inventory has to be running for that.

### Edit the list on the command line

`sudo spoolwarden locations` prints the list in fill order: position, name, type, how full, what it takes and its marks.
Anything that changes the list needs `sudo`.

```bash
sudo spoolwarden locations add "Rack 2" --limit 20 --takes PLA
sudo spoolwarden locations add "Dry box" --type containers --count 6 --takes any
sudo spoolwarden locations edit "Rack 2" --name "Shelf B"
sudo spoolwarden locations move "Shelf B" --before "Rack 1"
sudo spoolwarden locations default-overflow Overflow
sudo spoolwarden locations sealed "Sealed stock"
sudo spoolwarden locations remove "Dry box"
```

`--takes` is `any`, `none` or a comma list of materials; `--overflow` (and, for `edit`, `--no-overflow`) sets overflow.
`remove` asks first; `-y` answers yes for a script. The rows are in the [command table](#everyday-commands). The
`sudo spoolwarden config` menu has the same screen under **Storage locations**, and `config set` refuses the old
settings and points to `locations`.

### In the apps

The app and the web app both list the places in fill order and show how full each is. The web app writes it in the
choice itself (`Rack 1 · 18 of 20`, `Rack 1 · 7 spools` when there is no limit, `Dry box · 3 free`, `Rack 1 · Full`).
The app writes it under the name (`18 of 20 spools`, `7 spools`, `3 free`, `Full`). A full place can still be chosen.
The location field of the add screen starts at **Automatic**; after **Check** (web app) or **Preview** (app) the line
under it says where the spools would go and why. **Move** on a spool offers the same list. The list itself is edited on
the Hub page or the command line, not in the apps.

## Checked-out spools

A spool is **checked out** from the moment the Hub records it in a printer's slot until it is returned. The Hub remembers
two things about it: its **Home**, the place it was in before (for example `Rack 1`), and since when it has been out.
**Return** sends it back to its home in one press and offers **Undo**; **Change home** changes where it will go back to.
The list of checked-out spools is on the Hub page, in the web app, in the app (Android) and at a Terminal. The Weigh
Station returns a spool too, when you scan its tag.

### When a spool is checked out

- Loading a spool into a printer's slot checks it out (**Load into slot** on the Hub page, the same in the web app and
  the app (Android)). On a Klipper printer it also happens when the printer shows a new spool in a slot by itself (a tag
  tap, the touchscreen, a macro or a lane change): the Hub records it as if you had loaded it.
- On a Klipper printer with one extruder, its slot reads empty or filled as its filament switch sensor says (**Filament
  not identified** when no spool is recorded), and **Not known** without a switched-on sensor or when several disagree. With a spool
  chosen and an empty sensor, the row shows the spool and says that the sensor reads empty.
- The home is the place the spool was in just before the load. A spool that came from no place is checked out as well,
  with **Home: not recorded**. A spool moved from one slot to another keeps the home and the time it already had.
- It stays checked out until it is returned. **Unload slot** and **Clear slot** on the Hub page send it back the same
  way, and so does loading another spool into the slot.
- **Return** is for a spool you took out of the printer by hand.
- Moving it with **Move** does not return it: only its place changes, and it stays checked out with its home.

### What Return does

- **With a home:** the spool goes to its home, whether or not that place is full (a limit only steers the automatic
  choice).
- **With no home recorded:** the Hub places it as it places an opened spool you add without a place (see
  [Where a new spool goes](#where-a-new-spool-goes)). When the storage rules have no place for it, the spool is left with
  no location and the result says **Returned.** without a place.
- **A Klipper printer's slot:** the Hub's record changes first and the printer never stops it. If the spool is recorded
  in one of that printer's slots, the printer answers and is not printing, the Hub also tells it to clear the slot, as
  **Clear slot** does. If the printer does not answer, or is printing, only the Hub's record changes, and the Hub page,
  web app, the app, and command line note **The printer could not be told to clear its slot.** Either way the Hub does not load the spool back into the slot while the printer still
  shows it there.
- **A Bambu Lab printer's slot:** only the Hub's record changes. The printer's own slot setting is left as it is.
- **Undo** puts the spool back in the slot, checked out again with its home and its time. It works for 7 days after the
  return, until the spool or its slot changes again; after that the Hub says **This changed again since, so it cannot be
  undone.**, **This is older than 7 days, so it cannot be undone.** or **This was already undone.** After an undo of a
  return the Hub adds **The printer still shows what it was set to.**
- **Change home** changes the remembered place only. The place has to be one of the storage locations; choosing a
  location of Individual containers means its lowest free container. It writes nothing that Undo can take back: change
  it again instead.

### The Hub page

Open **Spools**. The chip **Checked out (3)** shows the list of checked-out spools (the number counts them; it reads
just **Checked out** until the count has come). It sits between **In a printer** and **Running low**. A row shows, under
the spool's name, **In** and the place it is recorded at (the printer and its slot) while it is in a slot, **Home: Rack
1** (or **Home: not recorded**), **since 2026-11-20 14:05** in the browser's time, and the button **Return to Rack 1**
(just **Return** when no home is recorded). With nothing out the list says **No spool is checked out.**

**Return** asks nothing but needs the setup code, or a trusted computer, like every change on the page. It answers with
a message, **Returned to Rack 1.** (**Returned.** with no place), that has **Undo** for 10 seconds. After that, undo it
in **Logs**: choose **Activity**, and the return is a line (**Returned <spool> from <slot> to <location>.**) with its own
**Undo**, offered for 7 days.

Open a checked-out spool for its details: under **State** there is **Home: Rack 1** and the button **Change home**. It
opens a sheet, **Home**, with the storage locations (each as `Rack 1: 7 of 20 in use`); pick one and press **Save**. It
answers **Home is now Rack 2.** and needs the setup code or a trusted computer.

### A phone with the web app

In **Spools**, the chip **Checked out (3)** (shown even at 0) replaces the search with the list. Each row shows the
spool, **In <printer> – <slot>**, **Home: Rack 1** or **Home: not recorded**, **since 2026-11-20 14:05** in the phone's
time, and a button **Return to Rack 1** (**Return** with no home) beside it. A press returns the spool at once and shows
**Returned to Rack 1.** with **Undo** for 10 seconds; the web app has no other place for Undo. When more spools are out
than one page holds, the list says how many are shown (**20 of 31 shown.**).

Tap a row to open the spool. Under its summary the sheet has the same **Home** line, **Change home** (a menu of the
storage locations; the one you choose is saved at once, and the line says **Home is now Rack 2.**) and **Return**. None
of it asks for a setup code, and it works at the web app's public address too.

### A phone with the app (Android)

In **Spools**, the chip **Checked out (3)** comes after **Sealed only** and before **Running low**. A row shows **In
<printer> – <slot>**, **Home: Rack 1**, **since** and the time, and **Return to Rack 1** (**Return** with no home). The
spool's own screen shows the **Home** line with **Change home** (a sheet named **Home**: a tap on a location saves it at
once, and a message says **Home is now Rack 2.**) and the button **Return to Rack 1**. A return answers **Returned to
Rack 1.** with **Undo** for 10 seconds (longer if Android's own setting for more time to act asks for it). The activity
list on the spool's screen keeps an **Undo** on the return for 7 days. An empty list says **No spool is checked out.**
Changing a home cannot be undone.

### The command line

`sudo spoolwarden spools --checked-out` lists them, one row each (**No**, **Filament**, **Where**, **Home**, **Since**), then
`3 spools are checked out.` (`1 spool is checked out.`; `No spool is checked out.` when none). **Where** reads `In
<printer> – <slot>` for a spool the Hub has in a slot. **Since** is the time the Hub recorded, in UTC.

```bash
sudo spoolwarden spool return 12
sudo spoolwarden spool home 12 "Rack 2"
```

`spool return 12` asks nothing. It prints `Returned to Rack 1.` (`Returned.` with no place) and the line to undo it,
`To undo it: sudo spoolwarden undo 345`; `sudo spoolwarden undo` with that number puts it back, within the 7 days
above. `spool home 12 "Rack 2"` shows `Spool 12, <name>: home Rack 1, would be Rack 2.`, asks `Change the home of spool 12
to Rack 2?` and prints `Home is now Rack 2.`; `-y` answers yes for a script, and `Home is already Rack 2.` means
nothing changed. For a spool that is not checked out both say `This spool is not checked out.` The rows are in the
[command table](#everyday-commands).

### At the Weigh Station

Scan the tag of a checked-out spool. The display reads **Returning**, the spool's name, **Home: Rack 1** (or **Home: not
recorded**), **Yellow: weigh it** and **Hold: skip weighing**, and the Weigh Station says "Checked out spool. Press
yellow to weigh it, or hold yellow to skip weighing."

- **A short press of yellow weighs it.** Put the spool on the scale, wait until the reading has settled (over 20 g) and
  press yellow: the display shows the weight, the name and the home with **Hold yellow: save**, and the Weigh Station
  says, for example, "1042 grams. Hold yellow to save." A short press again weighs it again. **Hold yellow** (0.8 s)
  then saves the weight on the spool and returns it.
- **Holding yellow at once** returns it without weighing, and the spool's weight stays as it was.
- Either way the display then reads **Returned**, the name and **to Rack 1** (and **1042 g left** after a weighing), and
  the Weigh Station says "Returned to Rack 1." ("Returned." when it names no place). The return can be undone like any
  other.
- **Red** starts over and returns nothing; it says "Cancelled." Scanning another tag starts over too.
- With no scale at all, a short press says "No scale here." and a hold still returns the spool. If the Hub says the spool
  is no longer checked out, the display shows **Not checked out**.

The Weigh Station shows only the one spool you scanned, never a list of checked-out spools; the list is in the places
above. A Weigh Station that talks to an older Hub, one that does not say whether a spool is checked out, handles the
tag as any known spool.

## Alerts

The Hub records events: a print starts, pauses, runs out of filament, fails or finishes, a printer reports an
error, a spool is added, moved, weighed or runs low, the Hub's disk fills, a device stops answering. Some of these are
**alerts**: the ones whose **alert type** is on. Every event is written whether its type is on or not; the switch only
decides which of them are shown to you as alerts.

### The alerts

| Alert | When | On at the start |
|---|---|---|
| **Filament ran out** (`runout`) | A print is paused because the filament ran out. | On |
| **Print paused** (`paused`) | A print is paused for another reason (by you, by an error, or the Hub cannot tell which). | On |
| **Print failed or stopped** (`failed`) | A print stopped before it finished, also when it was cancelled. | On |
| **Printer error** (`printer_error`) | A printer reports a problem; the alert gives its error code. | On |
| **Print finished** (`finished`) | A print is done. | Off |
| **Storage almost full** (`storage`) | The Hub's disk passes the warning limit, and again at the limit that makes it full. | On |
| **Spool running low** (`running_low`) | An opened spool has gone to or under the running-low limit. | On |
| **Device stopped answering** (`device_down`) | A Weigh Station or a printer stopped answering. | Off |
| **High humidity** (`humidity`) | A printer or device reports humidity above the limit (55 % at the start). | On |
| **Setup code used in place of a sign-in** (`setup_code`) | The setup code was used where an Enterprise sign-in would otherwise be needed. | On |
| **No administrator can sign in any more** (`admin_login_lost`) | Enterprise is on and no administrator is left who can sign in. | On |
| **Alerts from your rules** (`rule`) | A rule you saved sent an alert, see [Rules](#rules). | On |

The Hub watches the Bambu Lab and Klipper printers you have added. It learns a printer's state when the Hub starts and
alerts only on changes after that, and not for the Hub's own slot-mapping prints. The Weigh Station is watched only when the Hub
has its address (the `station.url` setting) and exactly one station is paired; Tag Readers are not watched.

An alert about a state that lasts (a paused print, a full disk, a stopped device, a spool running low) stays as a banner
until the state ends; one about a moment (a failed print, a printer error) stays for 24 hours. A finished print is only a
short message and an entry in the list. When a state ends, the Hub writes an event saying so (for example **No longer
running low: ...**), which is not an alert.

<a id="where-you-see-them"></a>

### Alert delivery

- **The banner.** An alert shows as a banner at the top of the web app, of the app (Android) and of the Hub page: its
  title, a line of detail, the time, a button to the place that deals with it (**Open the printer**, **Show running
  low**) and **Dismiss**, which hides that banner on that device (on the Hub page: in that browser) until it changes. At
  most two show; the rest are one line, **<n> more alerts**, that opens the Alerts list. Only warnings and problems are
  banners.
- **The Alerts list.** **Recent alerts** (in the web app: **More**, **Settings**; in the app (Android): **Settings**,
  **Alerts**; on the Hub page: **Settings**, **Alerts**, the button **Recent alerts**) lists what is **Happening now**,
  then the alerts of the **Last 7 days**, newest first. The list shows only alerts whose type is on.
- **The Terminal.** `sudo spoolwarden events` lists the events and `sudo spoolwarden events --follow` prints them as they
  come; `--kind print` or `--kind spool.low` narrows them. The Hub keeps events for 400 days (the setting
  `events.keep_days`, 30 to 3650), in `/var/lib/filament-kit/events`, which backups include.
- **`sudo spoolwarden status`** and the Hub page's Overview have a row for the Hub's disk (`Storage: 41 GB free of 117 GB
  (65 % used)`, which needs a look past a limit) and, while some spools are running low, a note `Running low: 2 spools`.
  The Overview also has a **Running low** card and a **Storage use** panel; see [Running low](#running-low) and
  [Storage use](#storage-use).

### A computer with the Hub page

The banners on the Hub page are at the top of the page, whichever section is open. Their buttons go to the printer's row
in **Printers** (**Open the printer**), to the Overview's **Running low** window (**Show running low**) or **Storage use**
panel (**Show storage use**), or to **Devices** (**Open Devices**). While a Hub page tab is open, a new alert also shows
as a short message with **Show**, which goes to the same place. The page asks the Hub every 10 seconds and asks at once
when the tab is shown again.

For a notification of the browser itself, go to **Settings**, **Alerts**, **On this device** and switch on
**Notifications in this browser**. The browser asks once whether to allow notifications; the switch stays on only if you
allow them. The words under it say `Shown while a Spoolwarden tab is open in this browser. With the tab in the background
they can arrive up to a minute late.` That is the limit: a notification arrives only while a Hub page tab is open in
that browser, so with every tab closed nothing arrives (the phone's apps do that, see below). A notification about a state
that lasts is closed again when the state ends, where the browser allows it; clicking one opens the place that deals with
it. The switch is kept in that browser only and needs no setup code. Two things stop it:

- If the browser blocks notifications for the Hub's address, the page says **Blocked in this browser's settings**. Allow
  notifications for the address in the browser's site settings, then switch it on again.
- A browser shows notifications only on a secure connection. If the page says **This browser cannot show notifications**,
  open the Hub at its public address, which has a certificate this browser trusts.

**Send a test alert**, on the same page, sends one test alert to this browser (`Sent.`); it shows as a short message and,
if the switch is on, as a notification. **Recent alerts** opens the Alerts list.

### A phone with the web app

While the web app is open, a new alert also shows as a short message. The page asks the Hub every 10 seconds and stops
while it is hidden, so an alert that came meanwhile shows when you open it again.

With the app closed, the phone gets a notification only through **Web Push**. It is off by default and works only at the `web`
Feature's address, not at the Hub's own address. It needs **Settings > Security, Alerts to phones while the web app is closed** on the Hub page (or `sudo spoolwarden config set web.push on`), `pip install 'spoolwarden[push]'` and a
way out to the browsers' push services for the web service (the steps are under
[Claude connector and web app](#claude-connector-and-phone-web-app)). Then, in the web app's **Settings**, **Alerts on this
phone**, switch on **Notify this phone** and allow notifications. On an iPhone this works only from the Home Screen:
in Safari the page says **This browser cannot receive alerts. Alerts on iPhone work only from the Home Screen.**
([Use the web app on an iPhone](install-iphone-web-app.md#alerts)). **Send a test alert** on that page sends one
notification to the phones that switched this on, at most one every 30 seconds.

### A phone with the app (Android)

In the app's **Settings**, **Alerts**, the switch **Alerts on this phone** is off until you turn it on. Turning it on asks
Android to allow notifications and, on Android 17 and newer, local network access. While it is on, Android shows a small
permanent notification, **Watching the Hub for alerts**, and each alert arrives as a notification, also with the app
closed. The app asks the Hub itself, so alerts arrive only while the phone can reach the Hub (at home, on its network).
What happened meanwhile shows when it reaches the Hub again, as a notification if it is less than 24 hours old. **Send a
test alert** on the same page tests this phone. See [Using the app, Alerts](android-app.md#4-alerts).

### Send a test alert

`sudo spoolwarden alerts test` sends one test alert to every device that asks within a minute: an open web app, an open
Hub page and every Android phone that has the switch on. It says `Test alert sent. Every device that asks in the next 60
seconds gets it.` The web app (with Web Push), the Hub page and the app (Android) also have their own **Send a test
alert** buttons, as above.

<a id="rules"></a>

### Rules

A rule does one thing when the Hub records an event. Rules are saved as one list, by root only:

```
sudo spoolwarden config set operational_rules '[{"key":"night-fail","trigger":"print.failed","action":"hub.send_alert","arguments":{"message":"Look at the print farm","severity":"bad"},"enabled":true}]'
```

The setting replaces the whole list; `[]` removes all rules. These two actions run with nobody signed in:

- **`hub.send_alert`** sends an alert. `message` is its title: one line of 1 to 120 characters, without a blank at either
  end, and `severity` is `info`, `warn` or `bad`. **Everyone who gets alerts reads the message**, so put no secret in it.
  The message is not translated. A rule cannot be set off by a rule's alert.
- **`print_management.recompute_schedule`** (Print Management, `scope` names what to recompute) asks for the schedule to
  be computed again, with nobody signed in. **You see nothing change**: it writes an audit record and a wake-up signal
  that nothing reads yet. It runs once in a round for a rule and scope.

The Hub works through events about every five minutes, so an alert can come that much later, and an event that is an hour
old or older is not acted on. For anything urgent use the alert types above. A rule sends at most 10 alerts in an hour
and all rules together at most 60. The alert that reaches a limit says that further alerts are not sent. `sudo
spoolwarden alerts rules` lists what is waiting or was refused, and why. An alert whose sending gave no clear answer is
not sent again.

The first rule you ever save starts at the Hub's next round: events recorded before that round, up to about five minutes
after saving, send nothing.

A release older than 0.8.90 does not know `hub.send_alert`: `update --rollback` and a nightly build's way back are
refused while such a rule is saved. **Before you install an older release by hand over this one, remove such rules
first.**

<a id="which-alerts-are-on-and-the-limits"></a>

### Alert settings and thresholds

On the Hub page, **Settings**, **Alerts** has a switch for each of the twelve alerts, in the order of the table above, and
under **Spool running low** a switch **Only when it is the last spool of that filament**. Below them are **Running low
under** (grams, 10 to 2000) and **Storage warning at** (% used; it must be lower than the 95 % at which storage counts as
full). **Save alerts** saves all of it at once, asking for the setup code like the other settings, and the heading shows
how many of the twelve are on. The same settings are in `sudo spoolwarden config`, in its **Alerts** group.

At a Terminal on the Hub:

```
sudo spoolwarden alerts
sudo spoolwarden alerts set running_low off
sudo spoolwarden alerts set finished on
sudo spoolwarden alerts set running-low 200
sudo spoolwarden alerts set storage-warning 80
```

`sudo spoolwarden alerts` shows each type with its key, the events it covers and whether it is on, then the limits: **Running low
under** 150 g (10 to 2000) and **Storage warning at** 85 % used (1 to 99). Storage counts as full at 95 % used, or with
under 1 GB free, whatever the percentages say; that limit is not changed from the Terminal. The settings are in `alerts.xml`
in `/var/lib/filament-kit`, which backups include. If it cannot be read or saved, `sudo spoolwarden status` says so and the
defaults apply meanwhile. The apps show and change none of these; the Hub page and the Terminal do.

### Running low

A spool is **running low** when it is opened (not sealed, not empty) and has no more than the limit left (150 g unless you
changed it). `sudo spoolwarden spools low` lists them, least filament first: `Spool`, `Filament`, `Left`, `Location` and
`Stock`, which says how many more spools of the same filament are not empty (sealed ones count), or **Last one**. The web
app has a **Running low (n)** button in the spool search; the app (Android) has a button on its home screen and a **Running
low (n)** filter in **Search**; `status` has the note row. The alert is raised once, when a spool goes under the limit.

On the Hub page, the Overview has a **Running low** card while any spool is running low; with none, there is no card.
Its heading shows how many, and it lists up to five spools, each with its colour, filament, `Spool 41`, `180 g left`, its
location and either `2 more in stock` or **Last one**. With more than five, **Show all <n>** (and the banner's **Show
running low**) opens a **Running low** window with every spool and the line `Spools at or under 150 g that are opened.`
and a link, **Change it in Settings**, to **Settings**, **Alerts**.

### Storage use

The Hub measures the disk that holds its data and, when it is another disk, the one that holds the backups. The row in
`status` shows the fullest. At the **Storage warning** limit (85 % used unless you changed it) the **Storage almost full**
alert is raised and the row needs a look; at 95 % used, or under 1 GB free, the alert becomes **Storage on the Hub is
full**. When the disk is fine again the Hub writes an event saying so.

On the Hub page, a Storage row that needs a look has the button **Show storage use** on the Overview (the banner's
**Show storage use** is the same). It opens the **Storage use** panel (a sheet on a phone): a bar for **The Hub's disk**
and, when it is another disk, **The backups disk**, each with `41 GB free of 117 GB (65 % used)`, then what the Hub keeps
and the space each takes: **Backups** (with a button, **Open Backups**), **Photos of recently added spools** (with how
many records Recently added keeps), **Label Reader on this Hub** (a link to **Settings**, **Label Reader**), **Events**
and **Logs**.

### Old print files

With Print Management, print files are kept for ever until you set a number of days. On the Hub page, open **Production**, **Print files**, enter **Days since a file was last used** (7 to 3650, or 0 to keep them for ever) and press **Save**. Before a smaller number is saved, the page says how many files and how much space the next clean-up would remove. A removed file cannot be brought back; the job and its history stay, and uploading the same file again brings it back. The command line is `sudo spoolwarden config set print_files.keep_days 90`. See [Cleaning up old print files](enterprise.md#cleaning-up-old-print-files).

## Bambu Lab printers

Klipper printers (through Moonraker) are a separate, opt-in Feature that is never part of a Setup: switch it on with
`sudo spoolwarden features on klipper`. See [Klipper printers](klipper.md) (v0.4.0). The rest of this section is about
Bambu Lab printers.

The Hub discovers Bambu Lab printers through local network announcements. Requirements:

- The Ubuntu computer must be on the **same network segment** as the printers: the same router or switch and
  the same Wi-Fi / LAN, not a separate guest network or VLAN. Announcements do not cross routers.
- If the computer runs a firewall (for example `ufw`), allow incoming **UDP ports 2021 and 1990** from your
  home network, for example `sudo ufw allow from 198.51.100.0/24 to any port 2021,1990 proto udp` (use your
  own network's range).
- A Hub inside **WSL**, a virtual machine with NAT networking, or a container without host networking does
  not receive the announcements (and phones can't reach it). In WSL, switch to mirrored networking
  (`networkingMode=mirrored` in `.wslconfig`; see [Running the Hub in WSL](install-server.md#running-the-server-in-wsl)).
  Otherwise add the printers by hand with **Add a printer** on the Hub page's Printers section (below), or with
  `sudo spoolwarden printer add`.

A printer appears in the app once it has been seen on the network (or added by hand with its IP address or its name,
which is kept as you typed it and looked up each time it is used); you then enter its Access Code in the app to set it up.

### Add a printer

Use any of these ways:

- On the Hub page ([Install the Hub](install-server.md#the-setup-page-v040)): open **Printers**, **Add a printer**, choose
  the type (Bambu or Klipper), and give an IP address or a name. A Bambu printer also needs its **Access Code** (shown
  on the printer's screen; the serial number can be left blank, the Hub reads it from the printer). A Klipper printer
  needs no Access Code. The web app's **Manage printers** adds a printer too.
- In the app: open **Printers**. The printer must already be in the list (the Hub finds it on the network).
  Tap it, and type its **Access Code**. To add a Klipper printer, tap **Add a Klipper printer** at the end of the list
  (name, address, port; the API key, if it needs one, is set later from the printer's own screen).
- On the Ubuntu computer: `sudo spoolwarden printer add`. Enter the name, IP
  address, serial number and Access Code.

Then run **Map slots** (next section), and load spools into the printer from the app.

### Map slots

Before the Hub takes filament off your spools in the inventory, it has to learn how the printer numbers its AMS
slots. **Map slots** in the app (or `sudo spoolwarden printer map <printer>` on the Ubuntu computer) does that:

- It briefly changes the colour of each AMS slot that holds filament, and of each external holder, to a test colour,
  checks which slot showed it, and puts every slot back as it was. An AMS slot that the printer reports as empty is
  skipped.
- It then runs a short calibration job that has **no heating and no motion** (only comments and a wait), so
  the printer reports which slot it used for each filament. The job file is deleted afterwards.
- External holders (a spool holder outside the AMS, numbered as its own id) stay out of the calibration job and keep
  their own ids, and so do empty AMS slots. A printer with no AMS unit needs no job: its holders keep their own ids
  and it maps without one.
- A printer can end up mapped with no named numbering scheme. Slots that are empty today show as "no number yet"
  until a spool is loaded in them and the printer is mapped again.
- On a printer whose numbers fit no known scheme, mapping may run one short job per scheme, so it takes longer than
  a single job.
- The printer must be **idle** (not printing, paused or preparing) and online, or mapping is refused.

Until mapping succeeds, filament use is **only logged** (you can see it in the app's usage list) and nothing is
taken off your spools. If a slot could not be put back, mapping says which one so you can check it on the
printer.

- **Stopping a mapping** (Ctrl-C, closing the terminal, or restarting the Hub) always puts the slots back
  first and then reports the mapping as failed. If the computer loses power or the process is killed mid-way,
  the Hub keeps a note of every slot's original setting (`/var/lib/filament-kit/printers/<serial>/slottest-snapshot.json`);
  the next mapping run, or the Hub when it starts and the printer is idle, puts back every slot that still
  shows a test colour before doing anything else. A slot you changed in the meantime (another spool, Bambu
  Studio, the touchscreen) is left as you set it. A calibration job file left on the printer is deleted then
  too. A mapping refuses to start while that restore is not confirmed.
- Test colours are near-pure reds, `FAnn00FF` (the first two digits F7 to FE). Mapping picks test colours that
  no slot holds, so a real spool of such a red is mapped like any other. If the note file cannot be read,
  mapping says so: set the filament of any slot showing such a red again (on the printer or in Bambu Studio),
  then delete the file and map again.
- The calibration job is stopped at once if the printer starts heating or loading a filament, and a filament
  left loaded in the toolhead afterwards is reported. Only the calibration job itself is ever stopped: if
  someone starts another print meanwhile (touchscreen or Bambu Studio), mapping gives up on the calibration and
  leaves that print alone.
- Loading a spool and mapping never run at the same time on one printer; the second one is refused with "try
  again".

When a print ends, its filament is taken off the spools in its slots. An entry in the usage list says why when it
could not be: for example the printer didn't say which slots it used (`no_mapping`), or a slot isn't in the slot
map (`unmapped_slot`, run **Map slots** again).

If the Hub stops, or the inventory does not answer, while filament is being taken off, the Hub never takes it off twice.
An entry that may or may not have been taken off says so (`deduction_uncertain`). Check the spool's weight, then choose on
the Hub page (**Printers**, live view, **Filament used**) or in the web app: **Taken off** keeps the weight as it is,
**Not taken off** takes the grams off now, once. If that spool is gone or was replaced, **Not taken off** closes the entry
and nothing is taken off any spool (`spool_changed`). If the Hub stopped before it knew what the print used
(`settlement_interrupted`), or an error ended the calculation (`settlement_failed`), nothing is taken off: correct the
spool's weight yourself.

After a reconnect or a restart of the Hub a printer can report its last print once more. The Hub takes nothing off for it
when the print has the same id, file and plate (`print_repeated`). It asks whether the file was printed again when the id is
the same but the file or the plate is another one, when the id is the same and the printer was idle in between, and when
there is no id (a print from the LAN, a card or the touchscreen) and the Hub did not hear that the printer was idle in
between. When the Hub heard that the printer prepared a print, that print is a new one. Choose **Taken off** if it was
one print, and **Not taken off** if it was printed again. Until you answer, the entry is in no total. A report that may be
such a repeat and for which nothing was taken off, for example because the printer could not be reached, is in no total
either, and its entry says so. When nothing was taken
off for any earlier report, for example because the printer could not be reached, the Hub settles the next one, and the totals
count these reports as one print. It asks first when the spool in the slot, or its weight, is not the one of the first report,
or when the Hub could not see the spools then.

While the Hub cannot write its files, for example on a full disk, an ended print is marked as not saved
(`settlement_unsaved`). The Hub keeps it in memory, tries again every minute, and takes the filament off when the print is
saved. If the spool in a slot, or its weight, may have changed before the Hub knew what the print used, it asks you first:
**Not taken off** takes the grams off the spool that the entry names. If the print used another spool, choose **Taken
off** and correct the weights yourself. If the Hub stops first, the print is gone from the list and only the Hub's log has
the amounts. A record of a print that was damaged is set aside and shown under **Checks**; nothing is taken off for it, and
other prints go on.

Spools in a Bambu printer's slots have the location "<printer name> – AMS <slot>" in the inventory (the printer's
serial number when it has no name). Renaming the printer updates the locations of its loaded spools. If you
add a configured printer again, leave the name blank to keep it or enter a new name to update its spool locations.
If an inventory error interrupts a rename, enter the same name again to finish moving the spools.

#### When mapping fails: map by loading filament (v0.5.0)

If **Map slots** keeps failing, map the printer by hand. On the Hub page, open **Printers** and tap **Map by loading
filament** next to the printer (it is also offered under a failed mapping). The web app's Printers section and the
app's printer screen have the same button, and `sudo spoolwarden printer map --by-loading <printer>` does it in a
terminal (it needs the running Hub). All four share one session per printer. The page names one slot at a time:

1. It says, for example, "Load A2 to the nozzle, then wait." Load that slot on the printer's screen.
2. When the printer reports the load, the page asks "The printer now reports A2 loaded. Is that the A2 you loaded?"
   Tap **Yes**. If you loaded another slot, pick it after **No, I loaded** and tap **Save that**.
3. **Skip** leaves a slot unmapped; **Stop** ends the mapping and keeps what you confirmed.

On a printer with two nozzles the page also asks which nozzle, unless the printer says so itself. A printer that does
not report what is loaded gets a list instead: pick the slot, and the page records it as entered by hand.

Afterwards, loading spools into those slots works. Filament use comes off the spools only once **Map slots** has
proven the printer's slot numbering; until then it is only logged, and the page says so. A later **Map slots** never
changes a slot you confirmed: if it finds something else, it says so instead. The page asks you once whether to
share the map in a printer report for other owners of the same model. Spoolwarden sends nothing itself: **Yes** says how
to make the report (**Collect a report** on the Hub page's Printers section, on the printer's screen in the
app or in the web app, or `sudo spoolwarden printer report <printer>`) and attach it to an issue.

A Klipper printer has the same button: it names its tools or lanes, and you make each one active. See the Klipper
guide.

If a printer's certificate changed, the Hub stops talking to it. If you reset the printer or its mainboard was
replaced, add the printer again with its Access Code. If not,
something else may be answering at the printer's address: check the printer's IP before re-adding it.

**Backups and restore (v0.4.0).** The web unit runs as its own user, `filament-kit-web`, with its state in
`/var/lib/filament-kit-web` (the Claude connector's sign-ins, its token, push keys). Backups include it and keep the
file permissions (`tar --acls --xattrs`). If you restore a backup by hand, extract it with `tar --acls --xattrs`
into a removed or empty folder, or run `sudo spoolwarden features apply` afterwards; otherwise the web unit loses
read access to the files it needs.

A backup of your spools and settings is made every night in `/var/backups/filament-kit` (the last 14 days are
kept, unless you change that on the Hub page).

### Backups and restore (v0.5.0)

A backup is **one zip file** with everything Spoolwarden keeps, so a new machine can be brought back to how this one was:

- the inventory database (your spools and filaments);
- the settings, the setup code, the trusted computers, the printers and their slot maps, the Hub's certificate;
- the paired phones and Slicer Sync, the Tag Readers' tokens, the web unit's sign-ins, the Weigh Station's pairing;
- `manifest.xml`, which lists every file with its checksum, and the Spoolwarden version and Features it came from.

Not in it: the program itself, the downloaded releases, the logs, the Slicer presets from Bambu itself that Slicer Sync uploads and
earlier Filament Catalog versions. Those come back by themselves.

**Keep the zip somewhere safe.** It holds every secret Spoolwarden has: the Anthropic key, the printers' Access Codes and
the certificate's private key. The zip is not encrypted unless a backup password is set (on the Hub page under
**Settings**, **Backups and restore**, or with `sudo spoolwarden backup password`): then every new backup is encrypted
with it, and a restore asks for it. Where a command takes `--password-file FILE` or `--backup-password-file FILE`, the file
is a text file that holds only the password, readable by root.

**Make one.** On the Hub page, open **Settings**, then **Backups and restore**, and tap **Back up now**. The list below it shows the backups (the
nightly ones too, the newest first) and **Download** saves one as
`filament-kit-backup-<computer name>-<date>-v<version>.zip`. Both take the setup code, or a trusted computer. At
the Hub:

```bash
sudo spoolwarden backup create
```

**Restore on a new machine.** Install the Hub as usual, then either:

- on the Hub page, under **Settings**, **Backups and restore**, choose the zip and tap **Upload and check**. The page says what
  is in it. Type `restore` and tap **Restore**; or
- copy the zip to the Hub and run:

  ```bash
  sudo spoolwarden restore filament-kit-backup-<...>.zip
  ```

The restore checks every file against the manifest first, and refuses a backup made by a newer version of Spoolwarden
(it says which version to install first). It keeps a backup of what is on the machine now, puts everything back,
turns on the Features the backup names (installing what they need), and shows `sudo spoolwarden status`. Afterwards the
setup code, the trusted computers, the printers and the pairings are the ones from the backup: phones and Slicer
Sync keep working without pairing again.

**A nightly file** (`<date>.tar.gz`, or `<date>.tar.gz.enc` with a backup password) is restored the same way, with
`sudo spoolwarden restore <date>.tar.gz`.

**When what is on the machine is damaged.** If no backup of it can be made because a database is damaged or missing,
the restore copies the present folders as they are into a folder named `present-data-<date>-...` among the backups
(readable by root only; as in a normal backup, without the backup password, the enterprise master key, the web
key and the session seals), says where it is, and goes on. It refuses, changing nothing, if that copy fails too, for example when the disk
is full or a database is reached through a link. Remove the folder once you no longer need it.

**A data folder that is a disk or bind mount of its own, or has one inside it** (the Hub's data on a second disk,
for example) cannot be replaced by a restore yet. The restore refuses before it stops or writes anything and names the steps: stop
the Hub, unmount, make the plain folder with the owner and rights the refusal names, restore, copy the restored
content back onto the disk, mount it again.

On a machine with **another computer name**, the Hub makes a new certificate, and the phones and Slicer Sync need
pairing again (**Devices**). With a release tarball, `sudo ./install.sh --restore <zip>` installs and restores in one
step. For a backup of a Hub on PostgreSQL add `--modules server,enterprise`.

**A restore that failed part way** can leave earlier folders in place beside the Hub's own folders in `/etc` and
`/var/lib`. Their names end in `-restore-old`, `-restore-new` or `.retiring`. No further restore starts while they are
there, and the message names each one and gives one `sudo mv` command for it. Run those commands, then restore again.
Move these folders, do not delete them: they may hold the only copy of your earlier data. The commands look like this:

```bash
sudo mv /etc/<folder>-restore-old /etc/<folder>-restore-old.kept
```

### Your own printer data (override)

Printer and AMS specifications are stored in `bambu_hardware.xml`. To add or correct an entry, place an override at `/etc/filament-kit/bambu_hardware.xml`. It overrides matching elements in
Spoolwarden's own file, and the updater never replaces a file you made.

Your file must carry a **version above Spoolwarden's own file**, in its first line: for example, when its own file
says `<bambu-hardware version="1.0">`, write `<bambu-hardware version="1.1">`. A file whose version is the same
as or lower than its own is **ignored**, so an old file never hides newer data that an upgrade brings.
`sudo spoolwarden status` then shows a note: `override version ... is not newer than the kit's own ...: ignored`. After an upgrade that ships a newer file, check that note: raise your file's version again, or delete
your file if the new release already has what you added. A file with mistakes is refused whole (the last good
data stays in use), and status names it.

<a id="presets-in-bambu-studio"></a>
## Prusa CORE One L

The experimental local PrusaLink integration reports job state, progress, remaining time and temperatures and can pause, resume or stop the current job. It has automated protocol tests but is not physically qualified. Other Prusa models, automatic inventory deductions and filament-slot control are not claimed here.

1. Enable **Printers** in the Hub's **Features** menu. On the printer, enable local PrusaLink access under **Settings → Network → PrusaLink**. Reserve its private LAN IPv4 address and obtain its local PrusaLink login.
2. On the Hub, create a protected environment file without overwriting any existing contents:

   ```bash
   sudo touch /etc/filament-kit/prusa.env
   sudo chown root:root /etc/filament-kit/prusa.env
   sudo chmod 0600 /etc/filament-kit/prusa.env
   sudoedit /etc/filament-kit/prusa.env
   ```

   For one printer, enter the following, replacing the example address and login:

   ```ini
   SPOOLWARDEN_PRUSA_HOST=192.168.1.21
   SPOOLWARDEN_PRUSA_USER=maker
   SPOOLWARDEN_PRUSA_PASSWORD=replace-with-local-login
   ```

   For multiple printers, use this line instead; it takes precedence over the single-printer settings. Use distinct reserved addresses and each printer's own credentials.

   ```ini
   SPOOLWARDEN_PRUSA_PRINTERS='[{"host":"192.168.1.21","user":"maker","password":"replace-first-password"},{"host":"192.168.1.22","user":"maker","password":"replace-second-password"}]'
   ```

   Keep this file private; it contains printer credentials.
3. Run `sudo systemctl edit filament-kit.service` and add the following to the editable drop-in:

   ```ini
   [Service]
   EnvironmentFile=/etc/filament-kit/prusa.env
   ```

   When all printers are idle, apply the change:

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl restart filament-kit.service
   sudo spoolwarden status
   ```

4. On the Hub's **Printers** page, discover the **prusa** family. Select the row matching the printer's serial number. If it is offline, try again when it is reachable. If two addresses report the same serial, correct the duplicate before discovering again.
5. Verify the model, serial number, live temperatures and job state against the physical printer before relying on the controls. The available actions depend on the observed state: pause or stop when printing; resume or stop when paused.

If discovery fails, check the printer's LAN address, local PrusaLink login, service status and environment file. Do not expose PrusaLink to the internet. See [Prusa network setup](https://help.prusa3d.com/article/network-connection-core-one-l-core-one-mk4s-mk3-9s_736892).

## Slicer presets in Bambu Studio

The Hub builds one Bambu Studio filament preset for each filament line you own (a line is a brand's product,
for example one brand's PLA, without the colour), for each of your printers and each nozzle size. Slicer Sync
then installs them in every Bambu Studio folder on the PC ([Stable and Beta Bambu Studio](#stable-and-beta-bambu-studio-v040)); Slicer presets already there are never replaced unless you accept an update.

- Names look like `<brand> <line> @Bambu Lab <printer> <nozzle> nozzle`.
- Inventory data for your filaments wins over the Filament Catalog, and the Filament Catalog wins over Bambu's own starting preset
  (the "Bambu Studio parent").
- **Your edits are kept.** If you change a preset in Bambu Studio, the Hub keeps those values the next
  time it builds.
- **Delete Slicer presets in Bambu Studio, never on disk.** Slicer Sync never deletes preset files. A preset that is
  no longer built is listed as "delete in Bambu Studio" in the sync log; delete it there yourself.
- A generated preset you delete in Bambu Studio stays deleted: later builds leave it out. To get the deleted
  ones back, run `sudo spoolwarden presets restore-deleted`; the next build brings them back and Slicer Sync
  installs them.
- Bambu's cloud keeps about 100 filament Slicer presets. The rest stay on this PC only.
- A line the Filament Catalog doesn't have: in the app tap **Add a line to the Filament Catalog** (on the Slicer presets screen), fill in the line and tap **Save to the catalog**. The Hub page has its own box for this, **Add your own entry**.
- To change which Bambu preset a line starts from, change its **Bambu Studio parent**: in the app, on the
  **Check the spools** screen while you add spools (field **Bambu Studio parent**; it applies to every colour of
  that line), or in **Add a line to the Filament Catalog**, or on the Ubuntu computer with `sudo spoolwarden presets lines` (lists the
  lines) and `sudo spoolwarden presets set-parent <line> <parent>`.
- To see how the last build went: `sudo spoolwarden presets status`. To rebuild now:
  `sudo spoolwarden presets build`. (It needs Slicer Sync to have run once.)

## Slicer presets in Orca Slicer

The Hub can also build filament Slicer presets for Orca Slicer, for your Bambu Lab printers and for other printers Orca
Slicer knows (for example a Sovol). This is off until you ask for it with `sudo spoolwarden config set`:

- `sudo spoolwarden config set presets_orca on` makes Orca Slicer presets for the Bambu Lab printers the Hub knows, for every nozzle Orca
  has for them except 0.2. To choose the nozzles, run for example
  `sudo spoolwarden config set presets_orca_nozzles '["0.4", "0.6", "0.8"]'`.
- `slicer_printers` adds printers that are not Bambu Lab ones. Each entry names the printer as Orca Slicer
  does and its nozzles. Put the list in a file, for example `printers.json`:

  ```
  [
    {"name": "Sovol SV08 MAX", "slicer": "orca", "nozzles": ["0.4", "0.6", "1.0"],
     "label": "SV08 MAX"}
  ]
  ```

  Then run `sudo spoolwarden config set slicer_printers --file printers.json`, and `sudo spoolwarden presets build`.

  `label` (optional) is the printer's name in the preset names. `compatible_printers` (optional) gives, for each
  nozzle, the name of the printer preset in Orca Slicer that the filament preset belongs to. Leave it out unless
  your printers have other names in Orca Slicer: by default each nozzle gets Orca Slicer's own printer name,
  `<name> <nozzle> nozzle`, for example `Sovol SV08 MAX 0.4 nozzle`. A name that is not exactly the name of one of
  your printers in Orca Slicer hides the Slicer presets there. For a printer you saved under your own name, for
  example: `"compatible_printers": {"0.4": "My SV08 MAX 0.4"}`.

Then run `sudo spoolwarden presets build` (or wait for the next sync).

Instead of editing the file you can use the command, which also works when the Hub keeps its data in PostgreSQL
(there the file's values of these settings are not read, and Checks names them):

```
sudo spoolwarden config set presets_orca on
sudo spoolwarden config set presets_orca_nozzles '["0.4", "0.6", "0.8"]'
sudo spoolwarden config set slicer_printers --file printers.json
sudo spoolwarden config get slicer_printers
```

`printers.json` holds the list alone, from `[` to `]`.

- Names look like `<brand> <line> @<printer> <nozzle>`, for example `SUNLU PLA+ 2.0 @SV08 MAX 0.4`.
- Each line also has an **Orca Slicer parent**, the Orca system preset it starts from. The Hub picks one;
  `sudo spoolwarden presets lines` shows it and `sudo spoolwarden presets set-parent --orca <line> <parent>`
  changes it (give the parent's name without ` @System`).
- Slicer Sync finds Orca Slicer on the PC by itself (its folder in `%APPDATA%\OrcaSlicer`). It sends
  the Orca Slicer presets to the Hub along with the Bambu Studio ones and installs the Orca Slicer presets the Hub builds. It waits
  while Orca Slicer is open, just like for Bambu Studio. A PC without Orca Slicer only gets the Bambu Studio
  ones. While the Hub makes no Orca Slicer presets (no Orca printers set up as above), Slicer Sync leaves Orca
  Slicer alone: it does not wait for it and sends nothing from it. `spoolwarden-sync status` on the PC shows the
  Orca folder it uses.
- Orca Slicer 2.5 and later keeps its Slicer presets for Bambu Lab in a packed file (`BBL.opc`). Slicer Sync 0.9.0 and later
  reads it; update an older Slicer Sync, or the Hub makes no Orca Slicer presets for your Bambu Lab printers.
- The same rules as for Bambu Studio apply: your edits in Orca Slicer are kept, and Slicer presets are deleted in Orca
  Slicer, never on disk.
- `sudo spoolwarden presets status` shows the last build (its count is the Bambu Studio ones) and the
  problems of both slicers, for example a line whose Orca parent is not in your Orca Slicer.

## PrusaSlicer and SuperSlicer

Pair the Windows or Linux PC using [Slicer Sync](#pair-your-pc). Build the corresponding preset on the Hub. Native installation is explicit, not automatic. Check the preview for local edits, deleted Slicer presets and conflicts before applying changes.

For PrusaSlicer, on the paired PC:

```bash
spoolwarden-sync exports --target prusa --plan
```

Close PrusaSlicer, then install and inspect the result:

```bash
spoolwarden-sync exports --target prusa --install
spoolwarden-sync exports --status --target prusa
```

For SuperSlicer, first set the environment variable `SPOOLWARDEN_SUPERSLICER_DATADIR` to the absolute configuration directory shown by SuperSlicer. Its `filament` directory must already exist. Preview, close SuperSlicer, then install:

```bash
spoolwarden-sync exports --target superslicer --plan
spoolwarden-sync exports --target superslicer --install
spoolwarden-sync exports --status --target superslicer
```

For download-only staging, omit `--plan` and `--install`.

To recover an interrupted installation, close the slicer and inspect the receipt:

```bash
spoolwarden-sync recover --target prusa --reconcile
```

The command says what is wrong and what `--apply` would do; with `--apply` it does that, and it never changes a preset.

- A preset that was only partly written, or that you edited meanwhile, is left as it is and your other slicer presets install again. Delete an incomplete file and install again.
- If you moved the slicer's preset folder, the receipt moves with it. If none of the installed slicer presets is there unchanged, or the receipt is damaged, the old receipt is renamed (`prusa.json.old-<time>`) and the next install starts an empty one; slicer presets already in the folder count as yours.
- A receipt from a newer Slicer Sync stays; update Slicer Sync.

To restore a previous managed preset, preview the recovery first (replace `PRESET` with its name):

```bash
spoolwarden-sync recover --target prusa --restore "PRESET"
```

If the preview is correct, repeat the chosen command with `--apply`. For SuperSlicer, use `--target superslicer` and the same configured data directory used for installation.

The export includes filament type, colour, diameter, density, nozzle and bed temperatures when available. Verify the installed preset in the slicer; a successful Hub build is not proof of local installation.

<a id="spec-library-updates"></a>
## Filament Catalog updates

The Filament Catalog holds published filament specs (temperatures, speeds). It is optional and is not part of the
program: Slicer presets work without it, from your inventory values and Bambu's or Orca's own starting Slicer presets. Ask for it
with `sudo spoolwarden catalog update`, or switch the **Filament Catalog** Feature on (it then also checks every day). A
copy you downloaded earlier keeps being used when Spoolwarden is upgraded.

- `sudo spoolwarden catalog status`: shows the Filament Catalog version (or that none is downloaded), the last check, and any
  entries and fields left out of it because the Hub can't read them.
- `sudo spoolwarden catalog update`: downloads the Filament Catalog, or a newer version, now.
- `sudo spoolwarden catalog rollback`: goes back to the version before the last update, and says so. The daily
  check then skips the version you left until a newer one is published; `catalog update` by hand still installs it.
  Rolling back again goes forward and clears that. To stop checks altogether, run
  `sudo spoolwarden config set library.schedule off` (or `weekly`; the default is `daily`).
- `sudo spoolwarden catalog add <file>`: adds or replaces your own entry from a JSON file.

By default the Hub downloads `library.tar.gz` from the latest release. If you change `library.url`, the
checks depend on the source.

- GitHub release downloads, including releases from a fork, require a signed `SHA256SUMS` file.
  The Hub refuses the archive if the signature is missing or invalid, or if the archive fails the checksum.
- For another `.tar.gz` mirror, the Hub verifies `SHA256SUMS` and its signature when the checksum file
  is present. If the file is absent, `catalog update` warns that the archive was not signature-checked.
- For a folder serving `index.json` and its entries, or a GitHub asset API URL, the Hub checks the hashes
  in `index.json` and reports that it did not check a signature.

Every entry is checked before use. A bad download changes nothing. A signed one with some entries or fields this version can't read yet is used without them, unless more than a quarter of its entries would go. The token below is only ever sent to api.github.com and objects.githubusercontent.com,
as for program updates. Testing against a private repository: put a GitHub token that can read it in
`/etc/filament-kit/github_token`; the `releases/latest/download` link does not accept a token for a private
repository, so find the asset's id (`gh api repos/<owner>/<repo>/releases/latest --jq '.assets[] | [.name, .id]'`)
and set `library.url` to `https://api.github.com/repos/<owner>/<repo>/releases/assets/<id>`. While that release is private, `catalog update` shows an error and the daily check
logs a warning; neither is a failure, and the Filament Catalog you already have (or none) keeps working.

Your own `catalog add` entries override the shared Filament Catalog for that line.

## Flash a device

The printer Tag Reader and Weigh Station display use ESP32-C3 boards. The Hub carries a
ready-made firmware for each, so you need no toolchain: plug the board into a USB port with a data cable (a
charge-only cable shows nothing) and write it from the Hub page or the command line.

**Tag Reader, from the Hub page.** Open the Hub page in Chrome or Edge on a desktop or laptop computer and go
to **Flash a device**.

1. Device: **Tag Reader**. Plugged into: **This computer** (the board is on the computer you sit at) or **The Hub**
   (the board is on the Hub's USB port; then pick the board if several are plugged in).
2. Type the Wi-Fi name (2.4 GHz only) and its password twice. Pick the buzzer: **Bare buzzer** for the build in the
   parts list, **Buzzer with driver board** for a buzzer on a driver board. Pick the printer the reader starts on, or
   **Choose on the reader** (the knob can change it either way). A name is optional (for example "bench"). Type the setup code
   if this computer isn't trusted.
3. Press **Connect and write** and pick the board in the browser's list (from this computer), or **Write on the Hub**
   (on the Hub).
4. Wait for "Done. The Tag Reader joined '<Wi-Fi>' and reached the Hub." It takes up to about a minute and a half.
   If it ends with a reason instead, it names what to fix: the Wi-Fi name or password, the Hub's home address it could not reach, or
   "run this again". A failed run removes the reader's token again.
5. Unplug it and power it where it lives. It starts on the printer you picked, or asks you to pick one with the knob if you chose Choose on the reader.

Writing from this computer needs Chrome or Edge on a desktop or laptop and the Hub page opened over HTTPS; phones and
other browsers can't reach USB from a page, and the page says so and disables the button. The firmware comes from the
installed Hub, never from the internet. The Tag Reader calls the Hub on your home network only, at the Hub's own
address (`https://<Hub name>.local:<port>/reader`, with the Hub's own certificate, and the Hub's home IP address when
the name does not resolve): it needs no public address and no Remote access.

**Tag Reader, from the command line.** Plug it into the Hub and run `sudo spoolwarden tag-reader flash`. It asks
the same three questions (Wi-Fi name, password twice, buzzer) and ends the same way; add `--printer <printer id>` to choose the printer the reader starts on (left out, it is chosen on the reader). To update a reader later, run it
again with the board plugged in: it keeps its settings and writes the Hub's newer firmware. A reader set up this way
refuses updates over Wi-Fi unless you gave `--ota-pubkey`; see [reader/README.md](../reader/README.md).

**Weigh Station display.** The same page: Device **Weigh Station display**, then **This computer**, **Connect and write**; afterwards plug it
into the Weigh Station computer. A display plugged straight into the Weigh Station computer needs nothing from you: the Weigh Station
writes its firmware to it by itself (see [Reader, panel and beep](#reader-panel-and-beep)).

The web app and the app can't write USB firmware; the Hub page does it.

<a id="intake-station"></a>
## Weigh Station

The Weigh Station weighs a spool and reads its NFC tag, so adding or opening a spool needs no typing. It runs as
the `station` Feature, on the Hub computer (Hub with Weigh Station) or on a second computer (Weigh Station only, see
[Setups](#install-modes)).

### Hardware

- A **DYMO M10 USB scale**. Other DYMO USB postal scales that the Weigh Station detects also work. Switch it on before you start
  the Weigh Station; a DYMO only shows up on USB while it is on, and it switches itself off after a few minutes.
- A **PN532 tag reader**: on a USB serial adapter (CH340 chip), on the button panel's I2C header (an Elechouse NFC
  Module V3 in I2C mode, firmware 11), or both. With both, the same tag seen by the two within 2 seconds counts as
  one tap; a quick second tap of the same tag on the same reader inside those 2 seconds is merged as well.
- Optional: the **button panel** (Hold and Discard buttons, lamps, an OLED, a buzzer and a speaker, on an ESP32-C3 Super Mini). How
  to build it: the [Weigh Station display guide](https://github.com/thompsonfabco/Spoolwarden-Hardware/tree/main/devices/intake-panel). What the Weigh Station does with it:
  [station/PANEL.md](../station/PANEL.md).
- Optional, with the panel: **the panel over Wi-Fi** instead of the USB cable (panel firmware 14 or later). It is off
  until you turn it on: plug the panel into the Weigh Station's computer by USB once and run
  `sudo spoolwarden weigh-station panel-wifi` (it asks for the Wi-Fi name and password); the panel then only needs
  power. `sudo spoolwarden weigh-station panel-wifi --off` goes back to the cable. What it needs, what the panel shows
  and how the link is secured: [The panel over Wi-Fi](../station/PANEL.md#the-panel-over-wi-fi). Physical panel testing remains unconfirmed ([Known limitations](known-gaps.md#hardware-and-deployment)).
- Optional: a speaker (USB or the computer's headphone socket) for the scan beep when there is no panel.
- Optional, with the panel: a **BME280** sensor for room temperature and humidity, a small speaker on the panel
  (it says things like "1042 grams. Hold yellow to save.") and a **USB webcam** that takes a picture of the spool when you press
  Hold. How to build them is in the [hardware guides](https://github.com/thompsonfabco/Spoolwarden-Hardware/tree/main/devices); the Weigh Station's side is in
  [station/PANEL.md](../station/PANEL.md). The Weigh Station installs `espeak-ng` and `ffmpeg` for
  the speech and the picture, and its user joins the `video` group to read the camera.

Build guides, wiring diagrams and enclosure files are available in the
[`Spoolwarden-Hardware`](https://github.com/thompsonfabco/Spoolwarden-Hardware) repository.
[Panel documentation](../station/PANEL.md) describes panel behavior, serial protocol and speech format. The Hub can flash an attached C3 panel with the bundled firmware.

### What the installer changes on the computer

Turning the Weigh Station on (install or **Features**) also changes these, because each one stops a Weigh Station from
working:

- **brltty is removed.** It takes CH340 USB adapters for braille displays and grabs the reader.
- **ModemManager is turned off.** It probes every new USB serial port and confuses the reader and the panel.
- **Sleep, suspend and hibernate are turned off** (masked). An idle Ubuntu desktop otherwise goes to sleep and
  the Weigh Station stops answering.
- **Audio outputs are unmuted** at 80% and saved, so the scan beep can be heard.
- A **udev rule** (`/etc/udev/rules.d/99-zz-filament-kit-station.rules`) lets the Weigh Station read the DYMO scale
  without running as root.

Turning the Weigh Station off again, or switching to another Setup, leaves these changes as they are. To undo them by
hand: `sudo systemctl unmask sleep.target suspend.target hibernate.target hybrid-sleep.target`,
`sudo systemctl enable --now ModemManager`, and `sudo apt-get install brltty`. Uninstalling removes the udev rule.

### Reader, panel and beep

- An older ESP8266 panel and the reader both use CH340 USB adapters, which have no serial numbers, so their
  `ttyUSB` numbers can swap between boots. A C3 panel is native USB: it shows up as a `ttyACM` port with USB
  vendor `303a`. The Weigh Station finds the panel by asking each port who it is, and the reader gets a `ttyUSB` port
  the panel isn't on (`NFC_DEVICE=auto`). With no panel, the reader gets the first USB serial port.
- A scan beeps on the panel's buzzer, or, without a panel, through a USB speaker or the headphone socket
  (`STATION_BEEP`).
- **The speaking voice** is chosen and adjusted under [Voice settings](#voice-settings).
- With the panel, Hold and Discard also speak (`"speech"`), and Hold takes a picture with the webcam
  (`"camera"`). `curl -k https://127.0.0.1:5003/state` then shows `"air"` (the BME280 reading) and `"photo"`, and the
  picture itself is at `/photo`. The Weigh Station only answers GET requests, and only the addresses it allows.
- These settings are in `/etc/filament-kit/config.json` under `"station"`: `"nfc_device"` (`"auto"`, or a
  device such as `"tty:USB0:pn532"`), `"beep"` (`true` or `false`), `"beep_device"` (empty for automatic, or
  an ALSA device such as `"plughw:1,0"`), `"speech"` (`true` or `false`) and `"camera"` (`"auto"` for the first
  USB camera, a device such as `"/dev/video0"`, or `"off"`), `"panel_flash"` (`true` or `false`, see the
  next point), `"panel_swap"` (`true` or `false`, see the point after that) and `"speaker_volume"` (0 to 100,
  default 50: how loud the C3 panel speaks; environment `STATION_SPEAKER_VOLUME`). After a change, run `sudo spoolwarden features apply`.
  `"speech"` and `"speaker_volume"` are only where **Speak** and **Volume** in [Voice settings](#voice-settings) start.
- **Panel firmware updates itself.** The Weigh Station carries the display's firmware. When it finds a panel running
  another version, it writes the bundled one to it over USB (once per version) and then uses it. If that does
  not work, the panel keeps running as it is. Set `"panel_flash": false` to never touch the panel's firmware.
  `curl -k https://127.0.0.1:5003/state` shows the panel's version as `"panel_version"`. A panel on older ESP8266
  firmware (9 or earlier) is used as it is and never reflashed.
- **A blank display board.** A new ESP32-C3 has no firmware for the Weigh Station to find. Plug it in and run
  `sudo spoolwarden weigh-station flash-display`: it stops the Weigh Station, lists the C3 ports that give no answer, asks before
  flashing each one, checks the display answers afterwards and restarts the Weigh Station.
- **Buttons and lamps the other way round (v0.4.0).** If your panel's yellow and red buttons and lamps are wired the
  opposite way to the C3 pin table in the [Weigh Station display hardware guide](https://github.com/thompsonfabco/Spoolwarden-Hardware/tree/main/devices/intake-panel) (the button you press for yellow acts as red, and the lamps are
  swapped too), set `"panel_swap": true` under `"station"` in `/etc/filament-kit/config.json`, then run
  `sudo spoolwarden features apply`. The default is `false`. This needs firmware 9 or later. A C3 panel already runs
  firmware 10 or later. An ESP8266 panel on older firmware has to be reflashed by hand, because the Weigh Station never reflashes
  it; until then yellow can't do a long press, so it can't save.

### Voice settings

The Weigh Station says what it is doing, for example "1042 grams. Hold yellow to save." Six controls shape how:

| Control | What it does | Range | Starts at |
| --- | --- | --- | --- |
| **Speak** | Switches speaking on or off. Off, it says nothing (the beeps stay). | on or off | the `"speech"` setting, on |
| **Voice** | **Piper, many speakers** (`en_US-libritts_r-medium`), **Piper, one clear speaker** (`en_US-ljspeech-medium`) or **espeak-ng, robotic, no download**. | the three | Piper, many speakers |
| **Speaker** | Which of the many voices of **Piper, many speakers** speaks. The other two voices have none, so no Speaker control. | 0 to 903 (904 speakers) | 0 |
| **Speed** | How fast it speaks, in percent. | 50 to 200, multiples of 10 | 100 |
| **Volume** | How loud the C3 panel's speaker is. It does not reach an older ESP8266 panel, or speech through the computer's audio output. | 0 to 100 | the `"speaker_volume"` setting, 50 |
| **Test** | Says "This is the Weigh Station. P L A, 812 grams." with the values on the screen, saved or not. It saves nothing. | | |

Each of Speak, Speaker, Speed and Volume applies the moment you change it (a slider when you let go of it) and the Weigh
Station keeps it without restarting; there is no Save. A Weigh Station that does not answer does not stop the save: it
gets the values when it next starts. Changing the **Voice** restarts the Weigh Station. **Test** is refused while the
Weigh Station is in the middle of a spool (**The Weigh Station is in use. Try again when it is idle.**), when speaking is
off (**Speaking is switched off.**) and when it does not answer (**The Weigh Station did not answer.**); when it works it
says **Played on the Weigh Station.**

**Where each interface can change them.**

| Interface | Where | What it changes | What it only shows |
| --- | --- | --- | --- |
| The Hub page | **Settings**, **Weigh Station voice** | all six; **Speaker** only with **Piper, many speakers** | on a Weigh Station on another computer the **Voice** row says **Chosen on the Weigh Station's own computer: spoolwarden config.** |
| A phone with the web app | **Settings**, **Weigh Station voice** | Speak, Speaker, Speed, Volume, Test | **Voice: Piper, many speakers**, with **Change the voice on the Hub page.** |
| A phone with the app (Android) | **Settings**, **Weigh Station voice** | Speak, Speaker, Speed, Volume, Test | **Voice**, with **Change the voice on the Hub page.** |
| The command line | `sudo spoolwarden config`, **Weigh Station voice**; `sudo spoolwarden weigh-station voice-test` | Voice (two choices), Speak, Speaker, Speed, Volume; Test | |

- **The Hub page** needs the setup code, or a trusted computer, for each change and for **Test**. With the Weigh
  Station off on this Hub, the group says **The Weigh Station is switched off on this machine.**
- **The web app** changes them on the home network. At the web app's public address the group is read only unless
  **Allow changes from the public address** is on (see [Security settings](security-settings.md)). With Enterprise roles on, the web app shows no voice group to a
  signed-in person who may not change stations, such as a viewer or an operator, at home or away, and to nobody at the
  public address when there is no sign-in. Neither the web app nor the app asks for a setup code. Both show the group only on a Hub
  that has a Weigh Station, and the app's controls are disabled while the phone cannot reach the Hub.
- **The command line** checks each value before it sends it and refuses one out of range, for example
  `volume must be a whole number from 0 to 100.` **Voice** there offers **Piper (natural; a 60-80 MB download)** and
  **espeak-ng (robotic; no download)**; the one clear speaker is chosen on the Hub page.
  `sudo spoolwarden weigh-station voice-test` plays the test sentence and prints `Played on the Weigh Station.` These
  commands go through the running Hub, so when it is not running they say
  `The Hub is not running, so the voice cannot be changed or tested.`
- The Voice setting is `station.voice` and `station.tts` in `/etc/filament-kit/config.json`; to set the one clear
  speaker by hand, set `station.voice` to `en_US-ljspeech-medium` and run `sudo spoolwarden features apply`. Speak,
  Speaker, Speed and Volume are kept by the Hub in a file of their own and are not settings in that file.

**The voice and its download.** The Weigh Station speaks with the Piper voice `en_US-libritts_r-medium`, downloaded when
the Weigh Station is installed (60 to 80 MB, checked against a pinned hash). If the download fails or the file does not
match, the install carries on with a warning and espeak-ng speaks. espeak-ng also speaks whenever the voice's file is
missing.
The voice is licensed **CC BY 4.0** (LibriTTS-R; credit in [THIRD-PARTY.md](../THIRD-PARTY.md#speech-voice)); the
other Piper voice, `en_US-ljspeech-medium`, is public domain.

**Materials are spelled out.** The screen shows "PLA", and the Weigh Station says "P L A". Each part of a material that is
two to five capital letters is said letter by letter, except `HIPS` and `PEEK`, which are said as words. A part with any
lower-case letter ("Silk", "Nylon") is a word, digits stay digits, `+` is said "plus", and `-` and `/` are a pause.
Examples: `PLA` is "P L A", `PA6-CF` is "P A 6, C F", `PLA+` is "P L A plus", `PLA/PETG` is "P L A, P E T G", and
`Silk PLA` is "Silk P L A". Only the material is treated this way: a maker's name in capitals such as SUNLU is said as
written, but a word of the filament's name that repeats the material (the "PLA" of "PLA Galaxy Blue", material `PLA+`) is
spelled too.

### Is it working?

- `sudo spoolwarden status` shows the Weigh Station's real pairing state, and on the Hub it shows `station answering at ...`. `station reader not seen` means no
  tag has been read yet; `station scale not seen` means the scale has sent nothing yet (switch it on and put
  something on it).
- On the Weigh Station computer: `curl -k https://127.0.0.1:5003/state` shows the last tag and weight (`-k` because the
  Weigh Station's certificate is its own; use its port if you changed it).
  `sudo journalctl -u filament-kit-station -n 30` shows what the Weigh Station is doing;
  `NFC reader ...; retrying in 5 s` means the reader is not plugged in or not found.
- The Weigh Station answers only its own computer and the Hub's address. Anything else gets no answer.
- **The Weigh Station serves HTTPS.** It makes a certificate of its own at its first start (self-signed, valid for 10
  years) and answers only over HTTPS on its port. A paired Weigh Station tells the Hub its certificate's fingerprint, its
  port and its version each time it starts. The Hub then connects over HTTPS and accepts only
  that certificate. If the Weigh Station shows another certificate, the Hub refuses it and does not go back to plain HTTP;
  `sudo spoolwarden status` then says `Weigh Station not answering at <address>`. Restart the Weigh Station
  (`sudo systemctl restart filament-kit-station`) so that it tells the Hub its new certificate, or pair it again. A Weigh
  Station that is not updated yet tells the Hub no certificate, and the Hub keeps calling it over plain HTTP as before;
  update it to get HTTPS. A Weigh Station that cannot make its certificate also serves plain HTTP as before and says why
  in `sudo journalctl -u filament-kit-station`.
- The button flow talks to the Hub with its own pairing (v0.3.0 and newer). On the Hub run
  `sudo spoolwarden pair --weigh-station`, then within 10 minutes run `sudo spoolwarden weigh-station pair` on the Weigh Station
  computer and paste the link; it checks the link with the Hub and says "expired" if you were late. On a
  Hub with Weigh Station both run on the same machine. The Weigh Station's pairing can reach only the Weigh Station part of the Hub.
  `sudo spoolwarden pair` on a Weigh Station only computer says that pairing runs on the Hub.
- **Pairing from the Weigh Station's own screen (v0.5.0).** An unpaired Weigh Station asks the Hub named in
  `station.allow` when it starts, and again when you hold yellow while it shows "Not paired". Its screen shows
  "Pair code" and six digits, and it says them. On the Hub page, open **Devices**; a Weigh Station that asks to
  pair is listed there. Tap **Pair** only if the page shows the same six digits; otherwise tap
  **Refuse**, because someone else asked. The Weigh Station saves its pairing by itself within a few seconds.
- After the panel says "Saved #N / tag not linked", holding yellow again links the tag to that spool instead of
  saving a duplicate.
- A Weigh Station on a second computer: on the **Hub**, put the Weigh Station's address in
  `/etc/filament-kit/config.json` under `"station"`, for example `"url": "http://station.local:5003"`. Once the Weigh
  Station has told the Hub its certificate, the Hub keeps the name from that address but calls the Weigh Station over
  HTTPS at the port it reported. If the
  Hub's address changes, run `sudo spoolwarden features apply` on the Weigh Station computer so it answers the new
  one.

## Recently added

Every time you add a spool, the Hub keeps a record of it: the photos of the label (when the save came
from a label read), the values you saved, the weight and the tag. From the record you can correct a wrong read
afterwards without scanning the spool again, and undo the correction.

A record is made when a save succeeds, from any place you save from: the app, the web app, the Weigh Station's
buttons or the command line. A save you typed by hand makes a record without a photo. The records live on the
Hub, are part of its backups, and a photo goes nowhere except to the Label Reader engine you set up, and only when you ask for a
revision.

**Where to find it.** On the Hub page, **Recently added**, and in the web app that the Hub itself
serves, **Recent**. Records are listed newest first, each with its first photo (tap to enlarge), the spools'
names, the time and a mark for its state: **as detected**, **revised by AI** or **edited by hand**. **Open** shows the
rest of the photos and the saved values of each spool.

**Correct a record by hand.** Change any of the values and press **Save changes**. No Label Reader is needed.

**Correct a record with a note.** Type what is wrong in the note box, for example "brand is Polymaker", and press
**Ask the Label Reader to correct it**. The Hub asks the Label Reader again with the photos, the first result and your note, and shows
the values before and after. Nothing is written until you press **Accept**. If you saved several spools in one
add, accepting applies to all of them. A cloud revision counts as one label read toward the daily limit. With the Label
Reader off on this Hub, the note box is greyed.

**What a correction does to the inventory.** A filament that other spools also use is never edited: the spools are moved to
a filament with the new values, found if one exists and created if not. A filament only this record's spools use is
edited in place. A filament left with no spools is reported, not deleted. Each spool keeps its NFC tag, its opened
state, its location and its used weight.

**Undo.** **Undo revision** takes back the newest correction that is not undone yet, one step at a time.

**How many records are kept.** The newest 20 by default. Change the number under **Settings**, **Label Reader**, **Records kept** on the Hub page, or in `sudo spoolwarden config`. 0 keeps none, and the highest is 500. The oldest
records and their photos go first. **Recently added** shows how much disk the photos use.

**On the command line.**

| Command | What it does |
|---|---|
| `sudo spoolwarden recent` (or `recent history`) | Lists the records, newest first, with their photo files on the Hub. |
| `sudo spoolwarden recent show <record>` | One record with its corrections. |
| `sudo spoolwarden recent revise <record> --note "brand is X" [--item N]` | Shows the values before and after, then asks before applying (`--yes` applies without asking). |
| `sudo spoolwarden recent edit <record> [--item N] field=value ...` | Edits by hand. |
| `sudo spoolwarden recent undo <record>` | Undoes the newest correction. |

## When a save gets no answer

Adding spools from the app, the web app or the Weigh Station's buttons happens once, also when the connection breaks or
the Hub stops in the middle. The device keeps the save until the Hub has answered it.

- **No answer.** Press **Try again**, also after closing the app, the browser or restarting the station. The same save is sent
  again and the Hub does not add the spools twice. Change nothing in between: other values are a new save.
- **"The Hub is finishing the rest".** The Hub goes on by itself, every minute and after a restart. The missing spools get the
  filament the save began with, even when you rename it or give the first spool another one meanwhile.
- **"Saved. The Hub is still writing the history".** The spools are there; the record in **Recently added** follows.
- **The tag.** While a save is unfinished no other spool can take its tag, and an undo does not give it away. When the tag left
  the reader or is on another spool, nothing is saved. Tap it again, or choose **Add without the tag** in the web app. A preview
  shows the reason and refuses nothing.
- **A save that cannot go on** is shown under **Checks** on the Hub page after three tries, with the reason. **Give up** ends
  it: the spools it made stay, nothing more is added, and its tag is free. Give up only there; `sudo spoolwarden status` shows
  the same line without the button.
- **The spools are gone.** A save whose spools were removed is not made again. Check the list, then add them as new.

What this does not cover:

- **The Claude connector** sends no id. A stop of the Hub in the middle of one add does not double spools, but asking a second
  time adds them again. Look at the list first.
- **An inventory that a plugin provides** cannot recognise a repeated save. The devices then save as before, without
  the protection.
- **A Hub with user sign-in** protects the app, the station and its own page. The public address of the `web` Feature saves as before
  there. While the Hub's data is in PostgreSQL, that address is protected too.
- **A new pairing or another sign-in** makes the Hub see another sender. A save that waited is then refused with the
  advice to check the list.
- **A browser that keeps no data** (a private window) keeps the save only while the page is open. The page says so.
- **Late activity entries.** When the activity could not be written at once, the entries for the new spools come later than a change
  you made to them meanwhile, and that change can then no longer be undone.
- **Large saves.** While the Hub writes the history of several hundred spools, another save waits some seconds for its answer.

## Bringing in another inventory

There are three ways to bring an inventory you already have into the Hub:

- **A whole Hub.** Restore the backup of the other Hub: [Backups and restore](#backups-and-restore-v050). It takes a
  Spoolwarden backup only.
- **A spool list.** Import spools or locations from a CSV file on the Hub page, or with
  `sudo spoolwarden import spools <file>`: [Importing a spool list twice](#importing-a-spool-list-twice). The import
  window has **Download a sample file** (**Spools** > the **⋯** menu > **Import from CSV**, or the same menu under
  **Settings**, **Storage locations**). The spool columns are
  `vendor,name,material,color_hex,count,net,tare,sealed,location,lot`; `vendor`, `name`, `material` and `net` must be
  there. The location columns are `name,type,limit,count,prefix,fill,materials,overflow,default_overflow,sealed`.
- **Two snapshot tools.** `tools/capture-inventory.py` saves an inventory to a file and `tools/import-inventory.py`
  makes a new inventory database from that file. They are in the program's source, not in an installed release, and
  they do not put that database into a running Hub:
  [Offline inventory migration](architecture/EXTENSIBILITY_FRAMEWORKS.md#offline-inventory-migration). From one Hub to
  another, use a backup.

## Importing a spool list twice

The Hub knows a spool list by what is in the file. It does not matter whether the import was started on the Hub page, with
`sudo spoolwarden import spools <file>` or through the API, or which browser or computer the file came from.

- **The import stopped.** Import the same file again. Only the missing spools are added.
- **The import is done.** Importing the file again adds nothing. You are told when it was last imported, how many spools it
  had and how many times it has been imported, also when some of them are used up or removed since. After an answer that did
  not arrive, this tells you whether the second import you asked for was made.
- **The inventory was replaced or put back to an earlier state** (a restore, for example). Nothing is added. You are told how
  many spools of that import are in the spool list now. If some are missing, import a file with only those.
- **You want the same spools a second time**, for example the same order again. On the page press **Add all … again**, on the
  command line add `--again`, in the API send `again=true`. If that second import stops, import the file again as usual,
  without `--again`, to add the rest.
- **The import cannot be finished** (the inventory refused a spool, or you gave the save up under **Checks**). Check the spool list, then import a file with only the missing spools.
- **A file that you changed** is another file. Its spools are added, also those the old file had. Take the rows that are already
  in the spool list out of the file first.
- **One file can add 10000 spools at most.** Split a larger one.
- **The command** `import spools` hands the file to the running Hub. When the Hub does not answer, it says so and adds nothing.
- **An import that an earlier version left unfinished** is not known after an update: importing the file again adds all its
  spools. Check the spool list first and import a file with only the missing ones.
- **After 30 days** the Hub keeps less about an import. It still adds nothing by itself, but it may no longer know the day, and a
  stopped import may no longer be finished by a repeat. Check the spool list, then import a file with only the missing spools.
- **API.** Send `import_id` (any UUID) to ask for this. An import without `import_id` and without `again=true` adds the spools each
  time. After an answer that did not arrive, send the file again without `again=true`, also when it was sent with it.
- **No protection** with an inventory that a plugin provides, and in the demo.

## Tag readers and printer slots

### More tag readers

Besides the Weigh Station, the Hub can read tags from other tag readers that report the last tag they saw, for
example a Tag Reader on a printer. List them with:

```
sudo spoolwarden config set tag_sources '[{"name": "printer", "url": "https://printer-reader.local:5002/last-tag"}]'
```

Use `https://`: the readers serve HTTPS, and `sudo spoolwarden status` shows a failure for an `http://` address that is
not on the Hub itself.

Each address must answer a GET with JSON like `{"status": "ok", "nfc_id": "04A1B2C3", "read_at_unix": ...,
"age_seconds": 12}` (the station's own `/last-tag` speaks the same). The newest tap across all readers and the
Weigh Station wins. A tap from the last 5 minutes, or a spool held on the Weigh Station's display, counts as the spool you are
working on: a label read then treats that spool as opened, and the Open spool tab of the web app shows it.
A reader that does not answer is skipped for a minute.

### Printer slots for the Claude connector

The connector's `printer_slots` and `printer_set_slot` tools show and set what is loaded in a printer's AMS
slots, using the Hub's own printer connection (the `printers` Feature must be on).

<a id="claude-connector-and-phone-web-app"></a>
## Claude connector and web app

The `web` Feature runs one more service, `filament-kit-web`, on this computer only (`127.0.0.1:8101`). It gives:

- a **Claude connector** (an MCP server) at `<public address>/mcp`, so Claude can find spools, add spools,
  open a spool, check Slicer presets and printer slots (tools `find_spools`, `add_spools`, `tag_state`,
  `open_spool`, `preset_status`, `list_lines`, `find_parents`, `add_filaments_to_line`, `add_line`, `generate`,
  `printer_slots`, `printer_set_slot`);
- the **web app** at `<public address>/intake` too (the Hub always serves it at home, with no
  Feature to switch on: [Use the web app](#use-the-phone-web-app)), in any phone browser (no install): add spools by hand (or
  from label photos, with `local_intake` or `ai_intake`), open a tapped spool, and see the Slicer presets. With the `printers` Feature on it
  also has a **Printers** tab (replaces the old `/printer/` page): a printer picker, live status, the camera,
  pause / resume / stop (stop asks first), the chamber light, the filament in each AMS unit, the usage log with
  undo, and a re-map button. The camera is a picture stream on printers that have one and an HLS video on the
  rest (HLS plays in Safari on iPhone and Mac). The light button follows the printer's reported chamber light;
  the Hub switches both light nodes when a printer has two, as the old page did. Alerts to the phone
  while the web app is closed (Web Push, see [Alerts](#alerts)) are off; the Hub page (**Settings > Security**) or `sudo spoolwarden config set web.push on` turns them on, needs `pip install 'spoolwarden[push]'` and lets the
  web service reach the browsers' push services on the internet, which must be configured separately: the web service's
  systemd limits allow only your home network, so run `sudo systemctl edit filament-kit-web`, add `[Service]` and
  `IPAddressAllow=any`, save, and `sudo systemctl restart filament-kit-web`. The phone's Test button says when the
  push service cannot be reached.

The connector needs a passphrase; the web app has no sign-in: it only answers your home network. Adding
spools shows a preview first in both, as in the app.

### Turn it on

1. Pick the **public address**: the `https://` address people (and Claude) will use, ending in a path such as
   `/filament`, for example `https://filament.example.com/filament`. It must start with `https://`, also when
   web access is only used at home: the connector's sign-in only works over https. The web service itself only
   listens on this computer, so something has to carry that address to it: the Hub's [Remote access](#remote-access)
   Feature, or a web server of your own that passes the path on to `http://127.0.0.1:8101`.
2. Save it:

   ```
   sudo spoolwarden config set web.public_url https://filament.example.com/filament
   ```

3. Set the passphrase (at least 12 characters; you type it twice and each character shows as a `*`):

   ```
   sudo spoolwarden web passphrase
   ```

4. Turn the Feature on and check it:

   ```
   sudo spoolwarden features on web
   sudo spoolwarden web status
   ```

   `web status` shows the public address, the connector and web app addresses, whether the passphrase is set,
   whether the service answers, and how many connectors are signed in. No line should start with
   `FAIL`. (At a terminal, `features on web` asks for `web.public_url` if it is not set; without a terminal it stops
   with an error. The Features checklist (`sudo spoolwarden features menu`) asks for it too, so steps 2 and 4 can be done
   there in one go.)

### Add the connector in Claude

In claude.ai, add a custom connector with the address `<public address>/mcp`. Claude then opens a sign-in page:
type the passphrase there. Claude stays signed in after that; changing the passphrase later does not sign it out.

<a id="use-the-phone-web-app"></a>
### Use the web app

The Hub serves the web app itself, whatever Features are on: open
`https://<server name>.local/intake` (`:8710` after the name on a Hub that kept that port) on the phone while it is on the home network (the Hub page's
**Devices** section shows the address and a QR code), accept Safari's warning about the Hub's own certificate once,
and add the page to the home screen if you like. With the `web` Feature on, `<public address>/intake` serves the
same app as well, with your certificate (step by step: [Use the web app on an iPhone](install-iphone-web-app.md)).
On a Hub without user sign-in this service does not add or open spools itself: it asks the Hub, which reads the tag and
[saves once](#when-a-save-gets-no-answer). When the Hub does not answer, the page says so and keeps your entry.
There is no sign-in: anyone on your home network can use it (as with the app's pairing, the home network is
the gate). Since it is part of the Hub, it is always on: anyone on the home network who opens it can add and edit
spools, read labels (within the daily cap, with `ai_intake`) and, with the `printers` Feature, use its Printers tab.
The Hub page's Printers section links that tab (**Open the live printer view**), for loading spools, the camera and
the printer controls from a computer.
The Printers tab's **Manage printers** section adds a printer the Hub has seen on the network (with its Access Code)
or a Klipper printer, and renames, readdresses, re-keys, unpins or forgets one, as the Hub page's Printers section does.
It asks for the Access Code again before trusting a new certificate (and for a new address when none is pinned yet),
and for a Klipper printer's API key when it moves, so the Hub never sends a stored secret to a host it can't vouch
for. At the `web` Feature's public address these changes are off unless **Allow changes from the public
address** is on (Hub page: Settings, Security); there the section only lists the printers.
It answers by the Hub's own names, as the Hub page does. Alerts to the phone while the web app is closed come only through the `web`
Feature's address. In Devices it shows as the built-in device ("This Hub's own pairing"):
it is how the page reaches the Hub and pairs again whenever the Hub starts.

### What only works at home

The sign-in pages (`/authorize`, `/login`) and the whole web app answer only addresses from your home
network. Elsewhere they say that they only work on the home network. Claude's servers reach the connector itself
(`/mcp` and the token exchange) from the internet, so sign Claude in from home once. The home network is the
`192.168.0.0/16` and `10.0.0.0/8` by default (not `172.16.0.0/12`, where Docker's bridges live); set your own
on the Hub page under **Settings > Security > Home network ranges**, or with `sudo spoolwarden config`, **Security**
(each entry a network; a bad one is refused). Five wrong passphrases
lock the connector's sign-in for 10 minutes; the number, whether the passphrase is asked at all and how long a
connector stays allowed are under **Settings > Security** ([Security settings](security-settings.md#connector-sign-in)).

### The home network ranges (web.lan)

The ranges above are IPv4. A phone or computer that reaches the web address over IPv6 is refused with
`This device reached the server over IPv6` until you add your home network's IPv6 prefix. (The Hub page is IPv4 only.) To do it:

1. On the Hub, find your prefix: `ip -6 addr show scope global`. A line such as
   `inet6 2001:db8:1234:5678::abcd/64` has the prefix `2001:db8:1234:5678::/64`: the first four groups of the address,
   then `::/64`. (`2001:db8` is the range reserved for examples; yours comes from your provider and can change.)
2. On the Hub page, open **Settings > Security > Home network ranges** and set the list, separated by spaces. Your list
   replaces the default, so keep the IPv4 ranges you want in it:

   ```
   192.168.0.0/16 10.0.0.0/8 2001:db8:1234:5678::/64
   ```

3. Save. An entry that is not a network is refused.

At a Terminal on the Hub the same is `sudo spoolwarden config set web.lan "192.168.0.0/16 10.0.0.0/8"`.

## Remote access

The `remote` Feature puts web access on a public `https://` name, with a free certificate from Let's Encrypt.
It installs nginx and certbot. It **never changes your firewall or router**: it prints the rules, and you set
them up yourself.

Remote access uses port 443 on this computer, so it cannot run beside a Hub that holds 443 (a new install where 443 was
free). Switching it on then stops with `Remote access needs port 443, and the Hub is using it`, before anything is
changed. A Hub installed with Remote access chosen takes 8710 instead, and so does a Hub that kept 8710.

1. Do [Claude connector and web app](#claude-connector-and-phone-web-app) first (`web.public_url` set).
   Its host name is the public name; you can also set it with `sudo spoolwarden config set remote.hostname filament.example.com`,
   which must then be the same name. Optional: `remote.email` (certbot's expiry mails) and
   `remote.acme_window`, see the port 80 note below, each set the same way.
2. Make the name point to your home's public address (DNS), and to this computer at home.
3. Turn it on:

   ```
   sudo spoolwarden features on remote
   ```

   That sets up nginx with a router on port 443 (`/etc/nginx/conf.d/filament-kit-router.conf`), a route from
   the public path (for example `/filament`) to the web service, and a temporary self-signed certificate, so
   nginx starts before the real one exists. Other routes can share the same name:
   `sudo /usr/local/sbin/mcp-route ls`, `add <name> <port>` and `rm <name>`.
4. Print the rules you need and set them up on your firewall and router:

   ```
   sudo spoolwarden remote firewall
   ```

   It lists port 443 from Claude's address range and your home network, port 80 for certbot, and an optional
   nginx hardening file.
5. Get the certificate, with port 80 reaching this computer:

   ```
   sudo spoolwarden remote get-certificate
   ```

   nginx stops while certbot runs and starts again afterwards. From then on certbot renews the certificate by
   itself.

**Port 80.** certbot needs port 80 from the internet to this computer whenever it issues or renews (it answers
the check itself). If you only want port 80 open at a set time, open it on your router for a short window each
night and set `"acme_window"` to a time inside it, for example `"03:10 America/New_York"`: certbot's renewal
timer then runs only at that time. Outside the window port 80 can stay closed.

**HTTP/2.** The router speaks HTTP/1.1 only, so its nginx settings work on Ubuntu 24.04's nginx too. Claude and
phone browsers work with that.

Turning `remote` off removes only Spoolwarden's own router file, its certbot hook and its route. nginx, certbot,
the certificate and any other routes stay. While `/etc/nginx/mcp.d` still holds routes Spoolwarden did not add, the
router file stays too, because it is what serves them; it says so, and you remove it by hand once nothing
needs those routes.

<a id="local-label-reading"></a>
## Label Reader: On this Hub

The `local_intake` Feature sends label photos to a reader running on your own network instead of the cloud reader. It is a separate service that you run
yourself (on this computer or another one, for example one with a GPU); the Hub talks to it at an address you give it.
It needs the `server` Feature (Hub service), and the Anthropic key is not needed for it. Turn it on with
`sudo spoolwarden features on label-reader-local`. You can have it on beside `ai_intake`, and the two work together.

**Install the reader on this computer.** The reader itself is the `spoolwarden-vision` program, downloaded from its
own public release. Run `sudo spoolwarden local-intake install`: it shows the latest signed release with its
download size, disk space and time for each tier, asks, installs it (the service `spoolwarden-vision`, in
`/opt/spoolwarden-vision`, its own settings in `/var/lib/spoolwarden-vision/`), switches `local_intake` on and points
the Hub at it. `--tier auto|cpu|gpu` picks the tier (the default is the **Local reader tier** setting),
`--version X.Y.Z` names a version (the only way back to an older one) and `--yes` skips the question.
`sudo spoolwarden local-intake plan` only shows what the latest release needs. On the Hub page, **Settings**, **Label Reader**, **On this Hub**: **Check what an install needs**, then **Install <version> (<tier> tier)**; once it is installed the
same place offers **Check for an upgrade** and **Remove**. `sudo spoolwarden local-intake remove` runs the reader's
own uninstaller and switches `local_intake` off; its settings are kept.

**A reader on another computer.** It needs no install here: switch `local_intake` on under **Features** and set the
**Address** (see below).

**What the reader gets.** The photos, and a trimmed list of your filaments (names, materials and colours, no
comments, prices, spool data or order history). If the reader asks for a token, set it on the Hub
page under **Settings**, **Label Reader**, or run `sudo spoolwarden local-intake token` (it asks with nothing
shown; `--remove` clears it). The token is kept in `/etc/filament-kit/local_intake_token`, and the Hub sends it only
with a read or a revision.

**Which engine reads first.** The setting **Engine order** has four choices:

| Choice | What happens |
|---|---|
| Automatic: On this Hub first, Cloud when it is unsure or fails (the default) | The local reader answers. If it is unsure or fails, Claude reads the photos, when the `ai_intake` Feature is on. |
| Cloud, then On this Hub | Claude reads; the local reader takes over if Claude fails. |
| On this Hub only | Only the local reader reads. If it is down, you get a plain error and the photos are kept. |
| Cloud only | The local reader is not used. |

An engine whose Feature is off is skipped. The local reader is **unsure** when any spool comes back below 78 % sure,
with no confidence, with the brand "Unknown", or with nothing read. When Claude is not on, or its daily limit is
used up, an unsure local answer is still shown, with a note. Only Claude's reads count against **Reads per
day**; local reads are free.

**Where to set it.** On the Hub page, **Settings**, **Label Reader**:

- **Engine order**: the order above (shown when both Features are on).
- **Address**: where the reader answers (the default is `http://127.0.0.1:7915`; any host name or address
  on your network). **Save Label Reader** keeps it; **Test** asks the reader how it is: its version, its API, which tiers are usable
  and whether it can revise readings.
- **Tier**: **Auto** (the CPU first, then the GPU when unsure), **CPU only** or **GPU only**.

**A reader on another computer: `http://` and `https://`.** The Hub accepts an `http://` address of a reader on another
computer, saves it and uses it, as it does one on this computer (`127.0.0.1`). For an `https://` address the Hub notes the
reader's certificate (its SHA-256 fingerprint) the first time it reaches the reader, and from then on accepts only that
certificate from that address: if the reader shows another one, the Hub sends nothing and the read fails with `The Label
Reader at <address> presents a different certificate than the one the Hub trusts.`

At a terminal, `sudo spoolwarden config`, under **Label Reader**, asks the same three things.
`sudo spoolwarden label-reader status` shows whether the reader answers, its tiers, why it is degraded if it is, and the
last read. `sudo spoolwarden label-reader test <photo>... --engine local` sends photos to the local reader only, as a trial: nothing is
saved and no daily read is used. `sudo spoolwarden status` and the Hub page's Overview show the reader's health and the
order.

**Recognition results.** The web app's result screen says which reader answered, its tier, how sure it is, the colour
name and family, and the fields it was least sure of. In Recently added, **Ask the Label Reader to correct it** follows the
same setting: the local reader revises the record for free; a reader that cannot revise gives way to Claude when Claude
is on; a record with no photo goes to Claude only. Only a Claude revision counts toward the daily limit.

**Order history.** The `orders` Feature works with either Label Reader Feature on. The order history is used only in Claude's
reads; the local reader never gets it.

**Share corrections.** When switched on under **Settings**, **Label Reader** on the Hub page (or `sudo spoolwarden local-intake share-corrections on`), each manual change you save to a reading waits on this Hub with its downsized photos (camera metadata removed) until you press **Send now** in **Settings**, **Label Reader** or run `sudo spoolwarden label-reader corrections send`. You can inspect or remove waiting items before sending (`Remove`, `sudo spoolwarden label-reader corrections list`, `sudo spoolwarden label-reader corrections remove <id>...`). The list shows all that is sent: the values, your note, and the photos as they wait (the command gives their number). The page sends at most 500 corrections at once; the command has no such limit. While one of them cannot be shown, nothing can be sent. Only the corrections and photos in the list you looked at are sent. If one of them changed in the meantime, nothing is sent and you look again; corrections added later stay waiting. While **Share corrections** is off, nothing can be sent. The Hub and the Label Reader must both be up to date for sending: with an older one, sending is refused.

A backup holds the reader's settings and token with the rest of `/etc/filament-kit`.

## Order history

The `orders` Feature gives label reading your shop order history, so the AI can tell the brand, the seller and
the price of a spool when the label does not show them. You need a file with your orders, kept up to date by a
tool of yours, in this shape:

```
{"items": [{"order": "112-...", "date": "2026-10-01", "asin": "B0...", "title": "SUNLU PLA+ 1kg ...",
            "qty": 2, "unit_price": 19.99, "seller": "SUNLU"}]}
```

The Feature needs a Label Reader, `ai_intake` or `local_intake`, so turn one on first (the order history is used by Claude's reads only). Then turn `orders` on; at a terminal it asks for the path to
the file (change it later with `sudo spoolwarden config set orders.file <path>`, which, like the Hub page, takes
only an existing `.json` file in the Hub's state folder, `/var/lib/filament-kit`):

```
sudo spoolwarden features on label-reader
sudo spoolwarden features on orders
```

The Hub's user must be able to read the file (for example owner `root`, group `filament-kit`, mode 640). If it
cannot be read, labels are still read, without the orders. From v0.4.0 only the web service itself can read the
order list through the Hub: phones, Slicer Sync and the Weigh Station are refused.

## Troubleshooting

- Run `sudo spoolwarden status` on the Ubuntu computer. No line should start with `FAIL`; a failing line
  shows a `fix:` line.
- **Database mode record missing** (`record_missing`). Run `sudo spoolwarden datastore verify` on the Hub.
  Fix any reported settings or permissions problem, then restart the Hub or run `sudo spoolwarden modules apply`.
  Run `sudo spoolwarden status` again. If the database mode still fails, follow the
  [database recovery instructions](enterprise.md#how-do-i-check-database-readiness). Never create the record by hand.
- Slicer presets don't appear in Bambu Studio: close Bambu Studio (Slicer Sync waits while it is open), then wait up to
  10 minutes. On the PC, run `spoolwarden-sync status` to see the Hub, the Bambu Studio folder in use and
  the last run. If it shows `Waiting: for Bambu Studio to close`, that is why. Also check you are looking at the right
  Bambu Studio: stable and Beta each have their own folder, and the other folder only gets new Slicer presets and the updates
  described under [Stable and Beta Bambu Studio](#stable-and-beta-bambu-studio-v040).
- The Slicer Sync log is `%LOCALAPPDATA%\filament-kit-sync\sync.log`. Backups of your Bambu Studio filament folder,
  made before each install (the 5 newest are kept), are in `%LOCALAPPDATA%\filament-kit-sync\backups`.
- "Other PC" errors: another PC already syncs with this Hub. Remove it with `sudo spoolwarden devices forget <device>`.
- `sudo spoolwarden presets build` says Slicer Sync hasn't run yet (this is a message, not an error): do [Pair your PC](#pair-your-pc).

## Update

Spoolwarden was called filament-kit; the old command remains a compatibility alias for `spoolwarden`.

`sudo spoolwarden update` downloads the newest release, checks its signature and hash as get.sh does, stops
Spoolwarden, installs it (from 0.8.2 it asks once first) and starts it again. It keeps your spools, settings, key and paired phones, and the
version it replaced: `sudo spoolwarden update --rollback` goes back to that one. `sudo spoolwarden update --check`
only says whether there is a newer release. It does nothing while a printer is mapping slots or loading a spool.

**Before you update from 0.8.2:**

- With your own PostgreSQL server of version 17 or 18 and the Hub on Ubuntu 24.04, first install `postgresql-client-17` or `postgresql-client-18` on the Hub computer, from the PostgreSQL project's own package source. Without it neither the backup nor the update goes through.
- First run `sudo spoolwarden backup create`: without a checked backup from the last 24 hours the update is refused (the nightly one counts). With Enterprise on, a backup needs a backup password: set it first with `sudo spoolwarden backup password`.
- Switch your printers on. While a set-up printer is off, both the button on the Hub page and `sudo spoolwarden update` refuse ("A configured printer is active or has unknown job status" or "Active managed work prevents updating") without naming it. For a printer that is gone, run `sudo spoolwarden printer forget <printer>`. A Klipper printer saved while the Klipper Feature is off counts too: switch the Feature on and forget it.
- If the page says only that the update failed, press **Show the whole log** for the reason.
- You can instead install by hand (unpack the release and run `sudo ./install.sh`), but then `sudo spoolwarden update --rollback` does not bring 0.8.2 back: it finds no version, or an older one. Do not use it; make a backup and copy it off the Hub first.

**After an Ubuntu upgrade** (for example 24.04 to 26.04) the Hub does not start until you run the installer once more, **without options**: `curl -fsSLO https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh` (or `sudo ./install.sh` in the unpacked folder). It keeps your Features and data. Do not repeat `--mode`, `--modules`, `--set` or `--restore` from the first install. Make a backup before the upgrade. With Enterprise, see also [PostgreSQL major versions](enterprise.md#7-upgrades-and-rollbacks).

**Going back.** Before an update, run `sudo spoolwarden backup create` and copy the backup off the Hub computer (with
Enterprise on, also `sudo spoolwarden enterprise key-export --out FILE`; a backup then needs a backup password, set with
`sudo spoolwarden backup password`, and without it no backup is made, the nightly one neither). `update --rollback` refuses, changing nothing,
and most refusals have a cure:

- no checked backup from the last 24 hours: run `sudo spoolwarden backup create`, then roll back again;
- a printer that is neither Bambu nor Klipper is registered: remove it, and add it again after you update;
- a rule with `hub.send_alert` is saved: remove such rules;
- a printer is mapping or loading, or print work is running: wait until it has ended;
- a printer is switched off or not connected, so the Hub cannot see whether it prints: switch it on, or remove it
  and add it again afterwards;
- the disk is too full: free space (`df -h`).

Only when no cure helps (for example, no earlier version is kept), install the older release afresh with the backup made
before the update, on another computer or after `sudo spoolwarden uninstall --purge`: in its unpacked folder run
`sudo ./install.sh --mode hub`, answer its questions, then `sudo spoolwarden restore BACKUP` and type `restore`. Do not
use `install.sh --restore` with 0.8.2: it stops with "Could not stop the native inventory service". What was done since
the update is lost. A Hub whose PostgreSQL data the older
release cannot read does not go back. With Enterprise on, the command also refuses when the older release needs a
PostgreSQL package that is neither installed nor offered by this Ubuntu; its message names the package source of the
PostgreSQL project. Going back that way has not been tried. The release notes of each version say what else to watch.
If an update fails, the previous version is put back and the daily timer does not try the failed version again until
a newer release appears; `sudo spoolwarden update` by hand tries it again. While a Hub that keeps its data in
PostgreSQL is in recovery or its database conversion is running, updates are refused.

Before anything is stopped, an update or a rollback also checks that it can work. A refusal ends with "nothing was
changed": the Hub keeps running, and the daily timer tries the same release again at its next turn.

| Refused because | What to do |
|---|---|
| A package is not offered by the package index (the message names it) | If you use a package mirror or a proxy (`pip` settings), complete or fix it, then update again |
| The package index does not answer | Check the Hub's network and name resolution (and the proxy, if you use one), then update again |
| Not enough free space for the new program (free and needed MB, and the folder) | Free space on that disk, for example old files or backups you no longer need (`df -h`) |
| Not enough free space for the database migration (free and needed MB) | Free space on the disk that holds the database, then update again |

The database's free space is checked only when the release changes the database and the database is on the Hub. If it
cannot be read (a database on another machine), one line says so and the update goes on. When you run `install.sh`
yourself over an installed Hub, the packages and the program's space are checked the same way.

A Hub that still runs Spoolman is moved to the built-in inventory by an update you start yourself:
[Update a Hub that still runs Spoolman (0.8.0)](update-from-spoolman.md). The way back to Spoolman afterwards is manual:
[Going back to Spoolman after a migration (0.8.x)](going-back-to-spoolman.md).

Automatic updates: `sudo spoolwarden features on updates` (off by default) checks once a day and installs a
new release on its own; it never reinstalls a version you rolled back from. For a weekly check, choose it under
**Settings > Security** on the Hub page, or run `sudo spoolwarden config set updates.schedule weekly`. For a private repository, put a GitHub
token in a file only root can read and run `sudo spoolwarden config set updates.token_file /etc/filament-kit/github_token`.

### Updating Slicer Sync

Update the Hub first, then install the matching Slicer Sync release on each paired PC. Close the slicer before applying preset updates. See [Stable and Beta Bambu Studio](#stable-and-beta-bambu-studio-v040) for handling differing Slicer presets and previewing changes.

To update by hand, make a backup with `sudo spoolwarden backup create` and copy it off the Hub first: after an install by hand `sudo spoolwarden update --rollback`
does not bring the version you replaced back (it finds no version, or an older one), so do not use it. Then download the newer `spoolwarden-<version>.tar.gz`, unpack it and run `sudo ./install.sh` again.

For upgrades or rollbacks involving v0.2.x–v0.4.x, consult the [historical upgrade instructions](https://github.com/thompsonfabco/Spoolwarden/blob/2392e97508aa3bb8c55630b1b69e729e003bd3cd/docs/user-guide.md#update). Those procedures are not instructions for a current installation.

## Uninstall

```
sudo spoolwarden uninstall
```

This runs the uninstaller of the release copy Spoolwarden kept. With no kept copy it says where to download the release
file, and you run `sudo ./uninstall.sh` from the unpacked folder.

This removes the programs (the Weigh Station too, with its user and udev rule) but
**keeps** your spools, settings and backups, so a later install picks up where you left off, in the same Setup.
The Weigh Station's computer changes (brltty, ModemManager, sleep, audio) stay; see
[What the installer changes on the computer](#what-the-installer-changes-on-the-computer) to undo them. With
[Remote access](#remote-access) on, it also removes Spoolwarden's router file, its route and its certbot hook; nginx,
certbot, the certificate and any other routes stay (remove them with `apt` if nothing else uses them). The
router file stays while other routes in `/etc/nginx/mcp.d` need it (it says so). To delete everything, including
all spool data and backups:

```
sudo spoolwarden uninstall --purge
```

It asks you to type `purge` to confirm. On a Hub that keeps its data in PostgreSQL, the purge removes nothing until you
name a way back: see [Proof before a purge](enterprise.md#proof-before-a-purge). `--purge` also removes the certbot timer drop-in
`/etc/systemd/system/certbot.timer.d/acme-window.conf` (the `remote.acme_window` setting).
