# Going back to Spoolman after a migration (0.8.x)

There is **no undo** for the move from Spoolman to the built-in inventory. After the move the Hub gives new spools,
filaments and vendors numbers that Spoolman never saw, and those numbers are held in many places outside the inventory:
printers' active spools, slot maps, saved tool variables, loads, usage entries you can still undo, printed label codes
and slicer presets already on your PCs. Putting Spoolman back **under** the Hub's newer state would make a stale number
point at a different, real spool and take filament off it without any error. So the Hub never does it for you.

What is kept: the move never changes or deletes Spoolman's database, and the update removes only the Spoolman
program Spoolwarden installed. The way back below uses the **backup the update made first**, so the Hub and Spoolman return from the same
moment.

## What it costs

- **Everything the Hub changed since that backup is gone**: spools added, used or moved, printers, settings, paired
  phones, the Enterprise database too. The backup replaces them as it was.
- Labels, tags and presets made since then need the manual steps in this page.
- **After the backup is pruned there is no way back.** Backups are kept for the days set with
  `sudo spoolwarden backup keep <days>` (14 by default). Check `sudo spoolwarden backup list` before you decide, and copy
  the pre-update backup somewhere safe if you are unsure.
- If the Hub is already on the built-in inventory and something is wrong with it, the fix is forward: report it, or
  restore a backup made by the same version.

## Steps

Note the date of the pre-update backup (`sudo spoolwarden backup list`; the one made by 0.7.7 just before the update).

1. **Go back to 0.7.7**:

   ```bash
   curl -fsSL https://github.com/thompsonfabco/Spoolwarden/releases/download/v0.7.7/get.sh | sudo bash -s -- --version 0.7.7
   ```

   `sudo spoolwarden update --rollback` is not a way back after a migration. Going back to 0.7.7 alone leaves you on the
   built-in inventory, as it was after the update.

2. **Restore the pre-update backup** on 0.7.7, as it was (see
   [Backups and restore](user-guide.md#backups-and-restore-v050)): `sudo spoolwarden restore <zip>`. Only backups made by
   0.7.x restore on 0.7.7; the pre-update backup was made by 0.7.7. 0.7.7's apply then installs Spoolman again, which
   needs the network. 0.7.7's restore leaves Spoolman stopped: start it with `sudo systemctl start spoolman`.

3. **Clear the active spool on each Klipper printer.** Run the printer pack's `CLEAR_ACTIVE_SPOOL` macro from the
   printer's console, and clear the saved tool spools (the `sw_t0`, `sw_t1` ... lines and the earlier `fk_t0` ... lines
   in the file named under `[save_variables]` in the printer's configuration). If the update set printers to report to
   this Hub (`--repoint-printers`), point each one back at the server it reported to before: the `server:` line you
   noted before the update.

4. **Labels.** A label's QR code is the spool's number. Remove or reprint every label printed after the backup's date:
   each label shows its number and the date the spool was added.

5. **NFC tags.** Tag links live with each spool and come back as they were at the backup. Tap again every tag you
   linked or moved after the backup's date.

6. **Presets.** Preset sync never deletes presets, and the Orca sync tool matches presets by the filament ids line in
   their notes. On each PC run `spoolwarden-sync run`, then `spoolwarden-sync status`, and delete every preset it lists
   under "No longer generated".

Then run `sudo spoolwarden status` and check that the Hub is on Spoolman and every line is OK.

## If the Hub failed in the middle of the update

The update's own log (`/var/log/spoolwarden-migrate.log`) ends with the one command to run. When it says to go back,
run only this page's step 1 (the 0.7.7 `get.sh` line), then run the `--migrate` line again. Do not continue with steps
2 to 6: they are for a Hub that was moved and has run on the built-in inventory. The cases are in the table
[If it stops half way](update-from-spoolman.md#if-it-stops-half-way).
