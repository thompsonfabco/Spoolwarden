# Extensibility frameworks: integration contracts

The goal is to extend existing functional modules, not introduce a module for every provider or feature. Optional modules own feature-level lifecycle and permissions. Installed built-in module descriptors declare domain contributions; the core provider registry continues to own security and privileged ports.

## Contracts and boundaries

| Contribution | Owner / contract | Production consumption |
| --- | --- | --- |
| Configuration validators | HubPlugin.config_validators | modules.validate |
| Printer factories | HubPlugin.printer_factories | server startup and printer dispatch |
| Klipper adapters | HubPlugin.klipper_adapters | hardware XML and runtime adapter lookup |
| Order formats | HubPlugin.order_parsers | normalized import pipeline |
| Usage sources | HubPlugin.usage_readers | analytics collection |
| Monthly metrics | HubPlugin.monthly_metrics | analytics response |
| Event schemas | HubPlugin.event_specs | operational event validation |
| Alert types / predicates | HubPlugin.alert_types / alert_predicates | settings, event feed |
| Diagnostics | HubPlugin.report_contributors | redacted report |
| Device capabilities | HubPlugin.device_capabilities | optional paired-device metadata |
| Telemetry metrics | HubPlugin.telemetry_metrics | shared API process buffer |
| Rule actions | HubPlugin.rule_actions | validated rule planning |
| Semantic inventory | InventoryProvider | inventory, usage, undo, analytics, intake and bridge consumers |
| PC slicer adapters | SlicerAdapter | client adapter lookup |

All contribution declarations are stripped from external entry-point descriptors. This is a trust boundary for these registrations, not a sandbox for arbitrary installed Python code. Only ship reviewed built-in code. Do not put secrets in capability identifiers, metric keys, event values or diagnostic output.

## Extension sequence

1. Identify the owning feature module, its dependencies and authorization requirements.
2. Define a stable, documented identifier and schema. Build a sealed registry; reject collisions rather than overriding built-ins.
3. Register through the owning module's descriptor. For optional features, test both enabled and disabled configurations.
4. Reuse the existing permission, network policy, audit, demo isolation and locking mechanisms. Metadata never authorizes a command.
5. Test a second implementation through the real entry point, not only a standalone registry. Test failure, duplicate and disabled cases.
6. Preserve on-disk contracts and existing client response shapes when no extension is active. Introduce explicit schema negotiation for new cross-process formats.

## Compatibility

The built-in native inventory is the only backend and is adapted by the semantic inventory port. Existing locks and event emission remain in domain operations. Do not enable a replacement backend until all writers and readers, including independent service processes, use it consistently.

Unknown printer family identifiers are retained and cannot be silently interpreted as Bambu on this branch. Older releases may interpret them differently; remove extension-family records or restore a compatible registry backup before rollback. Legacy Bambu JSON excludes other families. Provider-specific credentials and discovery must not mutate records belonging to another family.

Operational extension events must be namespaced to their module and cannot replace security events or existing conditions. Installed definitions remain readable when the module is disabled. Never use extension events as a substitute for audit events.

Telemetry has a bounded, durable low-rate history using the existing atomic state writer. The optional telemetry.humidity_history setting records existing station and AMS polling samples. Ingestion must authenticate the source and check authorization before recording. Analytics contributions must expose only data permitted to the existing analytics audience; missing samples remain null. Rule plans are intents, not execution authorization; an executor needs validated arguments, idempotency, permission checks and audit.

## Integration work still required

- Qualify additional printer families and hardware drivers against physical devices. The Hub supports contributed onboarding, status, controls, filament inputs, camera routing and observed print transitions.
- Add native installers for further slicers as their profile layouts are qualified. PrusaSlicer already has preview, installation and local-edit tracking.
- Qualify migration and rollback with production inventory and external clients. Native SQLite selection, managed service startup, Hub backups and same-host Moonraker extrusion reporting are implemented. Remote Moonraker extrusion reporting uses a dedicated mutual-TLS listener and a printer-local TLS client.
- Establish throughput and recovery targets for high-rate telemetry. Paged history, authenticated station ingestion and monthly aggregates are available.
- Supply database-owner migrations for each new Enterprise event kind and exercise those migrations against PostgreSQL.
- The failed-export rule uses the Hub alert feed. For future actions that change a resource, specify the authorized principal and supply the action's durable audit writer before enabling dispatch. Operators can inspect receipts in the CLI and Hub. A whole-Hub restore starts a fresh queue.

