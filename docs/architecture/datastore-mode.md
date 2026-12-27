# Datastore mode and storage contracts

[Operator guide](../enterprise.md) · [Database identity DDL](datastore_singleton.sql)

The installation has one storage decision. A feature toggle selects functionality. It cannot select a different copy of the data. These contracts describe the transition from the current split layout to unified PostgreSQL. The initial guard release records existing layouts and enforces the boundaries below. `sudo spoolwarden datastore migrate` converts a real installation to unified PostgreSQL. A fixture demonstrating a refusal does not demonstrate that the replacement repository exists.

Emergency access in every mode requires a root terminal. Legacy break-glass and setup-code fallback files
cannot relax HTTP sign-in, even on loopback. See the [recovery commands](../enterprise.md#9-break-glass-runbook).

## 1. Select the authority

| Recorded mode | Allowed data access |
|---|---|
| `HOME` | Existing files and SQLite. Enterprise is absent. Windows Hubs always use this mode and have no root writer. |
| `LEGACY_SPLIT` | Enterprise tables use PostgreSQL. Inventory and the remaining local domains keep their existing stores. Keep both parts in backups. |
| `MIGRATING` | Only the migration holding the installation lock may change data. Other callers see maintenance. |
| `ENTERPRISE_PG` | PostgreSQL is the sole active Hub authority, including when a feature is off. Deny legacy SQLite and authoritative file opens, including reads. Refuse operations without a PostgreSQL implementation. |
| `RECOVERY_REQUIRED` | Keep data closed. Report the failed invariant. Require explicit root revalidation or migration recovery as appropriate. |

Root may recompute between the first two modes. The only forward cutover is from either through `MIGRATING` to `ENTERPRISE_PG`. Returning to files requires a separately authorized uninstall with a validated reverse export, which this release does not have. Demo follows the installation's sign-in rules, writes only through `demo.where` and remains disabled in unified mode until it has its own isolated schema.

### Root record and initial selection

`datastore_mode.record_path()` resolves the fixed path `/etc/spoolwarden-authority/datastore-mode.xml`. No environment override. Root owns the directory (0755) and file (0644), outside every restore root. All local services including the station can read it. Never store credentials there.

The checksummed fields are format version, mode, previous mode during migration, `reason`, generation, random cutover ID assigned on activation, bound PostgreSQL system identifier and database name, maximum observed epoch, transition time and release. In format 1, `RECORD_REASONS` permits an empty string in any mode and permits `sealed_source`, `cutover_row`, `cutover_unreadable`, `migration_interrupted`, `stale_dataset` or `restore_interrupted` only in `RECOVERY_REQUIRED`. Readers report the stored reason or `recovery_required` for an empty recovery reason.

Advance generation once per transition. Under the record lock, reread the record, validate the expected transition, write a temporary file in the same directory, flush and fsync it, rename it over the record and fsync the directory with `safe_fs.fsync_dir` before reporting success or unlocking. Report either sync failure with its cause. A failure after rename requires inspecting what actually persisted.

Apply these rules **in order**, only for an absent record or a valid HOME or LEGACY_SPLIT record. Root probes PostgreSQL read-only without `require_config` or a spool event.

| First matching fact | Root action |
|---|---|
| Any store has a `<store>.moved-to-postgresql` seal | Record `RECOVERY_REQUIRED` with `sealed_source`. |
| Cannot inspect settings or Enterprise directory for a reason other than absence | Report the error. Do not write a record or infer absence. |
| `database.xml` absent | Record HOME. |
| Database settings present and a row exists in `sw_meta.datastore_singleton` | Record `RECOVERY_REQUIRED` with `cutover_row`. Never infer a completed cutover from a database alone. |
| The cutover probe encounters a database error after connecting, except `psycopg.OperationalError` or a timeout | Record `RECOVERY_REQUIRED` with `cutover_unreadable`. |
| Database settings present and the row or table is absent | Record LEGACY_SPLIT. |
| Database settings present, database unreachable (including a refused connection, operational error or timeout) and no seal | Record LEGACY_SPLIT. |

A seal beside a folder closes everything in it: a guarded store is refused as `sealed_source` when it, or a folder above it inside its source folder, has a seal. A seal that cannot be looked at counts as there.

A past installation with the feature switched off still counts as installed while `database.xml` exists. Losing the record **and every seal** while the installed database is unreachable can therefore misidentify a migrated system as split. Keep those independent recovery facts safe. The guard release honors seals. Cutover later writes each seal with the cutover ID. Refuse before accessing a sealed source.

Every process, including a root process opening data, checks the record at startup and at each store open. Resolve its path each time, stat and compare inode, size and modification time with the cached entry, and parse again on change. Missing, unreadable, truncated, unknown or invalid records mean RECOVERY_REQUIRED for consumers. Do not overwrite a damaged record by treating it as absent. Only root initialization may reconstruct an absent record. A process without database credentials still enforces the local boundary.

`spoolwarden datastore show` prints the recorded mode without probing PostgreSQL and needs no `sudo`. While demo mode is on, the `datastore` commands other than `datastore show` and `datastore check-start` are refused. `sudo spoolwarden datastore establish` writes a missing record using the root rules above; it writes nothing when the facts cannot be read. `sudo spoolwarden datastore verify` is read-only. It reports the record and, except in `MIGRATING` and `ENTERPRISE_PG`, gathers the current facts and shows the root decision. After correcting the cause, `sudo spoolwarden datastore revalidate` gathers fresh facts for an existing recovery record or damaged or unreadable file. It checks for concurrent changes under the record lock and can write only `HOME` or `LEGACY_SPLIT`. It refuses a missing record, unreadable facts, seals, a cutover row, an unreadable cutover table, `migration_interrupted` or `stale_dataset`. It also refuses while a database restore's journal is there. Unlike initialization, revalidation with Enterprise installed requires a positive `DB_NO_ROW` answer (table or row absent). An unreachable database cannot clear recovery. Conversion preparation and cleanup commands (`datastore prepare-backup`, `datastore discard-rename`, `datastore discard-damaged`, and `datastore migrate`) are listed in the [operator command reference](../enterprise.md#break-glass-and-database-command-reference).

### Installation and boot order

- Share one root initializer across `modules apply`, `update-migrate run` and `recover`, restore before its first swap check, and `datastore check-start`. In apply it is the first executor action, ahead of native and metadata initialization. Preview and dry runs do no work. Recompute eligible modes after `enterprise_db` and before starting writers. Preserve migration, unified and recovery records.
- In the installer establish the record as root before service-user `library adopt` and root `firstrun new`. Surface their actual refusals. The migration branch runs its own apply and finish, then exits. Recovery and failing-unit inspection run only on nonzero exit at phase four or later. The first upgrade's old-program backup has no new guards. The new program verifies the result before using it.
- Refuse install or apply if Enterprise is missing and an earlier installation left a migration, unified or recovery record. After confirmation, `sudo spoolwarden datastore clear` removes only such a valid leftover record while `database.xml` is absent. A `sealed_source` recovery record belongs to the current installation and cannot be cleared this way. Only explicit uninstall purge removes the authority directory. Unless the record reads as `HOME` or `LEGACY_SPLIT`, `uninstall.sh --purge` first runs `enterprise/store/purge_proof.py`, which wants a verified backup or export report of this installation and cutover, outside every purged path, before anything is stopped or removed. The script hands it the same list of folders it removes; a test compares the two. See the [operator guide](../enterprise.md#proof-before-a-purge). Container startup needs equivalent initialization.
- `spoolwarden-datastore-check.service` is a root oneshot running `spoolwarden datastore check-start` with `RemainAfterExit=yes`, `WantedBy=multi-user.target` and `After=postgresql.service`. Remote layouts alone add a unit-only drop-in with `Wants=network-online.target` and `After=network-online.target`. Remove it on remote-to-local and off transitions.
- Order it before Hub, web, both inventory services, station, setup and setup-job instances and the services behind timers and paths. Those services want it and start after it. Never order it before socket or path units. During demo mode, `check-start` prints one line and exits zero without checking or writing the host record. On internal failure log the error, leave the record untouched and exit zero so boot can complete. Writers still enforce the record.

## 2. Freeze writers and publish a transition

Use the exclusive root-only `/etc/spoolwarden-authority/transition.lock` (0600). Acquire without waiting. The outer-to-inner order is helper job lock during the helper operation only, transition, printer mapping, admission, configuration save, inventory generation, record. Release the record lock after each publication before acquiring any outer lock. First use of `dataset_id` takes the generation lock directly. Non-demo rotation nests it inside `inventory._LOCK`.

The updater takes the transition lock before its idle check. Apply and update refuse during another migration. A named root child in the same operation (installer, update migration, apply or migration tool) inherits a descriptor and verifies that it holds the correct lock instead of reacquiring it. A descriptor number alone proves nothing. Without a valid inherited lock, acquire normally or refuse. Close it for all other children, especially service-user commands. Use an explicit descriptor allowlist. Services never hold the transition lock.

1. Preflight supported server version, ownership, space, extensions, locale, schema, backups, existing Enterprise data and all writers. Acquire the transition lock and publish MIGRATING with the earlier mode.
2. Stop Hub, web, both inventory services, station, webhook and background writers, helper jobs and setup socket, timers and path triggers including build, station pairing and OTA. Verify inactivity. Maintain the full list independently of the updater's shorter list.
3. Take mapping and admission locks exclusively in order. Inspect `/proc/*/fd` for every guarded directory, including temporary files awaiting rename. Stop and identify remaining holders. Before managed capture, enforce mode and seal restrictions **before opening** the legacy inventory source. A later stage guard is too late.
4. Snapshot SQLite consistently, hash authoritative files and preserve a PostgreSQL restore point. Import into isolated staging with per-domain restart journals. Check counts, canonical digests, foreign keys, sequences, audit continuity, artifacts and semantic reads. Publish the validated binding and seals only after every domain passes. Restart in dependency order and verify old data stays closed. Retain old sources offline and read-only until retention expires.
5. On interruption, boot check and migration resume both try the transition lock without waiting. A live holder keeps control. Otherwise roll back staging and restore the earlier mode if activation has not crossed the irreversible boundary. When uncertain or past that boundary require recovery. After the point of no return, record `RECOVERY_REQUIRED` with `migration_interrupted` and follow migration recovery. After any accepted PostgreSQL write, recover PostgreSQL or reverse-export under a freeze. Never resume a stale file writer.

## 3. Bind connections and reject stale copies

[The singleton definition](datastore_singleton.sql) is shared by fixtures and the future cutover migration. The owner seeds one row at activation. Include its schema and data in backup and restore. Alongside existing role, flags, server version, encoding and schema checks, validate each new PostgreSQL connection, including explicit targets.

1. Match `current_database()` and the cluster system identifier against the record. Where `pg_control_system()` is unavailable to the role, use the database name and both remaining checks. Never broaden service privileges for this probe.
2. Require exactly one singleton with the recorded cutover ID and generation. A missing row, wrong binding or mismatched identity requires recovery.
3. Require database epoch at least the recorded maximum. A lower value, including after asynchronous failover, requires recovery and explicit confirmation before root rebinds.

Only in ENTERPRISE_PG, increment the epoch at Hub start, every 60 minutes on a dedicated Hub thread independent of the Enterprise scheduler, and immediately after each successful product dump of the bound source. Include nightly, manual, pre-upgrade, pre-migration, pre-restore and default drill dumps. Match the database and cutover row for implicit and explicit connections. A drill dumps the live source before creating its target. Never raise the throwaway target. A supplied dump creates no new dump or raise.

Use a separate writable transaction through `sw_service_w` on the Hub or `sw_helper_w` or `sw_owner` for root. Only these roles may execute the increment-only function. Readers have SELECT only. No service directly updates the singleton. Keep the dump snapshot read-only. Never raise through `sw_backup`, `sw_helper_r` or a read-only transaction.

A raise that finds the database behind the record asks the root helper to check (`datastore_mark_stale`, no arguments). Root reads the database itself and, only when it is older than the record, writes `RECOVERY_REQUIRED` with reason `stale_dataset` under the record lock. `datastore revalidate` refuses that record.

`sudo spoolwarden datastore export-legacy DIR` writes an `ENTERPRISE_PG` Hub's data into `DIR` as local files with a signed report, under the transition lock with the writers stopped; `--check` compares a folder with its report. It changes neither the record nor the database. See the [operator guide](../enterprise.md#exporting-a-postgresql-hub-as-local-files).

`sudo spoolwarden datastore rebind [--database NAME] [--yes]` takes a `RECOVERY_REQUIRED` record back to `ENTERPRISE_PG` (`datastore migrate --resume` does so too, for a `migration_interrupted` record when the cutover row exists). It also takes an `ENTERPRISE_PG` record whose database was renamed, when the database under the new name has the record's cluster and cutover ID. It needs the record's binding, checks the cluster's system identifier and the cutover ID, refuses a standby and a database whose minimum release is newer than the program, shows the server, port and database, and asks. It binds only a database that still has the epoch and generation it showed. It then raises the database epoch above both the database's and the record's, writes a changed database name to `database.xml`, and writes the record with the cutover row's generation. It takes no epoch. A restore that swapped a database in uses the same function (`datastore_rebind.bind_above`), which also accepts another cluster's identifier and writes this host's. With `--archive FILE` it binds a separate database that a backup was loaded into after `datastore migrate-schema`, on a remote server, and the record's own database may still exist (`docs/enterprise.md`, "Restore into a database on a remote PostgreSQL server").

Root copies the committed value directly or through a dedicated helper operation requested by the unprivileged caller. Read the bound database independently, recheck the binding under the record lock and retain the maximum. Ignore caller-supplied numbers. Root callers must work while the updater has stopped the helper socket. A failed raise or copy leaves an “epoch not recorded” warning naming affected backups until a successful copy. An external copy since the last raise can escape detection for about an hour at healthy cadence, longer if raises fail.

### Database installation boundary

Install `sw_meta.datastore_singleton` once in a caller-owned transaction after creating the roles. The SQL uses default role names. For custom remote roles, apply the existing migration renderer (_substitute_custom_roles) before execution. The schema owner seeds `singleton_id = 1` with a nonblank `cutover_id` and positive `generation` and `epoch`. An empty table cannot satisfy a connection check. Register the table in the data, row-security and dump manifests before enabling the gate. Apply the same DDL to disposable fixtures and migration. The table owner `sw_owner` owns the fixed, no-argument function `sw_meta.raise_datastore_epoch()` to avoid granting another role direct table update rights. Verify forced row security, denial of service updates and deletion, and denial of `sw_meta.raise_datastore_epoch()` to every read role. Exercise concurrent increments and a missing row. A read-only transaction must never be treated as a successful raise.

## 4. Select repositories, enforce sign-in and report refusals

`datastore_mode` supplies the common decision even to processes without plugins. Extend `StorageProvider` and its health response to agree with it. Keep the native service as the sole inventory HTTP implementation. Share domain operations across database adapters, use parameterized queries and scoped roles, and preserve units, decimal precision, identifiers, timestamps and search semantics. Printers never connect directly to PostgreSQL.

Guard every authoritative file writer and SQLite open before side effects. Include temporary files that become authoritative on rename, preferences updated by reads, initialization, cleanup, and recovery. Bootstrap files may contain only what must be available before opening the database. Retain the last known good network policy for recovery. Never read a cache, an export, offline backup or pending event as an alternate authority.

- Keep settings together initially. At repository migration move ordinary settings into PostgreSQL and retain startup facts such as database configuration presence, inventory selection and port locally. Migrate profile builds and library versions too. Choose binary columns or large objects using measured payload sizes.
- Guard push keys, webhook secrets, OAuth state and integration credentials until the secret store takes ownership. Setup codes, lockouts, trusted devices and the web passphrase stay local pending their separate recovery design. The backup password remains local.
- The records of unfinished and recent saves (`<state>/intake-saves`, guard code I30, `inventory/save_records.py`) are read and written by the Hub process only. Each `<key>.xml` ends with its checksum. `<key>.tag` marks a record that reserves a tag, so a tag check reads those records alone. Finished records are removed after 30 days and their keys stay in `finished.txt`. The mark in the spool's own payload, not the record, decides whether a spool exists. A damaged record is set aside and shown in Checks.
- `ENTERPRISE_PG` has no place for these records yet. There the Hub offers no save ids, refuses a save that carries one before any write, and leaves existing files untouched. `MIGRATING` and `RECOVERY_REQUIRED` refuse, and the unfinished saves go on when the mode is healthy again.
- In `HOME` without sign-in the web unit asks the Hub for exactly two actions, `POST /api/web/add` and `POST /api/web/open` (`middleware.WEB_SAVE_ROUTES`). The Hub takes them only with the web unit's own pairing, from a loopback address and without a forwarding header, while the `web` feature is on. An unreachable or older Hub is a refusal, never a direct write. In the other modes that unit writes as before, under the same guards.
- The audit spool may buffer events during a genuine outage. It never authorizes a data mutation or serves reads. Drain only into the verified bound database. Never convert an identity or mode refusal into a buffered success.

### File exceptions in ENTERPRISE_PG

The web unit's database role (`web_r`) has no write access, in any mode. Two of its stores therefore stay files in
`ENTERPRISE_PG` (`datastore_mode.PG_FILE_EXCEPTIONS`); every other file store is refused there.

| Code | File (web unit's folder) | Why it stays a file |
|---|---|---|
| O18 | `events-outbox.xml` | The hand-over queue of the web unit's `spool.*` events and its own denials (`web/event_outbox.py`). It must take an event while the Hub or the database is away, which a table written only through the Hub cannot. |
| O19 | `events-outbox-rejected.xml` | The items the Hub refused for good, kept for the owner beside the queue. |

Limits and rules:

- A transport queue, never an authority. The event's authority is the Hub's event log in PostgreSQL. Nothing reads the
  queue as history, and it is never imported, restored or migrated into the database.
- At most 500 items (`MAX_ITEMS`; the oldest non-security item is dropped first) and 7 days (`MAX_AGE`); each drop is
  logged. The rejected file keeps the newest 100 (`MAX_REJECTED`). Both are 0600, written atomically under
  `events-outbox.lock`, never through a symbolic link; an unreadable queue is set aside as `.unreadable`.
- The sender posts batches of up to 100 to `POST /api/events/web` (the web unit's pairing only). The Hub stores each
  event in its own committed transaction before it answers (`PgEventStore.write_many`, never through the audit spool),
  and the sender removes an item only after an answer with `ok` and a positive id for every item. Anything else leaves
  the items queued.
- A repeated hand-over (a retry after a lost answer, a partly stored batch, or a resend racing its first try) does not
  create a second event: the Hub answers an event it already holds (same time, kind, severity, subject, actor and
  values) with the stored id. One hand-over runs at a time in the Hub process, and the check reads the primary.
- The guard still applies to both codes: `MIGRATING` and `RECOVERY_REQUIRED` refuse, and a seal beside either file
  closes it. A cutover must not seal them.

Four more stores stay protected files in the settings folder (`/etc`). The Hub and root read and write them directly,
with no database copy: they must work before the database opens and while it does not answer. They have no guard code
and are not in `PG_FILE_EXCEPTIONS`.

| Store | File | Why it stays a file |
|---|---|---|
| Setup code | `setup_code`, `setup_code.plain` | Lets the owner into the setup page when the database cannot. Root only. |
| Setup lockout | `setup_lockout.xml` | Counts wrong setup codes; the limit must hold with the database away. Root only. |
| Trusted devices | `setup_trusted.xml` | The browsers the setup page trusts, read before any database work. Root only. |
| Passphrase | `web_passphrase` | The web sign-in passphrase, readable by the Hub. |

### Hub settings: bootstrap files and database

`config.xml` and `config.json` hold the whole of the Hub's settings in `HOME` and `LEGACY_SPLIT`. In `ENTERPRISE_PG`
they hold only the bootstrap keys below. Every other key is one document, the `settings` row of `ops.hub_document`
(`config.split_bootstrap`). A key stays in the files when it is read before the database is open, or by a process that
has no database role.

Keys that stay in the files:

| Key | Read by | Why it stays |
|---|---|---|
| `port` | Hub listener, the command line's look at the running Hub, port changes | The listener port. |
| `log_level` | Every unit at its start | Logging starts before anything else. |
| `modules` | Every process: whether Enterprise applies and whether its database is used at all | Decides whether the database is opened. |
| `inventory_backend` | Unit and apply decisions | Inventory selection. |
| `inventory_url` and its older name | Inventory clients | Inventory selection (one value under two keys, `config._with_inventory_urls`). |
| `native_moonraker` | The listener takeover and its rollback | Inventory selection, written with it at the move. |
| `station` (all of it) | The Weigh Station unit | Its user has no database role. |
| `web.port` | The web unit's listener, the apply | The listener port. |

Keys kept in the database:

| Key | Holds |
|---|---|
| `server_name` | Display name of the Hub. |
| `model`, `reads_per_day` | Label reading model and its daily limit. |
| `locations`, `placement` | Storage places and the placing rules. |
| `printers`, `auto_remap` | Printer entries of old layouts and slot re-mapping. |
| `library` | Profile library address and schedule. |
| `web.public_url`, `web.push`, `web.lan`, `web.public_changes`, `web.printer_changes` | Web app settings, all but its port. |
| `remote` | Remote access. |
| `orders`, `tag_sources`, `slicer_printers`, `presets_orca`, `presets_orca_nozzles` | Orders file, extra tag readers, slicer and preset choices. |
| `intake`, `local_intake`, `label_reader` | Label intake, the local reader and correction sharing. |
| `web_instructions`, `appearance` | Page text and the default theme. |
| `events` | Event retention. |
| `security`, `trusted` | Security settings: wrong setup codes allowed, the connector sign-in's limits, the network announcement and the like; and the days a computer stays trusted. |
| `inventory_printer_edits` | Whether printers may change inventory through the listener. |
| `inventory_reader_only` | Whether a tag reader admitted by its address only looks up. |
| `backup`, `updates`, `telemetry`, `operational_rules`, `print_management`, `setup` | Settings of those parts. |

A key not named here is kept in the database.

How each database key is changed (`setting_keys.KEYS` and `setting_keys.OTHER_WAYS`; a test fails on a key with no
way):

| Keys | Changed with |
|---|---|
| `server_name`, `model`, `reads_per_day`, `appearance.theme`, `inventory_printer_edits`, `inventory_reader_only`, `backup.keep_days`, `setup.hosts`, `web.public_url`, `web.public_changes`, `web.printer_changes`, `intake.reader`, `intake.history_keep`, `local_intake.url`, `local_intake.tier`, `label_reader.share_corrections` | `config set`, the menu `config`, the setup page |
| `security.require_code`, `security.code_tries`, `security.passphrase_required`, `security.login_tries`, `security.connector_days`, `trusted.days` | `config set`, the setup page under Settings > Security |
| `locations`, `placement` | `spoolwarden locations` |
| `printers` | `spoolwarden printer` |
| `intake.model` | not used; the label model is `model` |
| `web.lan` | the Hub page, Settings > Security |
| `print_management.draining` | `spoolwarden print-management drain` and `print-management end-drain` (`config get` shows it) |
| `web.push`, `security.private_only`, `security.mdns`, `remote.hostname`, `remote.email`, `remote.acme_window`, `library.url`, `library.schedule`, `orders.file`, `tag_sources`, `slicer_printers`, `presets_orca`, `presets_orca_nozzles`, `auto_remap`, `intake.tare_hints`, `local_intake.repo`, `local_intake.api`, `local_intake.token_file`, `web_instructions`, `events.keep_days`, `security.device_idle_days`, `updates.schedule`, `updates.repo`, `updates.api`, `updates.token_file`, `telemetry.humidity_history`, `operational_rules`, `print_management.profile`, `print_management.extensions` | `config set` only (`events.keep_days` is refused where a saved Enterprise policy decides it) |

Rules:

- `config.load()` and `load_raw()` give both halves together. A file's value of a database key is not read, so an old
  file cannot replace a setting or stand in for the database.
- A database that does not answer raises `moved_store.Unreachable`. It never reads as default settings. An absent
  `settings` row means no value is stored only where nothing was saved yet. It is refused when the files hold the
  bootstrap keys only (the marker `.settings-in-database`, written by the first save into the database) or still hold a
  database key.
- With that marker, `MIGRATING` and `RECOVERY_REQUIRED` refuse a read or save of the settings.
- A service that cannot read the database starts on the file keys and the last known copy
  (`config.load_for_start()`, `settings-last-known.json`): `server_name`, `web.public_url` and `web.lan`, no secret.
  A save writes the copy in the settings folder, a start that reads the database writes one in the service's own state
  folder, and the newer one is used. No save reads it. The sign-in page takes its home ranges from it during an
  outage. Such a service ends once the settings read again, and systemd
  starts it with all of them.
- `config.load_bootstrap()` is for a caller that needs file keys only and must not wait for the database: in
  `ENTERPRISE_PG` it gives those keys and nothing else.
- `config.save()` writes the database row and the files in one call, and commits the row after the files are written.
- Secrets are not settings; they are in the secret store or in the protected files named above.
- The web unit reads the row under `web_r`, which sees no other document.
- Existing file values are not copied into the database by these rules. The move's import does that.

### Authentication decisions

Evaluate both startup snapshots and per-request reads. In ENTERPRISE_PG, MIGRATING and RECOVERY_REQUIRED consult database policy (`multiuser_login`) independently of feature settings. A missing policy yields 503 with a reason. Never serve an unauthenticated network request through a recovery override. In unified mode, emergency access is restricted to local root CLI or the console on the Hub. Test the login overlay and the network fallback independently.

In LEGACY_SPLIT use the same policy if loading settings fails or returns no `modules` key (returning HTTP 503 with `ent_db_unavailable` when policy cannot be read). An explicitly readable off setting remains compatible during the split period. Network recovery through an override file is refused in every mode. HOME retains existing sign-in behavior. While the Enterprise module is off and the database mode does not force sign-in, no proxy is trusted: the Hub does not read `X-Forwarded-For` and uses the direct peer address. Legacy override files (`break-glass.xml` and `setup_code_fallback`) are ignored in every mode. Exercise missing, damaged and keyless settings both before and after startup. Compare with a real, explicit split-mode disable that keeps `database.xml`.

| Decision surface | Required behavior |
|---|---|
| Startup route set, `/api/info`, Enterprise login through logout, approver eligibility, alert and spool audit scope | Derive availability and login state from the same mode decision. Never advertise open access because the feature list disappeared. |
| API device caller, legacy device eligibility, global admin allowlist, security alerts, PC multiuser and provider sync | Preserve policy at request time. Keep ordinary user role and step-up checks unconditional after authentication. Apply the mode-derived Enterprise condition to the custom provider path only. |
| User and service-account bearer verification, Enterprise-only web access, helper factors, local session creation, code exchange and certificate administration | Preserve refusals. Distinguish invalid credentials from unavailable policy. Return 503 for unavailable policy. |
| Web login, intake, audit history, admin scope and connector tools | Apply the same authentication and scope before either a local or a proxied operation. Routing and actor labels confer no permission. |
| Setup LAN checks, unlock, state, code grant, proxy, console auth and directory provisioning | Preserve network policy, store checks, session suppression and admin requirements. Distinguish authentication fallback from network reachability. |
| Console tabs and plugins | Enforce audit, inventory, history, reports, alerts, analytics, jobs, trust, webhook, workbench, environment and kiosk scope. Check the display-pairing allowlist separately from grant invalidation. |
| Helper request mode, code fallback, module downgrade and fresh proof | Re-evaluate before acting. For a verified archive without an Enterprise dump that would disable Enterprise, keep the built-in administrator requirement with `with_host_files=false`. Host-file restores already require it independently. |
| Helper service-account creation | Under multi-user login, reject an ownerless account with 400. Refuse unavailable policy with 503 before writing. |

Reject settings changes that disable Enterprise in MIGRATING or ENTERPRISE_PG before saving, through the CLI, menu, mode selection, setup or helper. Use `modules.ModuleError`. An absent record permits the initial configuration check only. For an already saved off value in unified mode, the database-off executor logs and skips carry-back and cluster shutdown. **Proposal pending approval:** leave planning unchanged and have Apply and Checks warn about disabled database maintenance, directory sync, egress timers and drop-in, and the scheduler. This does not change storage authority.

### Availability and errors

Define `DatastoreRefused` directly under `Exception` in core, outside the Enterprise store package. Propagate it through event append, webhook enqueue, setup and helper boundaries, worker settlement, maintenance and module probes. Catch it explicitly at startup migration, mapping recovery and webhook worker initialization so diagnostics remain reachable. Never reuse a cached store decision after refusal. The native listener refuses reads and writes during migration or recovery and in unified mode until a verified repository exists. Retain the native 503 and reason through the Hub API and setup wrapper. Usage settlement records the reason.

Show a Checks row in every mode with generation, reason and one recovery action, even if the feature is off. Expose mode and reason through `sudo spoolwarden status` and `/api/health`. If policy is unreadable, authenticated routes including health return 503 with the reason. The web unit's `/health` always returns 200 and body `ok`, with mode and reason in response headers. Do not infer storage readiness from that body. The public package route returns 200 if installed and 404 otherwise. A valid guarded station pairing request refuses before persistence. A remote station reads status via the Hub.

| Reason | Operator message | Action |
|---|---|---|
| `record_missing` | The database mode record is missing. | restart the Hub, or run `sudo spoolwarden modules apply` |
| `record_unreadable` | The database mode record cannot be read or is damaged. | run `sudo spoolwarden datastore verify`; once the cause is fixed, `sudo spoolwarden datastore revalidate` |
| `identity_mismatch` | The database does not match this Hub's recorded identity or generation. | run `sudo spoolwarden datastore verify` and follow what it says |
| `stale_dataset` | The database is an older copy than the one this installation last used. | run `sudo spoolwarden datastore verify` and follow what it says |
| `sealed_source` | This store's content has moved to PostgreSQL. It is sealed. | use the verified target: this store has moved to PostgreSQL |
| `cutover_row` | The database holds a cutover row, but this installation's record does not say `ENTERPRISE_PG`. | this installation was moved to PostgreSQL and its record was lost: `sudo spoolwarden datastore verify` shows the facts; revalidate refuses while the row exists |
| `migrating` | The database is being moved (maintenance window). | wait for the move to end. Once the run has stopped without ending, the status, the pages, `datastore show` and a refused command say `conversion_stopped` and the command that ends it |
| `recovery_required` | The database mode needs a check by the owner before anything is written. | `sudo spoolwarden datastore verify` shows the facts; when they are right, `sudo spoolwarden datastore revalidate` |
| `cutover_unreadable` | The Hub could not check whether PostgreSQL contains a cutover row. | check the database roles and the cutover table, then run `sudo spoolwarden datastore revalidate` |
| `migration_interrupted` | A conversion to PostgreSQL stopped and has to be resumed or abandoned. | end the migration with `sudo spoolwarden datastore migrate --resume` or `--abandon`; `datastore revalidate` refuses this record. The advice names the command that works: `--resume` once the database is activated, `--abandon` when the sources no longer match the conversion's copy, and both only when the boot check could not tell. |
| `restore_interrupted` | A restore of the database is not finished. | The only ways on are `sudo spoolwarden restore --resume` and `sudo spoolwarden restore --abandon`. A restore of the database writes this before its first rename and keeps the mode it began in; resume or abandon writes the final mode after its own checks. Updates and removal refuse, as do `datastore revalidate` and `datastore rebind`. |
| `enterprise_starting` | Enterprise is being switched on. The Hub is back when that has finished. | wait a few minutes, then load the page again; if it stays, run `sudo spoolwarden modules apply`. Said while a run holds the `switch-on-running` mark beside the record (or the page wrote it under five minutes ago, this boot), in place of `recovery_required` and of the database-unavailable sentence, in every healthy record state. The page's switch and `modules apply` write the mark; a run that ends well removes it, a failed one leaves it as stopped. It changes the sentence only: the database stays refused, and the events of that time wait in the audit spool. |
| `enterprise_unfinished` | Switching Enterprise on did not finish. | run `sudo spoolwarden modules apply`. Said when the switch-on mark is left by a failed or killed run or by a reset; the mark is gone after a run that ends well or saves Enterprise off. |

For an installation-wide recovery record, `RECORD_ACTIONS` uses the corresponding action above except for `sealed_source` and `stale_dataset`. For `sealed_source`, `sudo spoolwarden datastore verify` lists the seals. When an older record was put back on a Hub that had moved to PostgreSQL, `sudo spoolwarden datastore migrate --resume` mends it. `datastore revalidate` refuses while a seal exists. With a seal in a store folder under a `HOME` or `LEGACY_SPLIT` record, `/api/ready` answers 503 with `RECOVERY_REQUIRED`, `sealed_source` and this action before any restart of the check unit. For `stale_dataset`, `sudo spoolwarden datastore verify` shows the facts; when this database is the intended one, run `sudo spoolwarden datastore rebind`.

Keep diagnostic wording consistent on the Hub page, phone web app, Android and CLI. Only the local administrative tools may change the binding. Client interfaces display the recovery action without gaining root capabilities.

### Status for the interfaces

One versioned projection (`datastore_status.py`) answers `datastore show`, `status`, `GET /api/datastore-status` (paired devices and web sessions with the right to see the Checks), its web unit twin `GET /intake/api/datastore-status`, and the setup console's `GET /setup/api/datastore-status`.

The conversion publishes its last durable checkpoint in `/etc/spoolwarden-authority/datastore-status.json`, mode 0644 root: every account reads it and only root writes it. It is replaced atomically, is at most 4096 bytes and holds exactly these fields:

| Field | Content |
|---|---|
| `format` | 1. A file of any other format reads as unavailable. |
| `run` | The run ID, or empty when no run has published. |
| `phase` | Empty, `freeze`, `snapshot`, `import`, `check`, `seal`, `activate`, `archive`, `finished`, `abandoning` or `abandoned`. |
| `done`, `total` | Imported domains of all domains during `import`, else null. |
| `observed` | When the checkpoint was written, UTC. |
| `mode`, `generation`, `reason`, `action` | The mode record at that time; it follows the next record write. |
| `cutover` | The first 16 hex digits of the SHA-256 of the record's cutover ID, or empty without one. |
| `backup_at` | When the backup the conversion verified was made, in epoch seconds, or null. |
| `components` | `inventory`, `listener`, `schema`, `privileges`; all `unchecked` in the file. |

`finished` and `abandoned` are written only by the step that ends the run and are never inferred from the mode. A checkpoint that cannot be written, or that no reader would take, is logged, leaves the file as it was and does not stop the conversion. `snapshot` is written when the copying starts, `check` covers the whole check of the import, and `abandoned` is written before the run file goes. A `migrate --resume` that finds nothing left writes the end the file lacks; `--abandon` writes only the end of an abandoned run, or of one in a file mode. A damaged file, one of another format, one with `done` above `total`, or one whose generation or cutover is not the record's gives `"progress": "unavailable"`. A record write takes along only the file of the record just before it.

**A run that ended without finishing or abandoning.** The commands that carry a run on exclude each other with `datastore-run.lock` beside the record (0600, root): a second one is refused while it is held. The process carrying the run on also holds a lock on the record's folder, the sign readers look for; any account can take that one, so it never refuses a command. The kernel drops both with the process. When the run file or an unfinished checkpoint is there and nobody holds the lock, the reason is `conversion_stopped` and the action names the word that goes on. A recovery record, and a readiness reason that says the database does not answer or is not the bound one, stay as they are.

A reader overlays the live record, and in `ENTERPRISE_PG` the answer of `/api/ready`, on the checkpoint:

| Field | Content |
|---|---|
| `format`, `available`, `mode`, `generation` | See below for `"available": false`. |
| `reason`, `message`, `action`, `action_id` | All empty when healthy. |
| `progress` | `none`, `available` or `unavailable`. `run`, `phase`, `done`, `total`, `observed` and `observed_age_s` come with `available` only. |
| `observed_age_s` | Seconds since the checkpoint was written, never below 0. Clients show this, not `observed`. |
| `backup_age_s` | Age of the last backup in seconds, or null. |
| `components` | `ok`, `failed` or `unchecked`, following the order of the readiness check. An external inventory is `unchecked`. |
| `busy` | Present, and true, only when the Hub did answer that its database is busy. The reason is then empty or `hub_unanswered`, and the Hub's own screens say busy, try again. |

**The public answer.** A caller without the right to see the Checks, and any caller with a token when no sign-in can be read (the record is not healthy, or the database does not answer or is not the bound one), gets exactly `format`, `available` (false), `mode`, `reason`, `action` and `action_id`: what `/api/ready` tells anyone, and nothing more. All three routes send it, the setup console to the home network only. A request without a token stays 401. A status request has one limit for its whole wait, 2.2 seconds, below the web unit's 2.5. A lookup that is later says `database_unreachable`, or another refusal, only when the running readiness check or one at most 10 seconds old does, and otherwise `hub_unanswered`. The setup console checks the caller's address and the Host name before it asks anything, from the files alone (in `ENTERPRISE_PG` from the last known copy, and behind a proxy of the last known network policy by the forwarded address). A role without the right stays 403 while its rights can be read. The web unit sends the Hub's public answer without its own sign-in, and the Hub's refusal of the unit only after it; a sign-in of its own that does not answer in time or cannot be read gives `hub_unanswered`. A file mode with a seal beside its stores is told as `RECOVERY_REQUIRED` with `sealed_source`, as `/api/ready` tells it.

A client translates with the catalogue keys `datastore_status_reason_<reason>`, `datastore_status_action_<action_id, with . as _>`, `datastore_status_phase_<phase>` and `datastore_status_unavailable`. The `action_id` is the reason code, except `migration_interrupted.resume`, `.abandon` and `.database` for the advice that names one command, and `record.sealed_source` and `record.stale_dataset` for an installation-wide recovery record. The texts carry `{command}` (the command name) and, for `inventory_unavailable`, `{unit}`: the client fills the first with the product's command and the second with the answer's `unit` field, which only that reason has (the public answer too).

The status alone adds these:

| Action id | Operator message | Action |
|---|---|---|
| `hub_unanswered` | The Hub did not answer. | run `sudo spoolwarden status` on the Hub, start the Hub if it is stopped, then look again |
| `conversion_stopped` | The move to PostgreSQL stopped before it ended. | go on with `sudo spoolwarden datastore migrate --resume`, or end it with `--abandon` |
| `conversion_stopped.resume` | The move to PostgreSQL stopped before it ended. | go on with `sudo spoolwarden datastore migrate --resume` |
| `conversion_stopped.abandon` | The move to PostgreSQL stopped before it ended. | end it with `sudo spoolwarden datastore migrate --abandon`, then start a new one |

The readiness check adds these reasons to the ones above:

| Readiness reason | Operator message | Readiness action |
|---|---|---|
| `database_unreachable` | The database does not answer. | check the database connection and run `sudo spoolwarden datastore verify` |
| `database_unreachable.local` | The database does not answer. | run `sudo spoolwarden enterprise db start` |
| `database_binding_mismatch` | The database that answers is not the one this installation is bound to. | run `sudo spoolwarden datastore verify` and follow what it says |
| `schema_mismatch` | The database schema does not fit this release. | update this Hub, or finish the database update: sudo spoolwarden update |
| `privilege_missing` | The Hub's database account lacks rights it needs. | rights of the database were changed: run `sudo spoolwarden modules apply` |
| `restore_pending` | A database restore is unfinished. | finish the restore: sudo spoolwarden enterprise db restore --resume (or --abandon) |
| `write_unavailable` | The database takes no writes. | the database takes no writes: make it writable (a standby or a read-only setting) |
| `listener_pending` | The printer listener has not yet taken the new settings. | wait a few seconds for the printer listener to restart with the new settings; if it stays pending, run `sudo spoolwarden modules apply` |
| `inventory_unavailable` | The inventory service does not answer. | check `systemctl status filament-kit-inventory.service` and run `sudo spoolwarden datastore verify` |

## 5. Commit inventory mutations and receipts together

The target contract covers Bambu job settlement, Moonraker length usage, reversal of a debit, measurement and station or intake spool creation. Today an inventory debit and the later Hub usage entry are separate. A lost response can look like failure even after a successful write. A usage log, a pending undo file or a provider's print history cannot prove whether the native mutation committed.

**Identity.** Carry a stable `Idempotency-Key` on native mutation requests, including the compatible spool usage endpoint. Generate and durably retain the operation ID before the first send. Keep it across restarts, automatic retries and source cutover. Scope uniqueness by installation, authenticated producer and operation ID. The producer is a durable principal or paired-device identity that survives credential rotation. Preserve both namespaces across cutover. Bind the receipt to operation kind and a canonical digest of target, normalized quantity and unit, relevant options and original debit ID for reversals. Reusing a key with a different intent is a conflict. Two legitimate equal amounts need distinct IDs. Never derive identity from amount, IP address or arrival time.

**Persistence.** Production admission receipts require a job and admission context and allow held or admitted outcomes. Only their tombstones carry uncertainty. Inventory needs operations without jobs. Use a separate shared inventory receipt relation for all adapters, with a unique scoped key, request digest, result identity, committed outcome, response and ledger reference. Keep a durable lookup after compaction. Never reuse an admission outcome as proof of an inventory debit.

1. Authenticate and authorize every attempt, including replay. Check mode and binding. Look up the scoped key before changing anything. On a match return the recorded result, first checking for unfinished tag linkage on spool saves. Reject a conflicting digest without mutation.
2. Serialize competing claims on the unique key. Within one PostgreSQL transaction, lock affected inventory, validate preconditions, apply the domain change, append the usage ledger and required audit evidence, and finalize the receipt. On a race, the losing caller reads the winner's result. A rollback leaves no accepted change or completed receipt.
3. Acknowledge only after commit. On disconnect after sending commit, report `uncertain` and retain the key. Resolve against the verified authority before retry. An unavailable lookup, an unresolved prior transaction or an uncertain tombstone cannot authorize another debit. Resume the same key only when a rollback or authoritative absence is established under serialization. A retained tombstone must prevent reapplication even if the full response has expired.
4. Replay spool creation by save ID. Return the same spool and resume any missing tag link against it. Commit creation and its pending-link intent together. Lock the pending intent before resuming. Verify the existing assignment, stop on conflicting ownership and finalize the link once. Replay returns the same creation result and current link status. Keep automatic phone retries on the same save ID. For undo, bind a single credit to the original debit and reject a second reversal under another key.
5. Drain or reconcile outstanding attempts under the freeze. Migrate receipt identities, results and tombstones, or seal the old authority before accepting target writes. Sealing prevents new source writes but cannot prove absence of a previous debit. Keep ambiguous attempts blocked until reconciled. Never replay blindly across the boundary.

Adapters retain their own evidence for job identity, tool use and quantity. A compatibility client that provides no stable identity cannot claim repeat safety after a lost reply. It needs durable upstream correlation or reconciliation before resubmission. The Klipper observer records the job without billing again.

Before implementing the repository, confirm the usage settlement producer, its key source and its response fields with the usage-settlement owner. The fixtures below apply unchanged.

### Negative fixtures for the inventory repository

Use a fresh installation namespace, producer P, spool S with 100 g remaining and no prior receipts unless stated. Query the durable inventory, ledger, audit and receipt state after each attempt. Run the same shared checks with each adapter's own source events.

| Input or fault | Required observation |
|---|---|
| Concurrent P/K1 debits of 3 g, then a replay after restart | 97 g, one committed debit and one receipt. All completed calls return the same result. |
| Seed a successful 3 g P/K1 debit. Send P/K1 with 4 g or another target | Conflict, unchanged state. A new P/K2 debit of 3 g leaves 94 g. |
| Failure after mutation before receipt, then retry | Rollback to 100 g with no accepted ledger entry. Retry commits once. |
| Drop reply after commit, then make lookup unavailable | Uncertain. No new debit. Restore access and resolve to 97 g from the original receipt. |
| Seed a successful 3 g P/K1 debit. Reverse it with P/U1, replay P/U1, then attempt a second reversal with P/U2 | 100 g and one reversal. No second credit. |
| Measure to 80 g, then debit 3 g, then replay the measure | Return the original measurement result. Current balance stays 77 g. |
| Simultaneous station or phone save retries after link failure | One spool ID. A retry attaches the intended tag once. A conflicting tag is never overwritten. |
| Retained uncertain tombstone or unresolved source debit at cutover | No write on either side until reconciliation. A migrated committed receipt returns its prior result. |
| Same amount from separate authorized jobs, or from separate tools | Each distinct identity counts once. Verify length conversion separately from weight and forbid a second debit by the observer. |

## 6. Restore only to a verified target

Establish the mode at entry. Check backup integrity, format and target compatibility before replacing any directory. Enterprise dumps require Enterprise already configured. In ENTERPRISE_PG reject pre-cutover and modeless archives before swap. New-format archives record mode, cutover ID and epoch. A pre-cutover return requires the authorized reverse-export path.

Inside the existing pre-swap database check, read the destination cutover row with live credentials. Use the archive's `database.xml` target if `--with-host-files` will install it, otherwise the live destination. Never take database credentials from an archive. Refuse an unreadable target or a pre-cutover dump over a bound database. Repeat the check as the first step of `steps.run` against the actual write target. A changed destination requires revalidation before any write.

For an authorized unified restore, keep writers frozen through verification and rebind. Establish a new epoch above the previous high-water mark in the verified database and persist the corresponding record under lock. If either side fails, stay in recovery. Verify restored counts, receipts, audit continuity, outstanding operations and binding before release. Never assume a database transaction also committed a filesystem rename.

| Restore fixture | Required outcome |
|---|---|
| Modeless or pre-cutover archive over a unified target, or any corrupt, truncated or wrongly decrypted archive | Refuse before swap. Preserve current directories and database. |
| Live target unbound but archive selects a bound target for an old dump | Refuse before swap, including with host files. |
| Destination changes or becomes unreachable between checks | Stop before the first database write. Preserve recovery state. |
| Valid restore with committed receipt and paused submission | Rebind to the restored data. Replay returns the recorded result. The paused attempt is reconciled before resuming. |

### The database restore of a converted Hub

`sudo spoolwarden restore ZIP` in `ENTERPRISE_PG`, or on a new installation whose Enterprise database is set up and not
activated, loads a scratch database, proves it, renames the live one to `<name>_before_restore` and the scratch one to
`<name>`, places the files and binds above both epochs. The record is `RECOVERY_REQUIRED` with `restore_interrupted`
from before the first rename until resume or abandon has passed its checks. The journal is
`/etc/spoolwarden-authority/restore-journal.xml`. A boot writes no file mode while a journal, staged files or a scratch
database is there. `database.xml` is never restored. `sudo spoolwarden restore --drop-kept` removes `<name>_before_restore`
only in `ENTERPRISE_PG`, with no journal, after the live database matches the record (cluster, cutover id, epoch not
older) and the kept one holds no row or the same cutover id below the live epoch, and the marks on both name the same finished
restore. [Operator steps](../enterprise.md#restore-a-hub-on-postgresql).

| Facts | Words that go on |
|---|---|
| Stopped while loading, or nothing renamed | `sudo spoolwarden restore --abandon` |
| Renamed and not yet bound, staged files whole | `sudo spoolwarden restore --resume` or `--abandon` |
| The live database is bound after the kept one, or this cannot be excluded | `sudo spoolwarden restore --resume`; the live database is never dropped or renamed |
| An abandon has begun | `sudo spoolwarden restore --abandon` |
| PostgreSQL does not answer, or the databases are not as a restore leaves them | None: the Hub stays held and the message says why |

A lost or damaged journal or record is written again from the other and the databases' rows.

## Compatibility and verification boundaries

In the interface register below, W01–W25 require changes, including the new boot service in W22. W26–W28 reuse existing interfaces. W29–W50 map individual opens to those boundaries. Each data writer needs a guard. Read-only and lock-only sites retain the stated access checks.

The reader and guards ship ahead of migration. Real split installations keep their storage layout until explicit cutover. Unified-mode evidence on fixtures alone cannot certify a migrated Hub. Verify unchanged HOME and split store traces except for record reads and stats, root marker probes and the read-only root database check. Tests substitute a temporary HOME record via `record_path()`, with explicit opt-out for mode fixtures. Child processes that touch guarded stores inherit the test-only substitution through `sitecustomize`. For isolated Python the named writing launch in `server/tests/test_setup_page.py` (`this_uid`) alone needs the harness path. Preserve the other launch's 403. Product processes have no path override.

When a shared interface changes, check the built-in provider and a separate adapter through real startup and dispatch, including refusal paths. Include interrupted record publication, sync failure, nested root lock inheritance, service-child descriptor closure, remote drop-in removal and recovery after failed migration in the fixture matrix.

## Writer and interface coverage

Rows name the code that reaches each boundary. Python paths are relative to `server/spoolwarden/` unless prefixed with another directory. Unit names omit the common `filament-kit-` prefix except for the Hub and the database mode check. **Guard** means check mode and seal before opening, creating, replacing or deleting durable data, including work done on a read request. A change describes required behavior. It does not certify that the caller has been migrated.

| ID | Caller and boundary | Contract |
|---|---|---|
| W01 | Hub, web and CLI → `events/sink.store` → `core/hooks.StorageProvider`, `EnterpriseStorageProvider`, `_use_pg` | Change the shared provider and health result to agree with the core reader. Decide mode outside the fallback handler. A refused selection must never reuse a cached answer. |
| W02 | Hub and helper → `enterprise/store/pool.py:448,463,469,603` | Extend shared connection checks with installation identity and epoch. Retain role, flags, schema and pending-restore checks on their existing paths. |
| W03 | The Hub unit → `api/context.py:80`, `__main__.py:64,88` | Guard startup migration, webhook delivery and mapping recovery. Catch refusal explicitly, preserve the reason and keep diagnostics available. |
| W04 | Hub watcher, maintenance loop and Enterprise scheduler → `__main__.py:175–194,232–236`, `core/maintenance.py:116–120,213–220`, `bridge/usage.py:1201–1205,1292–1303` | Guard every write, including retries and mapping snapshots. Report refusals in job results and Checks. Settlement retains the inventory refusal reason. |
| W05 | All event producers → `event_sink._write`, `StoreSink.write`, `webhooks.enqueue`, `events/sqlite_backend.py` | Change the shared sink to propagate mode refusal through both append and enqueue. Guard notes, high-water state (`events/high-water` and the prune's note `events/pruned.xml`, both M11: a conversion reads them and carries neither as a row; the switch off adds the database's newest chained event, its head, to the note before a file event follows it; every head stays, about 100 bytes per switch off (1,000 switch offs: about 100 KB); a break in the file chain, at the start or in the middle, is accepted and named where the event follows a head; a break in the middle whose following event is older than the first head (its id is not above the smallest head id in the note; with no head in the note, any break on a Hub whose `events/db-high.xml` has no `heads` mark) is named too, as one an earlier version's switch off and a removal both leave; a start nothing explains stops, except on a Hub whose `events/db-high.xml` has no `heads` mark, being older than heads, where it is named; a month removed between kept ones passes where the event after it follows the hash of a removal in the note, and the note keeps every removal; see "Breaks in the event history" in `docs/enterprise.md`; whatever else the check of a finished trail finds, a changed or unhashed event, a file event the database does not take or a record that no longer fits included, is one entry of one list that stops the switch on or the conversion until the owner gives the code for exactly that list), history and queue writes. Only eligible audit events may buffer in `enterprise/store/audit_spool.py`. Drain to a verified destination. |
| W06 | Hub API and setup console → `api/middleware.py:244–250`, `setup_console/spools_tab.py:123–137` | Preserve native datastore 503 and its reason through both interfaces. The station, Android app and PC clients must not receive a generic 502 for that refusal. |
| W07 | Hub API → `api/routes_core.py`, `api/routes_enterprise.py`, `api/middleware.py`, `plugins/enterprise/plugin.py` | Apply sign-in rules at startup and per request, including pairing, legacy devices, PC Sync and the custom provider. Preserve normal token refusal and ordinary user role and step-up checks. |
| W08 | `web.service` → `web/app.py`, `web/intake/state.py`, `web/mcp_tools.py`, `web/auth.py`, `web/event_outbox.py`, `web/push.py` | Guard intake, connector writes, sessions, outbox and push state. Enforce mode-based login, audit scope and allow-lists. Direct connector calls are subject to the same store guards. |
| W09 | Setup page and console → `setup_page/app.py`, `auth_gate.py`, `proxy.py`, `setup_console/enterprise/context.py`, `routes_users.py`, `setup_console/kiosk.py` | Enforce mode for setup, proxy, directory provisioning and display pairing. Keep login and network overrides distinct. Carry store errors through the page guard. |
| W10 | `setup.socket` → `setup@.service` → `helper/server.py`, `tx.py`, `access.py`, `_access_floors.py`, `ops_enterprise_secrets.py` | Extend the shared helper protocol to copy a database-read epoch. Preserve restore and account ownership checks. Translate refusal to 503 with reason. Allow `-/etc/spoolwarden-authority` in `ReadWritePaths`. |
| W11 | `setup-job@.service` → `spoolwarden.helper job-run`, `helper/_jobs.py` | Check mode again at store access in the job. The helper operation's job lock does not cover the later job. Stop active jobs during the freeze. |
| W12 | `station.service` → `station/server_api.py:352–431` → `api/routes_intake.py`, `station_requests.ask` | Guard pairing requests, intake, returns and telemetry at the Hub. A remote station uses the authenticated API and needs no local Hub record. Freeze the installed station service. |
| W13 | `build.path` → `build.service` → `profiles build`, `profiles/builds.py` | Guard build publication, accepted profiles, uploads and installation records, including triggered rebuilds. |
| W14 | `station-pair.path` and `station-ota.path` → respective services → `station.pair_apply`, `station.ota_apply` | Freeze both triggers and their work. Keep local pairing and update handoffs distinct from guarded Hub state. |
| W15 | `backup.timer` → `backup.service` → `install/backup.sh:40` → nightly archive | Apply the CLI backup guards. Allow `-/etc/spoolwarden-authority` in the service write paths for the epoch copy. |
| W16 | `db-maint.timer`, `ldap-sync.timer`, `egress.timer` → corresponding services → `enterprise db maintain`, `enterprise ldap-sync --scheduled`, `enterprise egress --scheduled` | Freeze all three. Guard each opened store and check database identity even when the timer already checked the feature flag. |
| W17 | `library.timer` → `library.service` → `library update --scheduled` | Guard catalog version, pointer, local library and credential changes before staging or publication. |
| W18 | `update.timer` → `update.service` or root CLI → `updates._update`, `install/install.sh` | Take the transition lock before mapping and admission locks. Only named root children inherit and verify it. Do not derive the full freeze list from the updater's unit list. |
| W19 | Root installer → `install/install.sh:274,296,332–337,620,685–687,909–912,933–934` | Initialize before library adoption, first-run state, migration, recovery and restore. Show refusals. Migration finishes through its own apply and exit. The initial old-version backup predates these guards. |
| W20 | Root CLI, menus and helper settings → `_plan_error` from `cmd_config.py`, `config_save.py`, `context.py`, `modules_menu.py`, `ops_system.py`, `ops_printers.py`, `ops_storage.py` | Refuse a requested Enterprise shutdown before saving in migrating or PostgreSQL mode. Preserve the bootstrap case for an absent record. |
| W21 | `modules apply` → `apply/executor.py`, `_enterprise_db`, `apply/systemd_units.py`, `enterprise/store/remote.py` | Establish authority first. Prevent carry-back and cluster shutdown in PostgreSQL mode. Add the remote network drop-in for the boot check and remove it in local and off layouts. |
| W22 | `spoolwarden-datastore-check.service` → root `datastore check-start`, migration resume and `install/uninstall.sh --purge` | Order the check before writer services. Serialize record changes and sync the directory after rename. Purge removes the authority folder. |
| W23 | Hub start and hourly thread → direct epoch increment. Backup, upgrade, migration, drill and pre-restore → `enterprise/store/restore/pg_dump_restore.dump_to_file` | Raise only for the bound live PostgreSQL database, in a separate writable transaction. Root copies directly, other callers use the helper. Never raise on a drill target. |
| W24 | CLI and helper restore → `backup/restore_flow.py:522–533,624–652`, `enterprise/store/restore/steps.run` | Check the actual destination before swap and again before writing. Guard all file and SQLite replacements. Rebind on successful PostgreSQL restore. |
| W25 | CLI and service writers → e.g. `storage._write`, `pairing.authorize`, `reader_config.update`, `bridge/snapshot.save`, `cli/context.write_key`, `plugins/print_management/artifact_store.py` | Guard each authority-file writer, including indirect saves, key creation, pruning, renames and recovery. Never select a legacy store because PostgreSQL is unavailable. |
| W26 | `api/context.py:82` → `inventory_backends.configured_client`, `inventory_port` and backend registry | Reuse client construction without I/O. Both native listeners retain the HTTP contract. Apply the SQLite rules below in the service. |
| W27 | `cli/context._web_health`, module selection and demo routing → `modules.enabled`, `enterprise.is_enabled`, `demo.where` | Reuse the plain `ok` health check, feature flags and demo paths. None selects the installation's authority. |
| W28 | Native dispatch, migration and restore → `work_admission`, `inventory_identity`, pending restore checks, migration runner and role renderer | Reuse these primitives. Add mode checks at callers. Generation locking on first use differs from rotation under the inventory lock. |

### SQLite access by caller

The server has 13 data writers, one lock-only open, six reads and one memory database. The installer has one additional read. Native reads, including startup and readiness, must refuse whenever the live SQLite store is disallowed. Read-only copies and scratch files confer no right to serve or replace live data.

| ID | Open site | Caller and required handling |
|---|---|---|
| W29 | `webhooks.py:33` | Delivery thread and event enqueue from any process, including root CLI. Guard before file creation at line 32. |
| W30 | `webhooks.py:52` | Backup and restore call `disarm_snapshot`. The in-memory reference schema has no file to guard. |
| W31 | `inventory/observations.py:19` | Console advice tab. Guard before opening or initializing observations. |
| W32 | `inventory_health.py:88` | Console health tab. Guard dashboard creation and refresh. |
| W33 | `setup_console/inventory_preferences_tab.py:80` | Preferences route. Guard even a GET that prunes favorites. |
| W34 | `setup_console/overview_layout.py:86` | Console layout routes. Guard before default layout creation. |
| W35 | `backup_io.py:651` | Archive, restore, assurance and migration verification use `sqlite_ro` for read-only copies. Enforce source eligibility. |
| W36 | `backup_io.py:656` | Archive, assurance and restored-webhook disarming use `sqlite_scratch`. Guard writes even when the extracted copy becomes live only later. |
| W37 | `inventory_database.py:99` | Apply launches `--init-empty` as the inventory account. Guard before creating the temporary database. |
| W38 | `inventory_meta.py:76` | Initialization and migration build. Guard creation of the metadata database. |
| W39 | `inventory_meta.py:95` | Native `meta_call`, initialization and migration build. Check reads and guard writable opens, including field and currency changes. |
| W40 | `inventory_migration.py:1040` | Helper file verification and root CLI import call `_flatten`. Guard the scratch database write. |
| W41 | `inventory_migration.py:1064` | The same import path reads an existing scratch copy in read-only mode. |
| W42 | `inventory_migration.py:1141` | Only managed capture from `update-migrate run` takes this source lock. Require transition ownership and mode and seal checks before opening. The transaction freezes writers without changing data. |
| W43 | `inventory_migration.py:1222` | Update migration, inventory CLI and restore archive conversion call `build`. Guard staging before creation and again at cutover. |
| W44 | `native_inventory_service.py:331` | NFC listener calls `read_nfc_identity`. Check authority before lookup. |
| W45 | `native_inventory_service.py:359` | Moonraker readiness calls `probe`. Check before the read-write URI open even though it only selects. |
| W46 | `native_inventory_service.py:441` | `inventory.service` (7913) and the Moonraker listener (`moonraker-inventory.service`) call `dispatch`. Guard before opening and retain write admission. |
| W47 | `native_inventory_service.py:544` | Moonraker listener calls `client_dispatch` for listed clients. Guard reads and writes. |
| W48 | `native_inventory_service.py:796` | `--init-empty` calls `_check_store`. Check authority before read-only validation. |
| W49 | `plugins/print_management/usage_cutover.py:43` | Root `print-management inventory-authority` inspects the live database read-only. Respect mode and seal. |
| W50 | `install/migrate_preflight.py:795` | Root installer preflight inspects the existing source read-only and immutable before apply. It cannot authorize managed capture. |

The standalone utilities `tools/import-inventory.py:28,31` and `tools/inventory-snapshot.py:15,23` and the isolated scenarios in `tools/e2e/scenarios_import.py:541,544,566`, `scenarios_native.py:34` and `test_native_harness.py:216,227` are outside the server and installer counts. Their direct opens provide no supported path around live-store admission.
