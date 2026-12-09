# Known limitations and validation status

Applies to [v0.7.2](../release-notes/v0.7.2.md). Some hardware and compatibility checks remain unverified.

## Confirmed limitations

- **Demo mode:** The current [demo implementation](../server/spoolwarden/demo/__init__.py) has `MOUNTABLE = False` pending completion of isolation checks.
- **Klipper usage reversal:** Moonraker deducts filament directly; the Hub records usage but cannot undo those entries. Correct the spool in the inventory. See [Klipper](klipper.md) and the [usage implementation](../server/spoolwarden/bridge/klipper/usage.py).
- **No undo of the move from Spoolman (0.8.x):** after a Hub has been moved from Spoolman to the built-in inventory, the way back to Spoolman is manual and costs everything changed since the pre-update backup. See [Going back to Spoolman after a migration](going-back-to-spoolman.md).
- **Other Spoolman tools:** port 7912 serves what stock Moonraker and the Mainsail and Fluidd spool picker read, not the whole Spoolman API. Other Spoolman tools work only for what is served, and only if you list them as clients. See [Klipper](klipper.md).
- **Translations:** English, German and Russian packs are present; German and Russian are marked as not human-reviewed in the [language manifest](../strings/languages.xml).
- **Printer support:** Consult the [printer support documentation](../README.md#supported-printers) for model-specific verification and planned support rather than assuming every supported model has been bench-tested.

## Setup requirements (not missing features)

- Android installation is documented in [Install the app](install-android-app.md); consult that guide for the current distribution and certificate procedure.
- Local HTTPS and custom names have certificate and network requirements. See [iPhone web app](install-iphone-web-app.md) and the [user guide](user-guide.md).
- Remote access needs port 443. If the Hub occupies it, move the Hub using Settings > Network and addresses > Hub port before enabling remote access. See [0.6.8 notes](../release-notes/v0.6.8.md). Firewall and router rules are administrator-controlled.
- Notification delivery depends on connectivity and the notification method. See [Alerts](user-guide.md#alerts).
- Device metadata may depend on the device reporting to the Hub.

## Outstanding validation

- Panel firmware 14 Wi-Fi support is implemented; its [bench plan](../station/panel/BENCH-14.md) records host testing and outstanding physical tests. USB remains an alternative.
- Physical-device validation of phone pairing, APK installation and iPhone home-screen certificate behavior remains unconfirmed.

## Items requiring follow-up

The 95% storage-full threshold, legacy rollback unit-file behavior and model-specific Klipper compatibility require further verification.

Report reproducible problems in [GitHub Issues](https://github.com/thompsonfabco/Spoolwarden/issues). Include the version, affected component and reproduction steps.