Do not treat registry creation or unit tests alone as completion. A release requires end-to-end regression coverage and security review of every new ingress and privileged operation.

## Download-only slicer export protocol (v1)

A trusted module registers an ExportTarget with a stable key, native format, schema version and generator. The normal preset build invokes it with a private copy of filament records and immutable printer model names. Output is validated and kept under the unpublished build's exports directory. Legacy build archives and automatic sync state remain unchanged. Failures are isolated per target.

The sync owner requests GET /api/sync/state?exports=1 to obtain the stamp, available targets, native format, schema version and manifest digest. GET /api/sync/build?stamp=...&export=...&export_version=1 downloads a separate flat archive. PC Sync's export method checks the negotiated version, digest, file names, limits and per-file integrity. It returns bytes for an explicit native importer, not automatic installation. Neither endpoint changes install snapshots.

The export generator must produce valid native presets, including native material and printer compatibility. Generic JSON/INI structure and file safety do not prove native compatibility. Automatic integration requires a real slicer adapter, native installation policy, edit and deletion reconciliation, and end-to-end fixtures.

## Compatible inventory backend selection

The optional config key inventory_backend is `native` on 0.8.0 and later (only 0.7.x wrote another value). An alternative must be a trusted installed and enabled module-owned InventoryBackend, declared through HubPlugin.inventory_backends. Its factory receives only the configured spoolman_url and timeout, and returns a request callable supporting the existing Spoolman REST operations and error contract. The compatibility client preserves existing usage deduction, extra-field operations, demo routing and caller-side locking and auditing. Unknown or disabled selections are rejected, never silently redirected to another backend.

A compatible backend must use the same authoritative inventory service as the configured URL. Moonraker, external clients, direct CSV exports, and backup/restore continue to use Spoolman-compatible interfaces served by the Hub. This is not permission to route to an independent datastore. Changing backend selection requires a coordinated service restart; do not enable an alternative until it passes the full inventory, demo, printer usage, backup and independent-process conformance suite. Explicit endpoint connectivity probes retain the concrete Spoolman transport. No alternative backend is enabled by default.

## Operational history and intent journal

The Hub worker owns both files; other processes must not write them. Telemetry snapshots retain up to 10,000 recent samples for 30 days by default. This is bounded low-rate history, not a high-frequency database. Humidity history is opt-in, sourced from the existing station and Bambu pollers, and kept in the demo state namespace when demo is active. New external ingestion routes must authenticate the device and authorize its metric/source pair before writing.

Operational rules are validated from the optional operational_rules config list. A journal begins at the current stored event cursor, reads bounded batches without audit visibility, refuses gaps or rewound cursors, and persists pending intents. No action is executed automatically. The owning module can call execute_one only with current authorization, audit and dispatch callbacks. Claims are persisted before execution; uncertain claims are not retried. A full journal stops planning rather than silently dropping intents. Restore and reconciliation procedures must be completed before enabling automated privileged execution.

## Printer and hardware provider integration

Extension printer families can contribute discover() returning bounded Candidate records and onboard(candidate_id) returning a verified Printer record. The API accepts no arbitrary endpoint or credential for this extension path. The provider must authenticate and reverify the candidate within its configured egress scope. Registry insertion is atomic, rejects existing IDs across families and cannot overwrite legacy credentials. The provider owns native credentials and their protected storage. An optional camera_source(pid, hub) supplies a trusted MJPEG source with start/stop/alive/frame; camera_kind declares MJPEG only. Existing viewer authorization, reference counting and demo camera refusal remain in force. Additional families have no HLS, native test connection UI or generic credential editing until those contracts are implemented.

HardwareReader contributions bind a trusted polling callback to a metric owned by the same module. Readers use configured network policy and authenticated source identities; advisory capability metadata does not authorize ingestion. The Hub loop invokes enabled readers independently, caps each batch and sends validated samples to durable telemetry. Readers are skipped in demo mode. Driver implementations must enforce their own timeouts and egress restrictions; no new generic externally accessible hardware endpoint is introduced.

## Stabilization and runner readiness

