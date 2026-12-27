# Known limitations

Applies to the [next release](../release-notes/next.md).

## Software limitations

- **Sample data:** Demo mode is disabled in this release, and the Hub page does not offer it. `spoolwarden status` still names `demo start` on an empty inventory; the command refuses. Add a spool manually or [import an existing inventory](update-from-spoolman.md).
- **Klipper usage:** Moonraker's recorded deductions cannot be undone in the Hub. Correct the remaining weight in the inventory. See [Klipper printers](klipper.md).
- **Spoolman migration:** Normal update rollback cannot reverse the migration. Going back requires 0.7.7 and the pre-update backup; changes made since that backup are lost. See [Going back to Spoolman](going-back-to-spoolman.md).
- **Spoolman-compatible API:** Port 7912 implements a subset of the Spoolman API. Only registered printers and explicitly allowed clients can use it. See [supported API calls and permissions](compatible-inventory-api.md).
- **Going back to an older 0.8 release:** Spools added by a release that [saves once](user-guide.md#when-a-save-gets-no-answer) carry a hidden mark, `_sw_save`. Older releases keep it and work, but show it in the inventory's answers and its CSV export.
- **Translations:** English is reviewed. German and Russian are provided but have not been human-reviewed.

<a id="outstanding-validation"></a>

## Hardware and deployment

- **Bambu Lab:** Slot mapping has been physically validated on H2D, X2D and P2S. Other listed models have not yet had the same confirmation. See [supported printers](../README.md#supported-printers).
- **Prusa CORE One L:** Experimental local PrusaLink integration; physical validation is pending.
- **Klipper:** Printer-specific behavior depends on the printer's Moonraker configuration and installed components. Follow the [Klipper guide](klipper.md).
- **Weigh Station panel:** Firmware 14 supports Wi-Fi; host tests do not establish physical-panel link stability during speech. USB remains an alternative. See [panel setup](../station/PANEL.md).
- **Print Management:** Available actions depend on the selected capabilities, permissions and printer qualification. Software or simulated tests are not physical-printer qualification. See [Print Management](print-management-release-runbook.md).
- Physical-device qualification of every phone pairing and certificate-installation combination has not been established. Follow the [Android](install-android-app.md) or [iPhone](install-iphone-web-app.md) guide.

## Getting help

Report reproducible problems in [GitHub Issues](https://github.com/thompsonfabco/Spoolwarden/issues). Include the software version, affected component, steps to reproduce, expected and actual results, and a redacted diagnostic report if available.
