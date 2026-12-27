# Update a Hub that still runs Spoolman (0.8.0)

From 0.8.0 the Hub keeps your spools in its own built-in inventory. A Hub that still runs on Spoolman (any 0.7.x
Hub that was never moved) is moved by an update that **you start yourself**, with the `--migrate` line below. The
daily timer and a plain `sudo spoolwarden update` never move it: they stop at the first step with a message that
repeats the line, and the Hub keeps running its old version on Spoolman. A Hub that already runs the built-in
inventory updates by the timer as always; this page is not for it.

What the update does to your data: it reads your Spoolman once (a running one, or its database file) and writes a
new inventory from it. Spoolman's own database is never changed or deleted. Spools, filaments and vendors keep their numbers: the new
inventory continues after the highest number Spoolman used. Klipper printers that already report to this Hub's port 7912 keep working without a change on
the printer. The Spoolman program Spoolwarden installed is removed, its data stays under `/var/lib/spoolman`.

## Before you start

The Hub has to run **0.7.7** first. Older versions are refused with "update to 0.7.7 first". `sudo spoolwarden update`
always goes to the newest release, so do not use it for this: reach 0.7.7 with

```bash
curl -fsSL https://github.com/thompsonfabco/Spoolwarden/releases/download/v0.7.7/get.sh | sudo bash -s -- --version 0.7.7
```

then come back here.

## The four steps

1. **Turn off automatic updates** on a Hub that is still on Spoolman, before 0.8.0 is published or before you
   start: `sudo spoolwarden features off updates`. With the timer on, the Hub would reach 0.8.0 on its own, be
   refused, reinstall its old version and mark 0.8.0 failed. Nothing is lost, but it costs one reinstall's downtime.
   Turn them on again after the move: `sudo spoolwarden features on updates`. If you miss this, the 0.7.x timer
   or `sudo spoolwarden update` is refused before any change with the line to run by hand; the old updater
   reinstalls its kept copy, and the timer then waits for the next release, which is refused the same way until the
   Hub is moved.