The operational snapshots use private state-owned files and reject oversized input. Rule intents bind the complete rule definition; changes to conditions or triggers invalidate old pending claims. Disabled rules advance an existing journal without planning new intents. Extension factories are not initialized during demo startup; contributed hardware/printer implementations must explicitly handle transitions into and out of demo and must not connect until their lifecycle allows it. Restart the Hub after leaving demo if an extension was not started. Inventory transport factories initialize lazily after the real request gate.

Full validation requires sufficient free disk space and inodes on every self-hosted Linux test runner (including the shared test cache and temp filesystem). Inspect df -h, df -i and the test cache on the runner; retain active runs and existing test evidence. Do not delete arbitrary runner files. The previous run failed with ENOSPC in the pytest outcomes writer, so it cannot establish branch test correctness. Run the normal server workflow and PC Sync suite after storage is recovered; do not waive tests or merge on an infrastructure failure.

## CI storage preflight

The test recipe now checks free bytes and inodes on the cache, run, results and temporary filesystems before running suites. CI requires 2 GiB and 10,000 free inodes per checked filesystem; operators can increase the reserve according to parallelism. This is a preflight, not a space reservation. A failed log write fails the job as infrastructure failure, not a flaky test. Retention still expires only old recipe-owned run directories; new runs hold leases and incomplete legacy runs are preserved for inspection. No runner-wide deletion or package cache purge is performed. Existing active/abandoned PostgreSQL clusters and other unrelated storage consumers require separate operator review.

## Historical telemetry aggregates and rule claim validation

The existing authorized GET /api/analytics endpoint accepts telemetry=1. Only MetricSpec definitions explicitly marked analytics=True contribute global UTC monthly sample means, minimums, maximums and counts. No source identifiers or raw readings are returned. Printer-scoped queries return unavailable/null rather than mixing station and printer samples. Missing history stays null. The normal analytics response is unchanged without the opt-in. Values represent retained samples, not time-weighted or complete month coverage. The Hub's daily retention pass also prunes existing telemetry snapshots.

The intent journal validates each persisted entry, including bounded arguments, identifiers, event cursor, status, fingerprint and uniqueness. Claims must still match a currently retained operational event, its complete rule definition and explicit authorization. Missing/changed events are denied; no security event is read with audit privileges. Demo activation before dispatch leaves an ambiguous claim rather than automatically replaying it. A full event-store epoch/restore protocol and module-specific action authorization still remain necessary; no executor is automatically enabled.

## Printer provider discovery and Enterprise event boundaries

GET /api/printers?families=1 returns an advisory extension_families catalogue for authorized clients. It describes available operations and is empty in demo mode. The API does not expose connection details from this catalogue or grant a permission through it. Camera certificate state is routed through the owning family, including when the Bambu module is also enabled. Extension printer views no longer invoke Bambu-specific auto-slot storage. An extension sync or stop failure is isolated from other families. Existing provider lifecycle implementations must still manage network isolation during demo transitions.

Extension event identifiers and field names must fit the existing PostgreSQL catalogue constraints (64 and 41 characters respectively, no hyphen in event identifiers). Enterprise append verifies that each extension kind is registered as non-security in audit.kind, in addition to the Python definition and existing SQL checks. A reviewed module-specific database-owner migration must seed its kind with security=false, writer=any, and no condition; runtime services cannot provision or reclassify catalogue entries. No generic database grant or change to the security chain is introduced. PostgreSQL filters complete extension namespaces such as `extension.printers.` directly, including events from removed modules. Partial names use the bounded history filter. The PostgreSQL integration test provisions a fixture kind as the database owner and exercises ordinary paged and newest-first reads after module removal. Migration 0006 provisions `extension.presets.export_failed` for the presets module. When a native export fails, the operational feed records the target key with warning severity. The preset payload and failure details stay out of the event. Other targets can still publish in the same build.

## Hub printer onboarding

The Hub setup page now uses the existing printer management write guard and admin network policy for contributed discovery and onboarding, using the same scan and add paths as built-in printers. The UI shows registered discovery/onboarding providers and submits opaque candidate IDs, not arbitrary network addresses or credentials. Discovery is serialized and rate limited; locked clients do not retain candidate lists. Contributed printer rows avoid the built-in mapping, certificate and connection-test controls. Native detailed live views remain deferred pending a provider-normalized UI contract. A browser integration test discovers two simulated CORE One L printers through the PrusaLink provider, selects the second by serial and checks the saved registry address.

## Explicit PC export staging and native installation contract

