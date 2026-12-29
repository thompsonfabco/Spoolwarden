# Klipper printers

Spoolwarden supports Klipper printers through Moonraker, alongside Bambu printers. Mainsail, Fluidd and many vendor interfaces use Moonraker. The app, the web app, the Tag Reader and the Claude tools show both kinds the same way: each
printer's slots, the spool in each, loading a spool into a slot, the camera, pause / resume / stop and a usage log.

The Feature is **opt-in**: no Setup turns it on. It has no service of its own (it runs inside the Hub service), and
the Features checklist lists it last, as "Klipper printers".

Requirements:

- the **Klipper printers** Feature (`sudo spoolwarden features on klipper`; it needs the Hub service Feature);
- the printer's Moonraker reachable from the Hub (port 7125);
- Moonraker's `[spoolman]` section (its name for the spool server) pointing at the Hub's inventory on port 7912, so filament usage is recorded (the Klipper add-on can
  set it, see below).

## Add a printer

On the Hub:

    sudo spoolwarden printer add --klipper --name "Workshop Printer" --address printer.home.arpa

Moonraker's port is 7125; if yours differs, add `--port <number>`.

The command reports the printer model (from the printer data file), its filament system (one extruder, a
toolchanger, an AFC unit such as a Box Turtle, a Happy Hare MMU), and its slots. Use the printer's host name when it
has one; an address works too. A name that doesn't resolve is refused. An address outside your home network is saved,
with a note that says how to allow it.

- **Discover printers:** `sudo spoolwarden printer scan` looks for Moonraker on the Hub's own network (at
  most 256 addresses, only when you run it); `--subnet <network>` scans another range, up to 256 addresses. A scan asked for through the Hub's API keeps to the private networks the Hub may reach (10.x, 172.16-31.x, 192.168.x), one at a time with 30 seconds between them. Printers that announce themselves (Moonraker's `[zeroconf]`) appear by
  themselves; the Hub keeps at most 32 it has not been told to add, oldest out. A printer can only be added once, in the terminal, the API or the Hub page: a name or address that resolves to one already added on that port is refused, and the message says which.
- **Set the Moonraker API key:** `sudo spoolwarden printer api-key <printer>` asks for it; it is never shown again. Leaving it empty keeps the saved key unchanged; `--clear` removes it.
- **Detect hardware changes:** `sudo spoolwarden printer detect <printer>` reads the model and filament system
  again.
- The Hub keeps its printer list in `printers.xml`. It also writes the old-format `printers.json` beside it on every
  change, so that `sudo spoolwarden update --rollback` to an earlier release keeps your Bambu printers. Keep both files.
- The Hub page's **Printers** section lists your Klipper printers whenever the Klipper printers Feature is on, and supports adding them: **Add a printer** with type Klipper takes the Moonraker address (an IP address or a name such as
  `voron.local`, kept as you type it), the port and an optional API key; **Find Klipper printers** scans your network
  and lists responding printers. Each row says "Klipper" with the Moonraker address and has **Test** (asks
  Moonraker if it answers and says Klipper's state, or that it wants an API key), **Set key** / **Clear key** (the key is
  never shown again), **Detect model and slots**, **Rename**, **Change address** and **Forget printer**. A Klipper printer has no Access Code and
  is never asked for one. An address outside your home network is saved with a note: the Hub's service only reaches
  the home ranges until you allow another (the note says how).
- The Hub's API can add one too (`POST /api/printers` with `family: "klipper"` and `host`); the app's **Printers**
  screen has **Add a Klipper printer** (name, address and port).

## Slots and spools

A Klipper printer's slots are its tools or lanes:

| Filament system | Slots | How the Hub sets a slot's spool |
|---|---|---|
| One extruder | `T0` | `SET_ACTIVE_SPOOL ID=<spool>` |
| Toolchanger / IDEX (needs the Klipper add-on) | one per tool, e.g. `L`, `C1` … `C6` | `SW_SET_TOOL_SPOOL TOOL=<n> ID=<spool>` (`FK_SET_TOOL_SPOOL` with an earlier add-on) |
| AFC (Box Turtle …) | one per lane | `SET_SPOOL_ID LANE=<lane> SPOOL_ID=<spool>` |
| Happy Hare | `G0`, `G1` … | `MMU_GATE_MAP GATE=<n> SPOOLID=<spool>` |

