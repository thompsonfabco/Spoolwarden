This project will forever be free - but if you want to give me money, I'll take it. https://ko-fi.com/thompsonfabco

# Spoolwarden printer pack (Klipper)

The part of Spoolwarden that runs on a Klipper printer. The Spoolwarden Hub talks to Moonraker without it; the pack adds:

- per-tool spools for multi-tool printers (`SW_SET_TOOL_SPOOL`, `_SW_TOOL_CHANGED`), and `SET_ACTIVE_SPOOL` /
  `CLEAR_ACTIVE_SPOOL` when the printer has none;
- an optional spool check at print start and the active spool's load temperature (both need `gcode_shell_command`);
- optional nfc2klipper (a PN532 tag reader) at a pinned commit with the kit's patches, and the read-only `lasttag`
  service;
- optional Moonraker settings: report usage to the Hub's inventory, announce Moonraker on the LAN.

Macro names start with `SW_` or `_SW_`. Each name an earlier pack used (`FK_` or `_FK_`) stays as a thin alias for
good, and the tool spools and the spool-check setting are kept under both names, so your own macros, slicer start
gcode and an earlier Hub keep working, and so does going back to an earlier pack. In your own macros (the
tool-change line, a `SET_ACTIVE_SPOOL` hook) use the earlier names the installer prints: an earlier pack, after a
rollback, defines only those.

## Install and update

On the Hub, run `sudo spoolwarden klipper add-on` for the verified installer commands
for your Hub release. Run the printed commands over SSH as the printer's normal user.
Select only the parts you need. On releases that ship the Moonraker ZIP, choose the
Update Manager option at install time, or run:

```sh
sh fk-printer-pack.sh install --managed-updates
```

After Moonraker has restarted, also after an update, restart Klipper (`RESTART` in the console) when no print is running and before you choose another spool. Otherwise that spool is charged for all filament fed since Klipper started.
This concerns Moonraker v0.10.0 and v0.11.0.

You can opt an existing pack in without selecting extra parts. After the initial
Moonraker restart (see the note above), **spoolwarden-printer-pack** appears in the software update list
in clients such as Mainsail and Fluidd. Use Update Manager while the printer is idle.
It uses Moonraker's standard stable GitHub ZIP channel. The initial install uses the
Hub-verified archive; stock Moonraker downloads later updates using its normal GitHub
release trust path rather than re-running the Hub signature verifier.

The updater replaces only `~/spoolwarden-printer-pack`, a dedicated payload directory.
Installed macros and helper scripts link to it. Device config, custom scan responses,
allowlists and printer data stay outside it. When installed, the pack's lasttag helper
can update with the pack; Moonraker does not upgrade the separate nfc2klipper checkout
or provision new hardware/services. Run the installer again to add or change parts.
The basic `[spoolman]` connection works without this pack, and adding Update Manager
does not change its server URL.

```sh
sh fk-printer-pack.sh status
sh fk-printer-pack.sh uninstall
```

The installer shows a diff and asks before editing your `printer.cfg` or
`moonraker.conf`; it keeps backups. Uninstall can remove the pack's update entry
without removing your `[spoolman]` settings or unrelated updaters. The payload stays
on disk in case a service you kept still uses it.

Options: `--data <printer_data>`, `--klipper <klipper folder>`, `--moonraker <url>`,
`--parts`, `--inventory <url>` (`--spoolman` still works), `--allow <IP addresses>` (lasttag), `--yes`.
