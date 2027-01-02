# Known limitations

Applies to [Spoolwarden 0.9.0](../release-notes/v0.9.0.md).

## Software limitations

- **Sample data:** Demo mode is disabled in this release, and the Hub does not offer it. Add a spool by hand or [bring in an inventory you already have](user-guide.md#bringing-in-another-inventory).
- **Klipper usage:** Moonraker's recorded deductions cannot be undone in the Hub. Correct the remaining weight in the inventory. See [Klipper printers](klipper.md).
- **Spoolman migration:** Normal update rollback cannot reverse the migration. Going back requires 0.7.7 and the pre-update backup; changes made since that backup are lost. See [Going back to Spoolman](going-back-to-spoolman.md).
- **Spoolman-compatible API:** Port 7912 implements a subset of the Spoolman API. Only registered printers and explicitly allowed clients can use it. See [supported API calls and permissions](compatible-inventory-api.md).
- **Going back to an older 0.8 release:** Spools added by a release that [saves once](user-guide.md#when-a-save-gets-no-answer) carry a hidden mark, `_sw_save`. Older releases keep it and work, but show it in the inventory's answers and its CSV export.
- **Print Management webhooks:** Not sent. Subscriptions can be kept, but nothing is delivered. See [Print Management webhooks](print-management-webhooks.md).
- **Moving to PostgreSQL:** The move cannot be undone, and a moved Hub cannot go back to 0.8.2. Only the built-in inventory is converted. See [Moving all Hub data to PostgreSQL](enterprise.md#moving-all-hub-data-to-postgresql).
- **Exporting a moved Hub:** Not everything goes into the files, and they hold passwords and keys in clear. See [Exporting a PostgreSQL Hub as local files](enterprise.md#exporting-a-postgresql-hub-as-local-files).
- **Windows:** The Hub runs on Ubuntu; there is no Hub for Windows. The Hub in Ubuntu inside Windows is possible but [not supported](install-server.md#running-the-server-in-wsl).
- **Orca Slicer only:** On a PC without Bambu Studio, Slicer presets for Bambu Lab printers need `presets_orca` turned on at the Hub.
- **Ubuntu 26.04:** Enterprise of 0.8.2 cannot be installed there. From 0.9.0 it can, with PostgreSQL 18. Going back to 0.8.2 with Enterprise on is refused there while the PostgreSQL 16 package is missing; adding the PostgreSQL project's package source brings it, but going back that way has not been tried.
- **Restore onto a mounted folder:** A restore is refused when a folder it replaces is a disk or bind mount of its own, or has one inside it. The refusal names the steps that work; see [Backup and restore](user-guide.md).
- **Klipper usage held by Moonraker:** It is kept in Moonraker's memory only. If Moonraker restarts while the Hub is away, it is lost: correct the spool by hand. See [Filament usage](klipper.md#filament-usage).
- **Printer off during the update:** A Klipper printer that is registered by name, shares its address with a tag reader and is switched off during the update has its usage reports refused afterwards. Switch the printer on and run `sudo spoolwarden features apply` once; Checks names the printer and this command.
- **Translations:** English is reviewed. German and Russian are provided but have not been human-reviewed.

<a id="outstanding-validation"></a>

## Hardware and deployment

- **Bambu Lab:** Slot mapping has been physically validated on H2D, X2D and P2S. Other listed models have not yet had the same confirmation. See [supported printers](../README.md#supported-printers).
- **Prusa CORE One L:** Experimental local PrusaLink integration; physical validation is pending.
- **Klipper:** Printer-specific behavior depends on the printer's Moonraker configuration and installed components. Follow the [Klipper guide](klipper.md).
- **Weigh Station panel:** Firmware 14 and later supports Wi-Fi; host tests do not establish physical-panel link stability during speech. USB remains an alternative. See [panel setup](../station/PANEL.md).
- **Print Management:** Available actions depend on the selected capabilities, permissions and printer qualification. Software or simulated tests are not physical-printer qualification. See [Print Management](print-management-release-runbook.md).
- **Boards:** The Tag Reader and Weigh Station display boards published in the [hardware project](https://github.com/thompsonfabco/Spoolwarden-Hardware) (through-hole, JLCPCB and protoboard builds) have no recorded test with Spoolwarden. The same holds for the Tag Reader wired without a board.
- **Guides:** The guides for the PC (Slicer Sync), the phone and the Weigh Station have not been followed by someone outside the project.
- Physical-device qualification of every phone pairing and certificate-installation combination has not been established. Follow the [Android](install-android-app.md) or [iPhone](install-iphone-web-app.md) guide.

## Getting help

Report reproducible problems in [GitHub Issues](https://github.com/thompsonfabco/Spoolwarden/issues). Include the software version, affected component, steps to reproduce, expected and actual results, and a redacted diagnostic report if available.