Loading a spool from the app or a Tag Reader sends that gcode and waits up to 10 seconds for the printer to show the
spool; only then does the spool's location change (to `<printer name> – <slot>`, and the spool that was there goes
back to its shelf). Loading is refused while the printer prints; pause it first.

The Hub also follows the printer: when a slot's spool changes on the printer itself (a tag tapped on a reader there,
the touchscreen, a macro, an AFC or Happy Hare lane change), the spools' locations are updated the same way.

**Correct slot names:** For example, the Hub may label your `C3` tool as `C1`. On the Hub page,
open **Printers** and tap **Map by loading filament** next to the printer. It names one slot at a time; make that tool
active (or load that lane or gate), and when the printer reports it, confirm it or say which one you loaded. Your names
are then the ones the Hub shows and loads by, and spools follow them in the inventory. A printer that doesn't say which slot
is active (one extruder, lane data only) gets a list to pick from instead, recorded as entered by hand. The map is kept
in `slot-map.xml` in the printer's folder under the Hub's state; delete it to go back to the printer's names.

## Filament usage

When a Hub is moved from Spoolman to the built-in inventory, a registered printer already using
the Hub's direct HTTP address in its `[spoolman]` section keeps that address and reconnects on its own. Stock Moonraker
does not need a pack, tunnel, client certificate, config edit or restart for this compatibility
path. Port 7912 serves the spool checks, extrusion reports and spool-picker reads Moonraker and its web pages need. Other tools on
your home network that you list may use more of the inventory API: see [the compatible inventory API](compatible-inventory-api.md).
See [guided inventory migration](architecture/EXTENSIBILITY_FRAMEWORKS.md#guided-inventory-migration)
for access controls and compatibility limits. After a cutover that enables this listener, the
Hub blocks software rollback to 0.7.6 and earlier: those releases cannot serve the old port.
Software rollback is not an undo of the inventory migration.

Moonraker deducts the filament it uses from the active spool in the inventory while it prints (its own `[spoolman]`
support). The Hub only records each finished job in the printer's usage log; those entries cannot be undone from the
Hub (correct the spool in the inventory instead). One exception: a spool whose number an earlier spool had is not
charged (the port answers 404) until it is placed on that printer in the Hub. The printer status warns when Moonraker reports usage to another
spool server, or to none.

The Hub lists a job only when it sees it end. A job that ends while the Hub is stopped or cannot reach the printer can be
missing from the usage log and its totals. The weight of the spool is still right, unless Moonraker restarts while the Hub is
stopped.

After Moonraker has restarted, also after an update, restart Klipper (`RESTART` in the console) when no print is running and before you choose another spool. Otherwise that spool is charged for all filament fed since Klipper started.
This concerns Moonraker v0.10.0 and v0.11.0. Where the printer add-on or `klipper-compat` restarts Moonraker on an idle
printer, it restarts Klipper first, so the printer has to home again.

Usage that Moonraker could not yet hand over, because the Hub was away, is held in Moonraker's memory only. If Moonraker
restarts before the Hub is back, that usage is lost: correct the spool's weight by hand.

Fluidd may say "Live updates from Spoolman aren't working. Spoolman is blocking Fluidd's browser origin...". This is
known and harmless: the Hub takes no live-update connection from a browser page, and picking a spool in Fluidd works (a spool whose number
was used before must first be placed on that printer in the Hub).

On a multi-tool printer Moonraker charges only one spool at a time, so the active spool must follow the tool: the Klipper add-on's `_FK_TOOL_CHANGED T=<n>` does that (an alias of `_SW_TOOL_CHANGED`); add it to the end of your tool-change macro. Your own macros use this earlier name, which every version of the add-on defines, so going back to an earlier add-on keeps working. A tag read by the Tag Reader the add-on installs goes in the active tool. AFC and Happy Hare do
this themselves.

## Slicer presets

For each load the Hub names the OrcaSlicer preset it built for that filament, printer and nozzle (when the Slicer presets
Feature made one). The **Spool Sync** OrcaSlicer plugin (`integrations/orca-spool-sync/`) selects those Slicer presets in
Orca's filament slots: for a multi-tool printer it reads Moonraker's `lane_data`, which the Hub publishes for
toolchangers (`sudo spoolwarden printer lane-data <printer> auto|on|off`; never on AFC printers, AFC writes it
itself). OrcaSlicer's own "Sync filaments" reads `lane_data` too.

To install the plugin (OrcaSlicer 2.5.4 or newer), copy `spool_sync.py` into
`%APPDATA%\OrcaSlicer\orca_plugins\spool_sync\` (Windows), choose the host type **Moonraker (Klipper)** for the printer,
and tick **Activate** for Spool Sync under the menu **Plugins**. Restart Orca after you change the printer's host. For
another printer, restart Orca with that printer chosen, and allow it once. See the
[Spool Sync guide](../integrations/orca-spool-sync/README.md).

## The Klipper add-on (optional, runs on the printer)

The Hub talks to Moonraker without installing anything on the printer. The Klipper add-on adds what a printer may lack:

- per-tool spools for toolchangers and IDEX printers, and `SET_ACTIVE_SPOOL` / `CLEAR_ACTIVE_SPOOL` when there are
  none;
- a spool check at print start (warn or cancel when the sliced filament differs from the active spool) and the active
  spool's load temperature (both need Klipper's `gcode_shell_command` extra). The sliced type and vendor reach the
  check with every character other than letters, digits and `-` turned into `_`, and the inventory's names are reduced to
  plain text before they appear in a console message, so no name can break or inject a command. In cancel mode the
  print is cancelled through Moonraker; if that fails, the reason is in `printer_data/logs/fk_spool_check.log`;
- a Tag Reader on the printer (nfc2klipper with a PN532) and the read-only `lasttag` service the Hub reads taps
  from;
- Moonraker settings: report usage to the Hub's inventory, announce Moonraker on the network. It asks for the
  Hub's URL as the printer reaches it, or takes it with `--inventory` (`--spoolman` still works); don't use `127.0.0.1` here unless the Hub
  runs on the printer.

`sudo spoolwarden klipper add-on` prints the commands to run on the printer (as its normal user, not root). They
fetch the add-on of the same version as your Hub, and check it before anything runs:

    curl -fsSLo fk-printer-pack.tar.gz https://github.com/thompsonfabco/Spoolwarden/releases/download/v<version>/fk-printer-pack.tar.gz
    echo "<sha256>  fk-printer-pack.tar.gz" | sha256sum -c - && tar xzf fk-printer-pack.tar.gz && sh fk-printer-pack/fk-printer-pack.sh install

The checksum comes from the release's signed checksum list, which the Hub verifies first. The installer and `spoolwarden update` use the same verification method. If `sha256sum` says `FAILED`, nothing is unpacked or run. Don't copy the
commands from this page: run `klipper add-on` to get them with your version's checksum.

If the Hub can't check the release, it prints no commands and says why. That happens when it's offline and doesn't
keep that release, or when it's a build that was never released. Run it again when the Hub is online.

It asks about each part and before every change, except that a Tag Reader it installs brings the spool part's macros, which
the reader's gcode calls. It never overwrites a file it did not write, and makes a backup before
its only edits to your own files: one `[include filament-kit/*.cfg]` line in `printer.cfg` and the `moonraker.conf`
sections. It restarts Klipper or Moonraker only when the printer is idle and you say yes; with Moonraker it restarts Klipper
too (see [Filament usage](#filament-usage)). `status` shows what is installed;
`uninstall` removes what the pack installed. The changes it made to `moonraker.conf` stay in place, and it tells you
which ones. Install and uninstall can be run again at any time: a service you choose to keep at uninstall keeps
its files and stays in the pack's list, a reinstall keeps lasttag's allow list unless you give `--allow`, and an
nfc2klipper install that stopped halfway is finished by the next install. An nfc2klipper that is already installed
is checked against the pack's version but never changed. If Klipper is not in `~/klipper`, give `--klipper <folder>`.

### Moonraker software updates

After unpacking a verified release that includes the managed printer-pack assets,
run `sh fk-printer-pack.sh install --managed-updates` as the printer user, or accept
the installer prompt. This registers `spoolwarden-printer-pack` in Moonraker's native
Update Manager. Restart Moonraker once to see it in Mainsail or Fluidd, then see [Filament usage](#filament-usage). Updates refresh
the pack's macros and helpers without replacing printer configuration, changing
`[spoolman]`, or managing the separate nfc2klipper checkout. Update while idle.
See the [Klipper add-on installation guide](../printer-pack/README.md) for installation details.

## Printer models

What Spoolwarden knows about Klipper printer models (how to recognise them, their slots, their OrcaSlicer printer names,
their light macros) lives in `klipper_hardware.xml`, not in the program. To add or correct a model,
put an override in `/etc/filament-kit/klipper_hardware.xml` with a higher `version` than the Hub's own file; the
Hub rereads it, and the updater can deliver newer data. If the file is refused, `spoolwarden status` says why and
the Hub keeps using the last good data. A printer no entry matches works as a generic Klipper
printer (its state says `unknown_model`).

- **Sovol SV08 MAX**: verified.
- **Sovol M1D**: an unverified placeholder (seven tools: `L` and `C1` … `C6`). Sovol has not published its firmware
  yet; when the printer is in hand, `python tools/capture_klipper.py --host <printer> --out m1d` records what is needed
  (read only) to fill the entry in.

### Existing tags linked by ID after native inventory migration

Linked tags keep their existing spool and filament IDs. Update the printer-side Tag
Reader before relying on it after cutover. Moonraker's existing `[spoolman]` URL does
not change. The reader looks up only the scanned tag and gets its spool and filament
IDs, not the tag list or the rest of the inventory. An unlinked or archived tag cannot
select a spool; duplicate active matches are refused.

New add-on installs include the reader update. For an existing **pinned** checkout,
on an idle printer use the add-on bundle's
`nfc2klipper/patches/0003-native-nfc-lookup.patch`. Verify that
`git -C ~/nfc2klipper rev-parse HEAD` matches the bundle's `nfc2klipper/PIN`, then
run `git -C ~/nfc2klipper apply --check /absolute/path/to/0003-native-nfc-lookup.patch`
before running the same command without `--check`. If the check fails, do not force
the patch or reset local changes. Leave the Tag Reader's settings unchanged until
the Hub's lookup is ready; the update is inert without `nfc-lookup-url`.

**Certificate-authenticated reader (recommended).** On the Hub, run the native
inventory service as the inventory service user on a separate port with
`--nfc-read-only`, `--moonraker-bind` set to the Hub's private address, and
`--server-cert`, `--server-key`, and `--client-ca` set as in the
[mutual TLS setup](architecture/EXTENSIBILITY_FRAMEWORKS.md#managing-the-local-inventory-service).
For example, under the inventory service account:

```sh
/opt/filament-kit/venv/bin/python -I -m spoolwarden.native_inventory_service \
  /var/lib/spoolwarden-inventory/inventory.db --nfc-read-only --moonraker-bind 192.168.1.21 --port 7915 \
  --server-cert /etc/spoolwarden-inventory/server.pem --server-key /etc/spoolwarden-inventory/server.key \
  --client-ca /etc/spoolwarden-inventory/nfc-client-ca.pem
```

Use a dedicated CA for authorized NFC readers. Make the listener persistent using
your service manager, restrict the port to the reader network, and give this reader
its own client certificate. The NFC-only listener has no spool-use or inventory
edit routes. No credentials go over the legacy HTTP port.

Under `[spoolman]` in the printer's active `nfc2klipper.cfg`, add:

```toml
nfc-lookup-url = "https://inventory.example.lan:7915"
nfc-lookup-ca = "/absolute/path/to/hub-server-ca.pem"
nfc-lookup-cert = "/absolute/path/to/this-reader.pem"
nfc-lookup-key = "/absolute/path/to/this-reader.key"
```

Use a name present in the Hub server certificate and keep the reader key private
and readable only by the reader service account. A failed certificate check does
not fall back to plain HTTP or the full inventory list.

**Trusted private network without certificates.** The `inventory-migrate --legacy-nfc-reader`
option that admitted a printer's IP for tag lookups on the old port was removed with the
guided migration; use the certificate setup above. IP filtering is not authentication.
A Hub that was moved with that option keeps the address. It now only looks up tags and reads,
unless a registered Klipper printer is at the same address or **Tag readers only look up tags**
is switched off ([security settings](security-settings.md)).
Use a trusted printer network and never forward this port to the internet.

Checks (`spoolwarden status`, the Hub page, the web app and Android) says what such
a reader may do. A note says that it only looks up tags, that the switch is off, or that it
may change spools because its own API client entry says read and write. A note that it shares
its address with a printer is normal for a printer with a reader: both then have the printer's
rights, and only the certificate setup above separates them. **Needs a look** means that a
registered printer now has a reader's address and its usage reports are refused; run
`sudo spoolwarden features apply`. The web app and Android hide the address itself.

Restart only the Tag Reader service, after configuring both ends and while idle.
Test with two already-linked tags: scan each, verify Moonraker's active spool ID
changes, then confirm a short print deducts usage from the second spool. This path
does not implement the printer reader's **Set in Spoolman** button or automatic
OpenTag3D inventory creation. Link or edit tags through Spoolwarden instead.
