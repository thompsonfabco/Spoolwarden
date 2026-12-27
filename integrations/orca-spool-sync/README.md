This project will forever be free - but if you want to give me money, I'll take it. https://ko-fi.com/thompsonfabco

# Spool Sync (OrcaSlicer plugin)

Selects the filament presets in OrcaSlicer's slots from the spools loaded on a Klipper printer: every slot from
Moonraker's `lane_data` (Spoolwarden publishes it for toolchangers; AFC writes it too), or slot 1 from Moonraker's
active spool on a one-tool printer. It prefers the preset Spoolwarden names for the lane, then a preset whose notes
list the filament id (`Inventory filament ids:`, or the older `Spoolman filament ids:` line, which is read forever), then the best vendor + type match.

Needs OrcaSlicer 2.5.4 or newer (the release has the plugin interface; no nightly build is needed).

1. Copy `spool_sync.py` into `%APPDATA%\OrcaSlicer\orca_plugins\spool_sync\` (Windows).
2. In the printer's connection settings choose the host type **Moonraker (Klipper)** and enter the printer's address.
   With Orca's default **Octo/Klipper** the plugin works only if that address answers as Moonraker.
3. Open the menu **Plugins** and tick **Activate** for Spool Sync.
4. Restart Orca after you change the printer's host.

Orca asks for network access to the active printer preset's host when the plugin loads. For another printer it asks at
the first Sync with it: allow it and press Sync again. A `hosts.txt` file is not read: Orca 2.5.4 does not let a plugin
open its folder while it loads.

Tests: `python -m pytest integrations/orca-spool-sync` (a stub `orca` module).
