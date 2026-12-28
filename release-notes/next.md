# Next release

Draft notes. See [0.8.2](v0.8.2.md) for the current release. Update the Hub with `sudo spoolwarden update`, then update the Label Reader, Slicer Sync and the Android app.

## What needs your action

- **If your Hub runs 0.8.0 or 0.8.1, update it to 0.8.2 first**, then to 0.9.0: `curl -fsSL https://github.com/thompsonfabco/Spoolwarden/releases/download/v0.8.2/get.sh | sudo bash -s -- --version 0.8.2`
- **If your Hub runs a build from unstable (version 0.8.90):** do not run `get.sh` on it before 0.9.0 is out, because it fetches the published 0.8.2. To install it again, run `sudo ./install.sh` in the folder the build was unpacked in. If the published `get.sh` was run anyway, the Hub shows an empty inventory, but your data is still in its database: run `sudo spoolwarden uninstall` (without `--purge`), then `sudo ./install.sh` in that folder. What you entered under 0.8.2 is not in it.
- **Before you update from 0.8.2:**
  - With your own PostgreSQL server of version 17 or 18 and the Hub on Ubuntu 24.04, first install `postgresql-client-17` or `postgresql-client-18` on the Hub computer, from the PostgreSQL project's own package source. Without it neither the backup nor the update goes through.
  - First run `sudo spoolwarden backup create`: without a checked backup from the last 24 hours the update is refused (the nightly one counts). With Enterprise on, a backup needs a backup password: set it first with `sudo spoolwarden backup password`.
  - Switch your printers on. While a set-up printer is off, both the button on the Hub page and `sudo spoolwarden update` refuse ("A configured printer is active or has unknown job status" or "Active managed work prevents updating") without naming it. For a printer that is gone, run `sudo spoolwarden printer forget <printer>`. A Klipper printer saved while the Klipper Feature is off counts too: switch the Feature on and forget it.
  - If the page says only that the update failed, press **Show the whole log** for the reason.
  - You can instead install by hand (unpack the release and run `sudo ./install.sh`), but then `sudo spoolwarden update --rollback` does not bring 0.8.2 back: it finds no version, or an older one. Do not use it; make a backup and copy it off the Hub first.