PC Sync exposes an exports command to list negotiated targets, and exports --target KEY stages the selected validated package in a new private local directory without modifying any live slicer profile. HTTP response limits are applied before ZIP decoding. A local NativeAdapter selects an existing trusted native directory, checks that its slicer is closed and validates native preset semantics. The installer previews create/update/conflict/deleted_locally, never adopts or overwrites an unmanaged file, preserves user edits and removals, and records a pending write receipt before changing each managed file. Ambiguous receipts fail closed for reconciliation. No new adapter is automatically installed or scheduled; actual native layouts, backup/restore UI, crash reconciliation and live conformance fixtures remain module-specific work. The generic staging command does not claim a successful native import.

## Native installation recovery

Native adapters can inspect or explicitly reconcile an interrupted receipt: the exact before hash means not applied, the exact after hash means completed, and any other content is a conflict. Reconciliation does not replay a write. Managed updates retain verified content-addressed previous versions in the local state folder; restore_previous previews or restores a previous managed version only if the current file still matches the managed digest and the slicer is closed. PC Sync keeps the previous version of each updated preset and retires superseded copies once no preset references them. Use `recover --target prusa --reconcile` to inspect an interrupted operation, or `recover --target prusa --restore NAME.ini` to preview restoring the previous version. Close PrusaSlicer and repeat with `--apply` to apply the result. These commands work offline and hold the PC Sync lock. A native adapter must hold the existing PC Sync lock and supply a locally trusted destination; process checks do not prevent an external editor from racing a file replacement.

## Authenticated low-rate station telemetry ingress

Trusted enabled features may register StationPolicy declarations for their own namespaced telemetry metrics. The station endpoint accepts only a native paired station-scoped token and an explicitly permitted paired device ID for every metric. The device cannot supply its own source or timestamp. Batches and write frequency are bounded, including across devices. The existing station RBAC route permission remains in force. Demo-mode ingress is refused. No station policy is enabled by default; an owning feature must explicitly provision paired device IDs and validate its configuration. High-rate telemetry, device firmware support and native driver integration remain separate work.

## Explicit rule executor and recovery contract

Trusted enabled modules can register ActionExecutor descriptors only for their own declared actions. The explicit dispatcher requires a caller permission check, the owning feature's current resource authorization, and positive durable audit acknowledgement before dispatch. It rechecks both permissions immediately before the action. The journal binds a claim to the original event's stable content as well as the rule definition, refuses concurrent dispatch/reconciliation, and exposes argument-free operational metadata. Explicit reconciliation discards only claimed or denied entries with current authorization and acknowledged audit; it never retries them. Legacy receipts without an event fingerprint cannot execute. The module-specific audit writer, actual action implementations, authenticated operator UI, restore epoch and scheduling integration still require review. No automatic action execution is enabled.

## Inventory export and shared usage sources

Compatible inventory transports may optionally provide a bounded CSV reader for the same authoritative endpoint. Export still applies the existing formula-injection guard, error handling and legacy endpoint fallback when the backend declares no CSV reader. Printer CSV usage exports consult the same contributed usage registry as analytics instead of treating an unknown family as Bambu. These changes reduce direct transport coupling but do not make an independent database safe: local Spoolman backup/restore, external Moonraker clients, service lifecycle and migration/identity consistency still require explicit integration. No independent backend is selected or provisioned automatically.

## Shared module maintenance and health lifecycle

Trusted enabled feature descriptors may contribute MaintenanceTask and HealthCheck records. Maintenance runs from the existing Hub watcher with a monotonic per-task cadence (five minutes to seven days), non-overlapping execution, failure isolation, live enabled-module checks and demo refusal. Each task is charged on attempt, including failures. It is for bounded idempotent maintenance only, not privileged rule execution or arbitrary scripts. Health checks return booleans and fixed public-safe labels within existing Overview groups; the normal check history sees them under namespaced stable identifiers. Callback exception payloads are not exposed. Tasks must enforce their own bounded runtime, network policy and resource permissions. Cadence is persisted by the Hub across restarts; actual feature-specific task implementations are separate requirements.

## Durable maintenance schedule

The Hub stores a bounded private maintenance-schedule.json with the last attempted wall-clock time and revision of each enabled task. It persists the attempt before invoking the callback; disk or state validation failures prevent unrecorded dispatch. A restart resumes the remaining cadence without replaying missed intervals. A backward wall-clock adjustment re-anchors the affected task conservatively for a full interval, while in-process timing uses the monotonic clock. Disabled tasks are removed from the ledger and a revision change starts a fresh cadence. Tasks must remain idempotent; a recorded attempt is not a guarantee of a completed side effect. Configuration validation checks ownership, interval and health metadata before applying modules.

