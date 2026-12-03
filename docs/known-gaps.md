# Known limitations and validation status

Reviewed 2026-12-03 against the main branch and [0.6.9 release notes](../release-notes/v0.6.9.md). This page separates current limitations from setup requirements and outstanding validation. Historical fixes belong in release notes and Git history.

## Confirmed limitations

- **Demo mode:** The current [demo implementation](../server/filament_kit/demo/__init__.py) has `MOUNTABLE = False` pending completion of isolation checks.
- **Klipper usage reversal:** Moonraker deducts filament directly; the Hub records usage but cannot undo those entries. Correct the spool in Spoolman. See [Klipper](klipper.md) and the [usage implementation](../server/filament_kit/bridge/klipper/usage.py).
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
- The [0.6.9 release notes](../release-notes/v0.6.9.md) explicitly record that test suites and physical devices were not exercised before that release. This is a release-specific testing record, not evidence that the features do not work.
- Earlier documentation recorded unverified real-phone pairing, APK installation and iPhone home-screen certificate behavior. Current physical test results were not established in this documentation review; these are validation questions, not confirmed defects.

## Items requiring follow-up

The previous list also recorded a fixed 95% storage-full threshold, a legacy rollback unit-file issue, and model-specific Klipper validation. Their current status was not independently established in this review. Do not interpret their removal from the confirmed list as a fix.

Report reproducible problems in [GitHub Issues](https://github.com/thompsonfabco/Spoolwarden/issues). Include the version, affected component and reproduction steps.