- **Update the Label Reader together with the Hub.** Label corrections are now sent only after someone has looked at the list and photos. A new Hub with an old Label Reader, or the other way round, sends nothing. A script that runs `sudo spoolwarden label-reader corrections send` needs `--reviewed CODE`, with the code that `sudo spoolwarden label-reader corrections list` shows for that list.
- **Answer the questions about filament use.** The Hub takes each print's filament off once. When it cannot tell whether that happened, or whether a printer reported an old print again or printed it a second time, the entry waits for you to choose **Taken off** or **Not taken off** (**Printers**, live view, **Filament used**, or the web app).
- **A tag reader admitted only by its address now just looks up tags.** After the update a reader that changed spools is refused (403). Checks names the addresses. A registered Klipper printer at the same address keeps its rights, and `sudo spoolwarden config set inventory_reader_only off` lets these readers change spools again.
- **The administrator address list also applies without multi-user login.** If the list is set, then while multi-user login is off the phone page on the Hub and older pairings with full rights are refused from addresses that are not on it. `sudo spoolwarden enterprise clear-allowlist` clears the list.
- **Update Slicer Sync on each PC, then install the PrusaSlicer and SuperSlicer presets again.** With presets that 0.8.2 installed, these slicers print the first layer at their own 200 °C on a cold bed. After the Hub, update Slicer Sync, close the slicer and run `spoolwarden-sync exports --target prusa --install` (or `--target superslicer`). A preset you changed in the slicer is not replaced: set its two first-layer temperatures yourself.
- **Klipper printers: on an idle printer, Moonraker is no longer restarted without Klipper.** Where the Hub or the printer add-on restarts Moonraker on an idle printer (for example when a printer is moved to this Hub), it restarts Klipper first, so the printer has to home again. After any other restart of Moonraker (v0.10.0 and v0.11.0), also after an update, restart Klipper (`RESTART` in the console) when no print is running and before you choose another spool; otherwise that spool is charged for all filament fed since Klipper started.
- **An old label that carries only a spool number, of a number an earlier spool had, opens nothing now.** Find the spool in your hand under **Spools** and print it a new label.
- **The old importers stay until 0.10.0.** 0.8.0 said they would be removed in 0.9.0: `sudo spoolwarden inventory import --from-url` and `--from-file` still work in this release.
- **Emergency override files no longer work.** `break-glass.xml` and `setup_code_fallback` change no sign-in or network rule, and Checks names a leftover file that would have. `enterprise disable-login` is refused. To get back in, use `sudo spoolwarden enterprise reset-password <username>` or `sudo spoolwarden enterprise create-admin <username>` at the Hub.
- **A Hub that had Enterprise set up and loses its settings answers 503** instead of opening without sign-in, also when Enterprise was turned off again. The message says what to do; `sudo spoolwarden enterprise policy repair` writes a new policy when the stored one is damaged.
- **The Hub's check of its own HTTPS address ignores proxies.** It connects directly and follows no redirect. A setup that reached the Hub's own address through a proxy needs a direct path.
- **A purge of a Hub on PostgreSQL needs proof of a way back.** `sudo spoolwarden uninstall --purge` removes nothing until you name a current encrypted backup or export: see [Proof before a purge](../docs/enterprise.md#proof-before-a-purge).
- **PC Sync: let a change of the Bambu Studio folder finish before going back to 0.8.2.** If PC Sync says the change is unfinished, run it once more. 0.8.2 does not know an unfinished change.
- **For people on unstable builds only: a Hub held with Enterprise off is updated with the installer.** Unstable builds of 23 to 25 December could hold such a Hub ("a database restore may be unfinished") although nothing was wrong with it. Run `get.sh` or `install.sh` of this release: it ends the hold. `spoolwarden update` and the update page keep refusing, and `spoolwarden datastore verify` only repeats itself there. No stable release has this fault.
- **A spool number that was used before, on a renamed printer.** If the spool's place still has the printer's name from before a rename made under 0.8.2 (also in a restored 0.8.2 backup), the printer's usage of it is refused: set the spool's place again.

## New

- One option, **Allow changes from the public address**, now covers printers, alerts and voice in the web app. It is off
  by default. If you had allowed printer changes, it reads **On for printers only** until you agree to the rest (on the
  Hub page under Security, or with `spoolwarden config`). `config set web.printer_changes` still works for one release
  and now means printers only.
- **You can move all of an Enterprise Hub's data to PostgreSQL** with `sudo spoolwarden datastore migrate`. Nothing moves unless you run it, with one exception: a Linux Hub installed with Enterprise from the start (`--modules server,enterprise`) starts on PostgreSQL, and there is no way back to files on that Hub. A Hub that has run without Enterprise uses split storage until you convert it. **A move cannot be undone, and there is no way back to 0.8.2.** The Hub runs on Ubuntu; there is no Hub for Windows. Only the built-in inventory is converted. Read [Moving all Hub data to PostgreSQL](../docs/enterprise.md#moving-all-hub-data-to-postgresql) first: it lists the preparation, including a backup password and a checked backup. A moved Hub always asks people to sign in.
- **Backup and restore of a moved Hub.** `sudo spoolwarden restore` brings back its backup, on the same machine or a new one. You need the backup password and the master key: save the key off the Hub with `sudo spoolwarden enterprise key-export --out FILE`. On a new machine use `install.sh --restore` and do not turn Enterprise on first. See [Restore a Hub on PostgreSQL](../docs/enterprise.md#restore-a-hub-on-postgresql).
- **Remote PostgreSQL.** A moved Hub can use an organisation's own server. A backup is restored there with the database administrator, not with the `restore` command: see [the remote procedure](../docs/enterprise.md#restore-into-a-database-on-a-remote-postgresql-server).
- **A way out as files.** `sudo spoolwarden datastore export-legacy DIR` writes a moved Hub's data for an installation without PostgreSQL. Not everything goes with it, and the folder holds passwords and keys in clear: see [Exporting a PostgreSQL Hub as local files](../docs/enterprise.md#exporting-a-postgresql-hub-as-local-files).
- **Settings on a moved Hub.** Most are kept in the database, and values written into `config.json` or `config.xml` for them are not read. Use their page, their command or `sudo spoolwarden config set <key> <value>`; `spoolwarden config get <key>` shows one.
- **The database status** is shown on the Hub page, the phone's web page, the Android app and by `sudo spoolwarden status`, with what to do when the database is away, busy, moving or being restored.
- **The Hub page and the web app say more truly what is so**: the inventory being maintained, notifications the Hub no longer knows (switch them on again), a search for `#10` among the spools running low, an emptied spool found by its number, and a busy database.
- **Remove Enterprise.** `sudo spoolwarden enterprise remove` takes it off a Hub that has not moved and has Enterprise turned off, after a verified encrypted backup. The database is stopped, not deleted.
- **A lost master key has a way on.** The Hub never makes a new key in place of a lost one. Import the saved key with `sudo spoolwarden enterprise key-import FILE`. If it is lost for good, `sudo spoolwarden enterprise key-start-anew` lists what can no longer be opened and, after you type `new-key`, lets you enter it again.
- **Old print files can be cleaned up** (Print Management). It is off until you set a number of days: **Production**, **Print files**, or `sudo spoolwarden config set print_files.keep_days 90`. A removed file comes back only by uploading it again or from an older backup.
- **Saving spools no longer doubles them after a stop.** Press **Try again**, or let the Hub finish. The Claude connector is not covered: asking it to add the same spools a second time adds them again. What is covered is in [the user guide](../docs/user-guide.md#when-a-save-gets-no-answer).
- **Importing the same spool list again asks first.** It adds nothing unless you choose **Add all … again** or use `--again`. One file adds at most 10,000 spools. See [Importing a spool list twice](../docs/user-guide.md#importing-a-spool-list-twice), also if an import was unfinished before the update.
- **Secrets are hidden in logs shown** on the Hub page and by `spoolwarden logs`, in reports, alerts and the activity list. The log files themselves and the Enterprise audit export are not changed. Not every secret can be recognised: read a log before you share it.
- **Rules can send an alert**, and the schedule recalculation rule now runs with nobody signed in. See [Rules](../docs/user-guide.md#rules). The alerts have a switch of their own, **Alerts from your rules**.

## Fixed

- **Enterprise.** It can be turned on with Ubuntu 26.04, which gets PostgreSQL 18; 0.8.2 cannot install it there. A remote server with your own role names and SCRAM passwords works. A local audit retention set longer than `events.keep_days` is now honoured, so those records are kept longer.
- **Updates and settings.** A cut-off install can be run again, a release older than the database allows is refused, and one saved setting no longer overwrites another. A refused or failed apply starts the web app again.
- **Hub page and web app.** Pages no longer scroll sideways, navigation labels are shown in full, a language choice stays, and you return to your page after signing in. Job logs belong to the run on screen, and voice edits stay with their station.
- **Printers and printing.** Printer readings stay correctly aged when the Hub's clock is changed, sensor reports are accepted again after a clock correction, Orca progress starts at 0, current heater targets are shown, large print files get more time to be checked, and a forgotten printer's address no longer gets spools.
- **A Klipper printer with one extruder** shows its slot as filled or empty from its filament switch sensor, not as unknown. With a spool chosen and the sensor empty, it still shows the spool and its weight, and says that the sensor reads empty.
- **Commands and Checks.** A database that is busy, remote or lacks its client is named as such, a full removal that did not finish is shown by `spoolwarden status`, a disaster `rebind` says that service-account keys and the SCIM token end, and an unanswered `datastore migrate --resume` ends with 2 or 5.
- **Spools.** A spool is found by its number, also when it is empty. A tag reserved for a save is not taken by another action, and unclear results of imports and saves are said plainly.
- **Android app.** Field drafts are kept, a weight save is safe when the reply is late or lost, and late preset replies are ignored.
- **Sensor history.** The daily clean-up also works when a Hub without PostgreSQL has a full history with long location names. Before, it failed every five minutes and old readings stayed on the disk.
- **Order history.** Order imports that run at the same time no longer lose orders. A damaged history is kept, the import names the file, and the page offers to replace it.
- **Root commands.** The backup that runs as root copies the databases with the service account's rights, and webhook events from root commands are queued with those rights.
- **Uninstall.** A purge that stopped can be finished, and the setup socket is removed.
- **Language.** The German and Russian pages show the product name and its commands correctly.

### PC Sync

- On Windows, PC Sync starts `tasklist` and `schtasks` from the Windows system folder, never a program of the same name in the folder you run it from.
- The presets it backed up stay safe when the Bambu Studio folder changes. A change that is stopped part-way is finished on the next run.
- Long Windows folder and file names work.
- Orca Slicer 2.5 and later is read, including its packed Bambu Lab presets. Update Slicer Sync to get Orca Slicer presets for Bambu Lab printers.
- It sees PrusaSlicer's console program as an open PrusaSlicer, and a refused preset install names the slicer to close.
- It no longer stops working when the Hub does not accept the report of an install. It keeps the report, pauses only that slicer's uploads until the Hub takes it, and `spoolwarden-sync status` says so: `spoolwarden-sync retry-report` sends it again, `spoolwarden-sync dismiss-report` gives it up. The settings window has a button for each.
- Changes you made to presets are kept when the Hub never heard of the install before.
- When one folder, or one slicer, cannot be read, the others are still synced, and the message names the one that failed. A further Bambu Studio folder that cannot be written no longer holds up the others either.
- Preset files with names the Hub does not accept stay on your PC. The log and `spoolwarden-sync status` name them.
- More error messages say what happened in plain words.
- With only Orca Slicer on the PC, presets are built and synced, even if Bambu Studio was never installed there (presets for Bambu printers need `presets_orca` turned on), and the Hub records the install: Slicer Sync no longer shows as failed, and accepted updates leave the list once they are written. This needs the Hub updated too.
- A PC with only Orca Slicer is now told when Orca Slicer presets are off on the Hub, and why a Bambu AMS slot cannot be set without Bambu Studio.
- The updated Hub also takes the install report of a very large preset library.
- A PrusaSlicer or SuperSlicer preset install that was stopped, or whose preset folder moved, can be cleared with `spoolwarden-sync recover --target prusa --reconcile`, and the messages say what is wrong.

## Known limits

- **Upgrading Ubuntu stops the Hub.** After an Ubuntu upgrade (for example 24.04 to 26.04) the Hub does not start until you run the installer once more, **without options**: `curl -fsSLO https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh` (or `sudo ./install.sh` in the unpacked folder). It keeps your Features and data. Do not repeat `--mode`, `--modules`, `--set` or `--restore` from the first install. Make a backup before the upgrade. With Enterprise, the database stays on PostgreSQL 16 and works, but Ubuntu 26.04 has no package of version 16, so it gets no more updates from there. After the installer has run: `sudo apt install postgresql-18`, then `sudo spoolwarden enterprise db upgrade`; when all is well, `sudo spoolwarden enterprise db upgrade --drop-old`.
- A restore is refused when a folder it replaces is a disk or bind mount of its own, or has one inside it (the Hub's data on a second disk, for example). The refusal names the steps that work.
- Filament use that Moonraker could not yet hand over while the Hub was away is kept in Moonraker's memory only. If Moonraker restarts before the Hub is back, it is lost: correct the spool's weight by hand.
- A Klipper printer that is registered by name, shares its address with a tag reader and is switched off during the update has its usage reports refused afterwards. Switch the printer on and run `sudo spoolwarden features apply` once; Checks names the printer and this command.

## Going back

**Before you update**, make a backup and copy it off the Hub computer: `sudo spoolwarden backup create`. Keep the backup password with it if you set one. **With Enterprise on, a backup password is needed: set it first with `sudo spoolwarden backup password`; without it no backup is made, the nightly one neither.** With Enterprise on, also save the master key, which is in no backup: `sudo spoolwarden enterprise key-export --out FILE`.

**A Hub on PostgreSQL cannot go back to 0.8.2.** With Enterprise on, 0.8.2 needs PostgreSQL 16, which Ubuntu 26.04 does not offer: there the command refuses, and going back has not been tried. Any other Hub goes back in one of two ways.

### With the rollback command

`sudo spoolwarden update --rollback` goes back to the version the Hub still keeps. It refuses, and changes nothing:

- without a checked backup from the last 24 hours (the nightly one counts): run `sudo spoolwarden backup create`, then the rollback again;
- while a printer that is neither Bambu nor Klipper is registered: remove that printer, and add it again after you update;
- while a rule with `hub.send_alert` is saved: remove such rules (also before installing an older release by hand);
- while a printer is mapping slots or loading a spool, or print work is running: wait until it has ended;
- while a printer is switched off or not connected, because the Hub cannot see whether it prints: switch it on, or remove it from the Hub's printers and add it again afterwards;
- when the disk is too full: free space (`df -h`);
- when no earlier version is kept: only a fresh install helps;
- with Enterprise on, when 0.8.2 needs a PostgreSQL package that is neither installed nor offered by this Ubuntu: the message names the PostgreSQL project's own package source, which has it. Going back that way has not been tried; a fresh install of 0.8.2 needs the same package.

### With a fresh install of 0.8.2

Use this only when no cure above helps, for example because no earlier version is kept. What you did after the update is lost. A backup made now is for coming back to 0.9.0 later; 0.8.2 is restored from the backup made **before** the update.

1. Copy that backup and its password to another computer.
2. Use another computer, or remove the Hub from this one with `sudo spoolwarden uninstall --purge`, which also deletes its data and its backups.
3. Download `spoolwarden-0.8.2.tar.gz` from the [0.8.2 release](https://github.com/thompsonfabco/Spoolwarden/releases/tag/v0.8.2), unpack it with `tar xzf`, and in that folder run `sudo ./install.sh --mode hub`, answer its questions, then `sudo spoolwarden restore BACKUP` and type `restore` (add `--password-file FILE` for an encrypted backup). Do not use `install.sh --restore` with 0.8.2: it stops with "Could not stop the native inventory service".

On a computer with another name, pair phones and Slicer Sync again. With Enterprise on, these steps are not enough: the database and the master key are brought back by hand (not possible where PostgreSQL 16 is not offered, as on Ubuntu 26.04), as in the [0.8.2 Enterprise guide](https://github.com/thompsonfabco/Spoolwarden/blob/v0.8.2/docs/enterprise.md#8-backup-restore-and-disaster-recovery).

### What you will notice on 0.8.2

- After the rollback command, spools added since the update stay; after a fresh install they are gone.
- After the rollback command with Enterprise on, people, roles, two-factor codes and the audit trail stay, also those added since the update.
- Sensor readings the Hub recorded stay: 0.8.2 reads them and goes on adding to them.
- After a return to 0.8.2 it takes no sensor reading while kept ones are dated ahead of the clock.
- With Enterprise on: if you move the master key back into a file after going back to 0.8.2, first delete `30-enterprise-master-key.conf` from the preset build unit's drop-in folder under `/etc/systemd/system/` and run `sudo systemctl daemon-reload`, or preset builds no longer start.
- Deductions that wait for your answer are not shown after going back to 0.8.2, so those spools may show more filament than they hold; `update --rollback` names them first, and they come back when you update again.
- With only Orca Slicer: after going back, 0.8.2 builds no new presets. If Bambu Studio presets were sent from that PC earlier, it does build: presets you deleted can then come back, and changes you made in Orca Slicer can be listed as updates. Do not accept those, or your change is replaced.
- Spools added by this release show a hidden mark, `_sw_save`, in the inventory's answers and CSV export.

See [Known limitations](../docs/known-gaps.md) for hardware and deployment coverage.

The [earlier draft notes](https://github.com/thompsonfabco/Spoolwarden/blob/2392e97508aa3bb8c55630b1b69e729e003bd3cd/release-notes/next.md) are retained in Git history and do not describe a new release.