## Normalized contributed printer live status

Contributed providers translate state, job, progress, ETA, layer counts and temperature readings into the bounded common status shape. The dispatcher drops unrecognized native fields and isolates failed status readers; providers must not embed sensitive data in approved job labels. Existing Bambu and Klipper responses remain unchanged. The Hub now shows a read-only live view for contributed families, without legacy slot, control or camera widgets. The event watcher routes extension connectivity through the dispatcher instead of Bambu; print transition events, native controls, per-family slot semantics and conformance with a physical printer remain future integration work.

## Contributed printer controls and observed print transitions

An extension provider may explicitly declare per-printer controls(pid) from the fixed pause, resume, stop, light_on and light_off vocabulary. Omitted, duplicate or unknown capabilities fail closed. Existing Hub authorization, stop confirmation and audit paths remain in force; the native provider must recheck state, identity and resource permissions. Extension replies are reduced to success/refusal rather than passed through. The Hub offers only declared controls. Slot operations and cameras remain separate. The connectivity watcher feeds observed common job states into the existing print-event state machine, treating the first observation and reconnection as baseline rather than fabricating transitions during gaps. Polling cannot guarantee capture of short or disconnected jobs; providers that need reliable accounting must contribute native durable usage history. No actual hardware driver has been qualified by this change.

## Prusa CORE One L

Enable the Hub printers feature. On the printer, open Settings → Network → PrusaLink and enable local access. Reserve its LAN IPv4 address. For the Hub service, set `SPOOLWARDEN_PRUSA_HOST` to that address and `SPOOLWARDEN_PRUSA_USER` and `SPOOLWARDEN_PRUSA_PASSWORD` to the printer's local login. A root-owned mode-0600 systemd EnvironmentFile referenced by a drop-in for `filament-kit.service` keeps the login outside Hub configuration and printer registry exports. Reload systemd and restart the Hub after changing the drop-in.

For multiple CORE One L printers, put the complete list in the same protected EnvironmentFile. When present, this list takes precedence over the single-printer variables. Supply a distinct reserved address and the local login for each printer. The username defaults to `maker`.

```ini
SPOOLWARDEN_PRUSA_PRINTERS='[{"host":"192.168.1.21","user":"maker","password":"replace-first-password"},{"host":"192.168.1.22","user":"maker","password":"replace-second-password"}]'
```