2. **Rehearse on a disposable copy.** Restore the Hub's latest backup on a spare computer or a virtual machine
   running 0.7.7 (see [Backups and restore](user-guide.md#backups-and-restore-v050)).
   **The copy must never touch your printers.** The restored copy holds your real printers' registry, and the update's
   printer checks would reach them and could rewrite a printer's `[spoolman]` setting. So, before running step 3 on the
   copy, remove every Klipper and Bambu printer from the copy (`sudo spoolwarden printer forget <printer>`), or keep
   the copy off the printers' network. **Never add `--repoint-printers` on a copy.** With no printers registered, the
   printer checks have nothing to test and pass; a copy that still holds printers, or one whose printers report to the
   real Hub, is refused by those checks, and that refusal is the right outcome on a copy: remove the printers, do not
   override it. The rehearsal passes when the update ends with its report and the checks below are right: the report's
   counts against your spool list, a few spools opened, the Hub page's Checks. A load into a printer slot is checked
   only on the real Hub, after step 3 there. Update the real Hub only after its copy passed. A source on another computer that you do not
   run (a Spoolman someone else keeps) keeps running and is not changed, so the copy will diverge from it.

3. **Run the update** on the Hub, at its terminal, while no printer is printing:

   ```bash
   curl -fsSL https://github.com/thompsonfabco/Spoolwarden/releases/download/v0.8.0/get.sh | sudo bash -s -- --version 0.8.0 --migrate
   ```

   A Hub that has not been moved yet never starts this move from its page; use the line above.

   A Hub that already uses the built-in inventory, on a host where the 0.7.x console jobs cannot write `/etc` (systemd 255,
   such as Ubuntu 24.04), is updated from the terminal with `sudo spoolwarden update`, not from the Hub page.

   The line names the 0.8.0 release on purpose: never use `releases/latest/download/get.sh` for this. The work runs
   in its own service (`spoolwarden-migrate`), so it goes on if your SSH session ends. Follow it with
   `journalctl -fu spoolwarden-migrate`. Its log is `/var/log/spoolwarden-migrate.log`, and the **last line of the log
   is always the outcome and the command to run next, if there is one**: it starts with "Migration finished" (the
   Hub runs the built-in inventory, the old data was left in place, nothing to run next) or "Migration failed"
   (followed by the command to run).

   In order, the update:
   - checks before changing anything (the Hub is on 0.7.7; Spoolman answers and its version is supported; nothing
     is writing to it; the certificate is valid; Enterprise has a backup password; Klipper printers answer and are
     idle (one that is switched off is refused: switch it on, or remove it from the Hub's printers) and none
     points at a separate Spoolman; there is disk space for two copies of the inventory and a backup), and refuses
     with one plain message per failed check, with nothing changed;
   - makes a backup with the installed 0.7.7 (the way back below restores it);
   - installs 0.8.0, copies your spools into the new inventory, switches over and starts the new Hub;
   - removes the Spoolman program and service Spoolwarden installed, and keeps `/var/lib/spoolman`;
   - prints a report: counts, fields, anything unusual, and for a Spoolman on another computer that it keeps
     running and will drift from the Hub.

   Three refusals have an answer you may add to the line (after `--migrate`), each only when it is true:
   - `--repoint-printers`: a Klipper printer reports to a separate Spoolman (another computer's). Use it when you want
     those printers pointed at this Hub; without it the update refuses and changes no printer. Before you add it, note
     each such printer's `server:` line in its Moonraker settings: the update does not keep it, and going back needs it.
   - `--import-anyway`: your Spoolman is not the one Spoolwarden installed (on another computer, or a separate one on this computer) and the two reads of it differed, so something was writing
     to it during the copy. Use it only when you accept that the new inventory may miss those last changes; otherwise
     stop the writer and run the line again.
   - `--trust-cert <sha256>`: the Spoolman's https certificate is not valid (self-signed, for instance). Use it only with
     that certificate's SHA-256 fingerprint, which you checked yourself.

   If another program on this computer holds port 7912 and Klipper printers report to it, the update refuses and says
   so: free the port first (move the other program to another port and point the Hub at its new address), then run
   the line again.

4. **The only way back is `get.sh --version 0.7.7`.**

   ```bash
   curl -fsSL https://github.com/thompsonfabco/Spoolwarden/releases/download/v0.7.7/get.sh | sudo bash -s -- --version 0.7.7
   ```

   Do **not** use `sudo spoolwarden update --rollback` after the move: the move clears what it would roll back to, so
   it says there is nothing to roll back to. The `get.sh` line needs no kept copy of 0.7.7. What it gives you is a Hub on 0.7.7 with the
   **built-in inventory**; to be on Spoolman again, follow
   [Going back to Spoolman after a migration](going-back-to-spoolman.md).

## If it stops half way

The log's last line says what to do. The cases:

| It stopped | The Hub is | Do |
|---|---|---|
| Before the install started (a refused check, or a power cut) | 0.7.7 on Spoolman, unchanged | Fix what the message says and run the step 3 line again |
| While installing the program | A half installed program | Run the step 4 line, then the step 3 line again |
| After the install, before the switch | 0.8.0 program, Spoolman switched off | Run the step 4 line (it starts Spoolman again), then the step 3 line again |
| After the switch | 0.8.0 on the built-in inventory | `sudo spoolwarden modules apply` |

An unfinished update names the half installed program's repair line with `--version 0.7.7` (the step 4 line), so the
line it prints is the one that works.

**There is no undo after the switch.** Once the settings select the built-in inventory, the update never reverts them.
If a unit then fails to start, the log's last line names the unit, says your data is intact (the new inventory is in
place and the Spoolman data was left untouched) and gives the command: fix the cause (`journalctl -u <unit>`), then run
`sudo spoolwarden modules apply`; it finishes the switch and writes the import report if the update stopped before
writing it. To be on Spoolman again, use [Going back to Spoolman after a migration](going-back-to-spoolman.md).
A migrated Hub refuses `update --rollback` and the console's rollback to any version below 0.8.0; that page is the
only way back.

When the Hub has the 0.8 program but its settings still point at the old inventory, `sudo spoolwarden modules apply`,
the Hub page's status and `sudo spoolwarden status` all print the same one line: it gives the 0.7.7 `get.sh` line of
step 4 and says to run the update again with `--migrate` afterwards.

At no time are Spoolman and the new inventory both running.

## After the update

- Read the report. Open the Hub page: **Overview** and **Checks** should be OK, and the spool list should show your spools.
- Printers keep reporting usage to port 7912. If one was set up to a separate Spoolman, the check before the update
  said so and stopped, unless you added `--repoint-printers`: then the update set it to report to this Hub after the
  switch, and named any printer it could not set, with the reason and the line to set on it by hand, in its output
  and in the report.
- Keep the pre-update backup: it is what the way back needs, and it is pruned after the days set with
  `sudo spoolwarden backup keep <days>`.
- Port 7912 answers Moonraker, the printers' web pages and the tools you list under **Settings → Inventory → API
  clients**. A browser that opens it gets one short page with the way to the Hub. It is not Spoolman: see [Klipper](klipper.md) and [Spoolman-compatible API](compatible-inventory-api.md).
- Turn automatic updates on again if you turned them off in step 1: `sudo spoolwarden features on updates`.