On the Hub Printers page, discover the **prusa** family and select the row matching the serial of the printer to add. The serial appears beside the model and in the accessible button name. Offline printers can be added when they come back online. If two addresses report the same serial, discovery omits that serial until the conflict is resolved. Discovery checks the model identifier and onboarding checks the serial again. The live view reports print state, progress, remaining minutes and nozzle and bed temperatures. A running job offers pause and stop. A paused job offers resume and stop. Commands use the current job ID. Automated fixtures cover the local protocol. Physical CORE One L qualification is pending. [Prusa network setup](https://help.prusa3d.com/article/network-connection-core-one-l-core-one-mk4s-mk3-9s_736892) · [PrusaLink API](https://github.com/prusa3d/Prusa-Link-Web/blob/master/spec/openapi.yaml)

## Contributed filament inputs

A provider may include a slots list in its full status report. Each input has a unique printable label of up to 64 characters, an optional boolean `present`, and an optional printable `material` of up to 64 characters. The Hub displays material only when the provider confirms filament is present. An invalid label, duplicate label, invalid occupancy value, or more than 64 inputs suppresses the entire slot list for that report. Slot labels are display text. They do not select inventory spools or authorize loading.

## Telemetry page storage

Once a batch fills 256 samples, the Hub stores completed pages separately and atomically publishes an index with the remaining samples. Appending reads the index and writes newly completed pages. Capacity remains global, including when the oldest retained sample falls inside a page. Queries and monthly analytics filter by the configured retention period. Daily pruning removes expired samples and consolidates surviving rows into a version 1 snapshot.

Existing version 1 snapshots open directly. A failed index publication leaves the old index and every page it references intact. The Hub owns all writes. For a file-level copy, stop the writer and capture the index together with its sibling page files. For rollback to a version 1 reader, quiesce ingestion and run the history prune before copying. Station ingestion rate limits still apply.

### Measuring a telemetry deployment

Run `python tools/qualify-telemetry.py --directory /path/on/target/filesystem` as the Hub service user. The parent directory must exist and be writable. The tool uses a temporary history, appends 20,000 synthetic samples in batches of 16, reopens the store, and verifies every retained sequence number. Set `--samples` and `--batch-size` to reproduce the intended load. Output includes samples per second, p95 batch write time, the latest-sample read time, and the time to read retained history. These measurements cover the history store. Station authentication, network latency and ingestion rate limits apply separately.

Pass `--min-samples-per-second RATE` and `--max-recovery-ms TIME` to check deployment-specific targets. The command prints its measurements and exits unsuccessfully if either target is missed. Recovery timing includes reopening the store and reading and checking the retained sequence with the operating system's caches still active.

The recovery test terminates a writer after new pages are written but before the index changes, and separately after an acknowledged batch. It verifies the full retained sequence and a subsequent append in both cases. Host power-loss qualification and sustained throughput targets depend on deployment storage and workload.

## Inspecting the operational rule queue

The first built-in alert rule covers failed slicer preset exports. A Hub administrator can turn on **Preset export failed** under **Settings → Alerts**. The Hub service presents the existing failure event as one alert naming the affected slicer. It uses the event ID for delivery and shows only the export target. The rule starts switched off and applies to the Hub feed. It requires no printer credentials or inventory write access.

Run `sudo spoolwarden alerts rules` on the Hub to inspect pending, claimed and denied actions. Add `--json` for the event cursor and structured queue entries. Each entry identifies the originating event, rule, action and status. The command reads the private journal and omits action arguments. A claimed entry may already have produced its side effect.

In the Hub, open Settings → Alerts and select **Inspect rule queue** with the settings unlocked. The page reads the same journal as the watcher. A whole-Hub restore keeps historical receipts in the source archive and starts the live queue at the restored event head. Check old claimed actions against the affected resource before taking further action.

## PrusaSlicer installation

In PC Sync, run `exports --target prusa --plan` to preview the managed changes. Close PrusaSlicer and use `exports --target prusa --install` to apply them. PC Sync locates the existing filament directory on the local computer and validates the settings in each downloaded preset before installation. Local edits and locally deleted presets appear as conflicts in the plan. Download-only staging is still available with `exports --target prusa`.

Native installation and offline recovery resolve the target through the local PC Sync slicer registry. A reviewed slicer descriptor can supply a native adapter with a matching target key and preset format, a schema version, local folder discovery, process detection and preset validation. Registering a download on the Hub alone only enables staging. PrusaSlicer and SuperSlicer have native installation targets.

### SuperSlicer

Set the local PC Sync environment variable `SPOOLWARDEN_SUPERSLICER_DATADIR` to the absolute configuration directory shown by SuperSlicer. Its `filament` folder must already exist. Run `exports --target superslicer --plan`, close the slicer, then run `exports --target superslicer --install`. Use `recover --target superslicer` with the same data directory for offline recovery. The export includes filament type, colour, diameter, density, nozzle temperature and bed temperature when available.

### Native filament export qualification

On Windows, the released PrusaSlicer 2.9.7 and SuperSlicer 2.5.59.13 executables each loaded the INI from the corresponding Hub export archive into a fresh profile and saved it again. The corresponding Linux checks used SuperSlicer 2.5.59.13 and the official PrusaSlicer 2.8.1 AppImage executable with its required runtime libraries supplied in an isolated directory. All four combinations preserved the six exported settings. The opt-in regression in `server/tests/test_native_slicer_roundtrip.py` can repeat the check with an absolute executable path in `SPOOLWARDEN_TEST_PRUSASLICER` or `SPOOLWARDEN_TEST_SUPERSLICER`. [PrusaSlicer 2.9.7](https://github.com/prusa3d/PrusaSlicer/releases/tag/version_2.9.7) and [SuperSlicer 2.5.59.13](https://github.com/supermerill/SuperSlicer/releases/tag/2.5.59.13).

## Guided inventory migration

For the Hub-managed Spoolman service using its standard local SQLite file and loopback API
origin, open **Settings → Inventory → Migrate to native inventory**. Finish active prints and
pause other tools that write straight to Spoolman before confirming. The Hub cannot identify
every independent client. Enterprise requires a backup password and fresh proof from the
built-in administrator.

The job reserves the old SQLite database against writes, backs up the Hub, captures active
and archived inventory records, and verifies each imported record and relationship. It won't
replace a native database or migrate a remote or independently managed Spoolman instance.
The original SQLite file stays intact; Spoolman-specific settings and custom field definitions
remain in its backup.

### Stock Moonraker on the old Spoolman address

For registered Klipper printers already using the Hub's direct HTTP Spoolman origin, the
guided cutover keeps their **existing `[spoolman]` URL**. No printer-side changes or restart
are required. Before cutting over, the Hub checks each printer's settings and connection,
pins its one stable private IPv4 address within the previous Spoolman allowlist, and checks
that the printers are idle. Use DHCP reservations. Routed or separate trusted printer
networks are supported if those source addresses are visible to the Hub. A TLS proxy,
port override or loopback tunnel isn't a supported automatic takeover; the job refuses
rather than changing printers to a different URL.

After verifying native inventory on loopback port 7913, the job stops Spoolman and stages
the replacement listener on the old bind and port 7912. It verifies readiness and saves the
selected backend before enabling the listener's writes. A pre-commit failure stops the
replacement before restoring Spoolman. After commit, reconcile any new writes before
reverting. A successful cutover allows stock Moonraker to reconnect on its own.

The old port is **not** a general Spoolman API: it offers the spool WebSocket, existence
checks and bounded extrusion reports, plus individual NFC lookup for explicitly opted-in readers. It doesn't expose inventory editing, listing,
exports, or the web UI. Mainsail and Fluidd use the list for their spool pickers, so a
reconnected printer with an already active spool does not prove users can choose the next
spool. Verify spool selection through the intended workflow and confirm that a short print
deducts from the newly selected spool. Also verify pending use drains after a normal
reconnect. Some Klipper add-on features need broader inventory reads. On sites without registered Klipper printers the
guided cutover leaves the compatibility listener off. The firewall and listener both
restrict access to admitted peers. IP allowlisting is not strong identity on a shared
network; don't forward port 7912 or use this endpoint on an untrusted printer network.
The optional certificate-authenticated listener is separate. Keep the full native API local.

The root CLI equivalent is `sudo spoolwarden inventory-migrate --yes`. After any failure or
interruption, keep printers paused, inspect the job log and configured `inventory_backend`,
and keep the other writer stopped. When Spoolman is still selected, preserve any staged
native database and journal files before retrying. When native is selected, keep Spoolman
stopped and use `sudo spoolwarden features apply` to restore the configured listeners. Verify
a check and actual usage deduction before returning the printer to normal service. The
compatibility listener logs accepted reports by source compatibility peer and spool ID to its
service journal; this is not a replacement for Enterprise user audit records.

## Offline inventory migration

Run `python tools/import-inventory.py snapshot.json inventory.db` against a consistent offline snapshot. The input is an object with three arrays named `vendors`, `filaments`, and `spools`. Include archived spools. Foreign keys may be supplied as nested records or explicit IDs. Matching numeric IDs, quantities, custom fields and archive flags survive import. Missing references, duplicate IDs or conflicting references roll back the entire transaction. An occupied destination database is refused. Before cutover, run `python tools/import-inventory.py --verify snapshot.json inventory.db` against the same offline snapshot. Verification opens the staged database read-only, checks SQLite integrity, and compares every ID, relationship and stored field across all three tables. A difference returns a nonzero exit status. Keep independent writers stopped until verification and cutover are complete.

## Native inventory HTTP service

Run `python -m spoolwarden.native_inventory_service inventory.db` under the inventory service account with read/write access to a migrated database. The server listens on 127.0.0.1 port 7913 by default and accepts the port override `--port`. The configuration value `spoolman_url` selects its origin for the Hub's existing HTTP client. Use a separate test configuration to validate the migration before changing live inventory writers.

The service supports vendor and filament creation, nested spool reads, archive filtering, field discovery, usage deductions and undo. Every request opens its own database connection. Concurrent updates serialize inside SQLite. The Hub can download spool and filament CSV exports through this service. Spool exports include archived stock. The files include related record IDs and names, and preserve additional record fields in a JSON column. External-client networking, coordinated production cutover and service management require further integration.

To capture the migration input from Spoolman, pause inventory writers and run `python tools/capture-inventory.py http://127.0.0.1:7912 snapshot.json`. Use the source service's actual address. The command reads paginated vendors, filaments and spools in ID order, includes archived stock, and publishes a new file after all pages pass the count and ID checks. Keep writers paused throughout capture, import and verification. Updates to existing records can leave page counts unchanged. The snapshot covers the three inventory record collections and their custom values. Retain the original Spoolman backup for service settings, custom field definitions and other source data.

A software rehearsal against Spoolman v0.27.0 captured active and archived spools, imported and verified their records, deducted filament from the staged database, restored a native backup and verified the restored records against the original capture.

## Native inventory snapshots

Use `python tools/inventory-snapshot.py backup inventory.db snapshot.db` for a consistent database copy while inventory is in use. SQLite includes committed changes still in the write-ahead log. The destination must be a new file.

To roll back an existing native database, stop its writers, retain a backup of its current state, and run `python tools/inventory-snapshot.py restore snapshot.db inventory.db`. The command checks both files before applying the snapshot through SQLite. To recover to a new database file after loss, use the backup command with the snapshot as source and the new database as destination. These standalone snapshots cover native inventory records. The Hub archive has its own backup and restore lifecycle.

## Managing the local inventory service

For a managed installation, quiesce inventory writers and stage the verified migrated database at `/var/lib/spoolwarden-inventory/inventory.db`. Give the system account and group `spoolwarden-inventory` ownership of the directory and database, with directory mode 0700 and file mode 0600. Provision the account before staging on a new host.

On 0.8.0 and later a new install is already native. Settings of the move from 0.7.x: `inventory_backend` is `native` and `spoolman_url` (written for a rollback to 0.7.x) is `http://127.0.0.1:7913`, with the server feature enabled. Run `sudo spoolwarden features apply`. Apply installs and starts the dedicated systemd unit, checks that the migrated tables answer, and then retires the old local Spoolman service. Selecting another backend on a later apply disables the native service and retains its database. Reconcile writes before changing authorities again.

Hub ZIP backups and nightly archives capture the selected native database through SQLite's online backup operation. A missing native database fails the backup. Restore checks the snapshot schema and integrity before stopping services. Restore to a host with the managed inventory unit and its private data directory provisioned. Stop independent writers before restoring. If SQLite journal files remain after service shutdown, recover the live database through SQLite before retrying.

For Moonraker on the same host, set the `[spoolman]` server to `http://127.0.0.1:7913`. The native service accepts the spool WebSocket connection and extrusion reports in millimetres. Set each filament's diameter in millimetres and density in grams per cubic centimetre before sending length reports. The service reads both values and updates the spool in a single transaction. For a printer on another host, run a second inventory process as the inventory service user against the same database. Supply a specific Hub LAN address, a server certificate and key, and a dedicated CA for authorized Moonraker clients. Each client certificate signed by that CA can check spool IDs and report consumed length for any spool. Keep the CA signing key offline. The ordinary Hub service stays on loopback.

```sh
/opt/filament-kit/venv/bin/python -I -m spoolwarden.native_inventory_service \
  /var/lib/spoolwarden-inventory/inventory.db --moonraker-bind 192.168.1.21 --port 7914 \
  --server-cert /etc/spoolwarden-inventory/server.pem --server-key /etc/spoolwarden-inventory/server.key \
  --client-ca /etc/spoolwarden-inventory/moonraker-ca.pem
```

Use your actual Hub address and issue its server certificate for the DNS name that the client will verify. Restrict access to the TLS listener to the printer hosts. On each printer host, give its TLS client a separate client-auth certificate and private key. The following stunnel client configuration keeps the Moonraker connection local and verifies the Hub name and certificate chain.

```ini
[spoolwarden-inventory]
client = yes
accept = 127.0.0.1:7913
connect = inventory.example.lan:7914
verifyChain = yes
checkHost = inventory.example.lan
CAfile = /etc/stunnel/inventory-server-ca.pem
cert = /etc/stunnel/moonraker-client.pem
key = /etc/stunnel/moonraker-client.key
```

With the tunnel running, use `server: http://127.0.0.1:7913` in the printer's `[spoolman]` configuration. The remote listener accepts the spool WebSocket, spool ID checks and extrusion reports in millimetres. The operational Hub API and CSV exports remain local. [Moonraker Spoolman client](https://github.com/Arksine/moonraker/blob/master/moonraker/components/spoolman.py)
