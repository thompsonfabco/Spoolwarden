# Enterprise: security model, storage, hardening and operations

Administrator reference for Enterprise database configuration, access controls, security hardening, monitoring, backup, recovery, upgrades and personal data handling. Run Enterprise commands on the Hub using `sudo spoolwarden enterprise`.

## What it adds

The Enterprise module adds multi-user sign-in, role-based access control (RBAC), sign-in by LDAP, SAML or OIDC, user
provisioning by SCIM 2.0, local passkeys and second-factor authentication (TOTP with recovery codes), per-session assurance levels and
step-up verification, a PostgreSQL-backed tamper-evident audit trail with SIEM forwarding, certificate management (ACME
and optional mutual TLS on the Hub port) and an outbound firewall for the Hub service.

Turn it on with `sudo spoolwarden features on enterprise` followed by `sudo spoolwarden features apply` (or
`--modules ...,enterprise` at install time). **On a Hub that holds no data yet this starts PostgreSQL and cannot be
undone:** Enterprise then stays on. In `HOME` with Enterprise off, sign-in, permissions, paired devices and
the file-based event store behave as in the base install. The Hub neither starts nor connects to PostgreSQL.
In `LEGACY_SPLIT`, the Hub may still contact PostgreSQL even with Enterprise off. Demo mode refuses to
start while the Enterprise module is on.

---

## 1. Storage layout, roles and trust boundary

When Enterprise is on, its accounts, credentials, sessions, seals, federation state, policy history, roles, configuration
secrets and audit trail live in PostgreSQL (a dedicated local cluster by default, or an organisation-hosted server).

### Which database holds the current data?

**A Linux Hub installed with Enterprise from the start (`--modules server,enterprise`) starts on PostgreSQL**
(`ENTERPRISE_PG`), with nothing to convert. **So does a Hub that holds no data yet,
when you first turn Enterprise on.** Enterprise cannot be turned off on either of them afterwards.
**A Hub that holds data uses split storage until you convert it:**
Enterprise adds PostgreSQL for the domains below, and inventory and other Hub data still use SQLite and files. Back up
the whole Hub and keep the keys separately. On split storage, a PostgreSQL dump alone cannot recover the whole
installation.

Run `sudo spoolwarden status` on the Hub. The database mode row in Checks shows the mode and, when
available, the record generation. It appears even with Enterprise turned off. Recording the current
layout leaves your data in place. Moving it is a separate step (see "Moving all Hub data to PostgreSQL").

| Mode in Checks | What the Hub allows |
|---|---|
| `HOME` | Checks shows **Files on this Hub**. Read and write local files and SQLite databases. |
| `LEGACY_SPLIT` | Checks shows **Enterprise: part in PostgreSQL, part in files**. Use local stores alongside PostgreSQL for Enterprise features. Keep both parts of the backup even if you turn Enterprise off. |
| `MIGRATING` | Only the migration may open protected stores. Wait for maintenance to finish before retrying ordinary requests. |
| `ENTERPRISE_PG` | Checks shows **PostgreSQL**. Use the verified PostgreSQL destination. Services without a PostgreSQL store return HTTP 503. The old local stores stay closed even if a feature is disabled. |
| `RECOVERY_REQUIRED` | Check the installation with `sudo spoolwarden datastore verify`. Protected reads and writes are blocked until recovery. |

### Moving all Hub data to PostgreSQL

`sudo spoolwarden datastore migrate` converts a split installation (`LEGACY_SPLIT`) into `ENTERPRISE_PG`. Read this
before you start:

- Activation cannot be undone: an activated Hub stays on PostgreSQL. Its data can be
  [written out as local files](#exporting-a-postgresql-hub-as-local-files) for another installation.
- Its backup is restored into the PostgreSQL server on the Hub: see
  [Restore a Hub on PostgreSQL](#restore-a-hub-on-postgresql).

Prepare the Hub first:

1. Turn Enterprise on. The Hub runs on Ubuntu; there is no Hub for Windows.
2. Only the built-in inventory is converted. Bring an old one in with `sudo spoolwarden inventory import`.
3. Bring the database layout up to date: `sudo spoolwarden enterprise db migrate`.
4. Set a backup password with `sudo spoolwarden backup password`, then run `sudo spoolwarden datastore prepare-backup`.
   The check wants a verified backup made in the last 24 hours that holds the inventory and, when the database holds
   records, the database.
5. Free disk space: at least 512 MiB, and at least four times the size of the data to convert.
6. If the check names an unfinished rename or damaged records, run `sudo spoolwarden datastore discard-rename` or
   `sudo spoolwarden datastore discard-damaged`.
7. If you made the [inventory listener for printers on another host](architecture/EXTENSIBILITY_FRAMEWORKS.md) (port
   7914), stop it: `sudo systemctl stop spoolwarden-inventory-remote.service`. After the move, make it again with the
   commands of that guide.

For a remote database, its administrator is responsible for a supported PostgreSQL version, the expected database
owner, encoding `UTF8` with the `C.UTF-8` collation, and the roles from `sudo spoolwarden enterprise db dba-script`.

Then run `sudo spoolwarden datastore migrate`. It checks first; each refusal names what to do, and nothing changes.
It lists the services that will stop and any records it will leave out, and asks. The Hub is stopped until the
conversion ends. It works from a snapshot in `/var/lib/spoolwarden-conversion`, checks the result and only then
activates the database. The old files are moved to `/var/lib/spoolwarden-authority-archive/<cutover id>`, read-only
and for root only, and are removed after 90 days. On a Hub whose
Enterprise is switched off, the move also sets up the Hub's database connection before it starts the services.
Enterprise stays off in the saved settings. Turn on sign-in next:
[Switching Enterprise on](#switching-enterprise-on-in-order), steps 2 and 3.

If it stops before activation, `sudo spoolwarden datastore migrate --resume` goes on and
`sudo spoolwarden datastore migrate --abandon` returns the Hub to how it was. After activation only `--resume` is
possible. If two records collide, the message names a report: choose with
`sudo spoolwarden datastore migrate --resolve REPORT --keep existing` (or `--keep source`; `--row N` picks single
rows), then run `--resume`.

### Changing settings on PostgreSQL

On a Hub on PostgreSQL most settings are in the database: a value written into `config.json` or `config.xml` for one of
them is not read, and Checks names it (`The settings file holds values that are not used`). Change a setting on its
page, with its command, or with `sudo spoolwarden config set <key> <value>`:

- A list or an object is given as JSON, or read from a file with `sudo spoolwarden config set <key> --file PATH`.
- `null` takes an optional setting back to its default.
- A value that is not accepted is refused, saying what is expected, and nothing is saved.
- `sudo spoolwarden config get <key>` prints the value in effect.
- After a change the command says when it takes effect, or which command to run.

Each change is recorded as a `settings.changed` event with who made it and the key, never the value. The keys are in
[datastore-mode.md](architecture/datastore-mode.md#hub-settings-bootstrap-files-and-database). The same commands work
without PostgreSQL and write the settings files.

### Exporting a PostgreSQL Hub as local files

`sudo spoolwarden datastore export-legacy DIR` writes the data of a Hub on PostgreSQL into DIR, a new or empty folder
that only root can read. It stops the Hub's services while it runs and starts them again, after a lost terminal or a kill
too; a service that does not come back is named and the command ends with an error. The database mode and the data are not
changed. DIR is made by the command (or is an empty folder that is root's alone).

DIR then holds:

- `etc/`, `state/`, `web/`, `inventory/` and `backups/`: the files in the formats of a Hub without PostgreSQL. Passwords,
  keys and tokens are in them in clear. `etc/config.xml` holds every setting the Hub runs with, as a Hub without
  PostgreSQL takes them: Enterprise and the modules that need it are off there, and the report names them.
- `native/`: one versioned JSON file for each database table, with the columns the program lists as safe to write. Password
  hashes, second-factor seeds, session keys, the hashes of codes and tokens and sealed values are left out; each file
  names the columns it leaves out. The hashes a Hub without PostgreSQL needs are in its own files (see below).
- `backup/`: an encrypted backup with everything in it, password hashes too, made and verified before the files were
  written. Its password is not in the folder: keep it, and keep the folder as safe as the Hub.
- `export-report.json` and `export-report.sig`: the hash, mode and owner of every file, signed with this installation's
  export key.

**What a Hub without PostgreSQL does not get.** It does not read `native/`, so these are only there: saves made after the
move, users and roles, the sign-in policy, production records and inventory receipts. These are in no file outside `backup/`:
password hashes, second-factor seeds, session keys, sealed Enterprise settings, pairing codes and unfinished uploads.
The hashes of codes and tokens are left out of `native/` only: the ones a Hub without PostgreSQL needs are in
`state/devices.json`, `state/pc-sync-bindings.json`, `state/web/reader_tokens`, `state/reads.json` and
`web/oauth.json`. The command and the report say the same.

A backup password must be set first. A folder that holds `UNFINISHED` is not a finished export: remove it and run the
command again. `sudo spoolwarden datastore export-legacy --check DIR` checks a folder against its report with the public
key in `/etc/spoolwarden-export-trust/` (`export.pub`). It gives the export's age and, when the database is
reached, the tables written since. It compares each file's size and hash and finds added and missing files; it does not
compare modes, owners or empty folders.

**Settings files that do not go out.** Only the files the program lists are copied into `etc/`. The backup password, the
root helper's second factor, the setup code, the trusted computers, lockout records, this machine's markers, everything
a backup leaves out and the Enterprise files stay. The report names each file left out and why; a file the program does
not know stays too, and the command says so. Unlock each computer again on the new Hub.

**Putting the files into a Hub without PostgreSQL.** On a freshly installed Hub of the same or a later release, stop its
services, then run this with your export folder in the place of `DIR`:

```
sudo sh -c 'cd DIR && cp -a etc/. /etc/filament-kit/ && cp -a state/. /var/lib/filament-kit/ && cp -a web/. /var/lib/filament-kit-web/ && cp -a inventory/. /var/lib/spoolwarden-inventory/ && cp -a backups/. /var/backups/filament-kit/'
```

Then run `sudo spoolwarden modules apply`. Leave `native/`, `backup/` and the report where they are.

The folder's owners are kept by number, and another installation may give the same names other numbers. To move to
another computer, or before you remove the old installation, pack the folder with `sudo tar -C DIR -cf export.tar .` and
unpack it on the new Hub with `sudo tar -C DIR -xpf export.tar`: tar keeps the owners by name. The archive holds the
passwords and keys in clear; remove it when the files are in place.

Events from before the move are written as they were. One whose text the move shortened is written as it is: the
report names it, the old hash chain cannot be proven past it and a later move refuses it. Events since the move are
written without a chain hash. Security records among them are only in `native/`, and the command says how many.
Klipper job counters and printer addresses kept since the move are only in `native/` too.

### How do I check database readiness?

On the Hub, read the reason and suggested fix in Checks. On a remote station, use the authenticated
`/api/health` endpoint. Its `datastore` object includes `mode`, `state` and, when available, `generation`.
For `maintenance` or `refused`, the Hub returns HTTP 503 with `reason`, `message` and `action`.
If the Hub cannot read its sign-in policy (damaged, blank or missing), it can return 503 before the health check runs.
Its message names the repair: `sudo spoolwarden enterprise policy repair` (see "Repair a damaged policy").

Public `GET /api/ready` returns HTTP 200 with `ready` and `mode` or HTTP 503 with `reason` and `action` added. In `ENTERPRISE_PG` it verifies the database binding and, with the native inventory, that its service is ready (reason `inventory_unavailable`). It also reports an unfinished restore (`restore_pending`), a schema this release cannot use (`schema_mismatch`), a database that takes no writes (`write_unavailable`) and missing rights of the Hub's write role (`privilege_missing`).

The web service always answers `/health` with HTTP 200 and the body `ok`. This confirms the web service
is running. For storage readiness, read `X-Spoolwarden-Datastore-Mode` and
`X-Spoolwarden-Datastore-State` (`ok`, `maintenance` or `refused`). When a reason is available,
`X-Spoolwarden-Datastore-Reason` gives the code below.

| Reason | Meaning |
|---|---|
| `record_missing` | The Hub cannot find its database mode record. |
| `record_unreadable` | The Hub cannot read or validate its database mode record. |
| `identity_mismatch` | The database does not match this Hub's recorded identity or generation. |
| `stale_dataset` | The database is an older copy than the one the Hub last used. |
| `sealed_source` | This store has moved to PostgreSQL and its old copy is sealed. |
| `cutover_row` | PostgreSQL records a completed switch that the Hub's mode record does not reflect. |
| `cutover_unreadable` | The Hub could not check whether PostgreSQL contains a cutover row. |
| `migrating` | The Hub is in maintenance while data moves. |
| `recovery_required` | The owner must check the database mode before work can resume. |
| `enterprise_starting` | Enterprise is being switched on. The Hub is back when that has finished. |
| `enterprise_unfinished` | Switching Enterprise on did not finish; run `sudo spoolwarden modules apply`. |
| `migration_interrupted` | A conversion to PostgreSQL stopped and has to be resumed or abandoned. |
| `restore_interrupted` | A restore of the database is not finished: see [An interrupted restore](#an-interrupted-restore). |

See the [datastore mode contract](architecture/datastore-mode.md#availability-and-errors) for the action
associated with each code.

**See the state.** Run `sudo spoolwarden datastore show` or `sudo spoolwarden status`. Beside the mode and
the reason they report the conversion's last checkpoint (phase, progress and when it was seen).
`datastore show` also gives the age of the last backup the conversion verified and, in `ENTERPRISE_PG`, what
the local Hub's readiness check says. `status unavailable` means the status file is damaged, belongs to
another release or is older than the mode record: it says nothing about whether the conversion finished.
`conversion_stopped` means a conversion ended without finishing or abandoning: the row and `datastore show` name
the word that goes on (`--resume` or `--abandon`). `hub_unanswered` means the Hub was asked and did not say.
`datastore show` exits 1 while it has a reason to report. When nobody can sign in, the interfaces still show the
mode, the reason and the action.
The interfaces read the same [status](architecture/datastore-mode.md#status-for-the-interfaces).

**Check the installation first.** On the Hub, `sudo spoolwarden datastore verify` reads the record without
changing it. Except in `MIGRATING` and `ENTERPRISE_PG`, it also checks the current installation and reports
the mode those checks indicate. During a demo, `datastore check-start` exits successfully without checking
or writing the host record.

- If the record is missing, resolve any settings or permissions error first, then restart the Hub or run
  `sudo spoolwarden modules apply`.
- For `migration_interrupted`, run `sudo spoolwarden datastore migrate --resume`, or `--abandon` to go back to
  how the Hub was before. Revalidation cannot clear an interrupted conversion.

  `--abandon` never puts an older file over a newer one: it restores only a source that is missing or damaged,
  and lists what it restored. Unless every source is identical to the snapshot (content, owner, mode), it keeps the snapshot.
  Folders it names at the end (under `/var/lib/spoolwarden-conversion`) may hold
  secrets; the message gives the command that removes them, and `uninstall.sh --purge` removes them too.
- If the installation reports `sealed_source`, use `verify` to list the seals. When an older mode record was put
  back on a Hub that had moved to PostgreSQL, `datastore migrate --resume` mends it. Revalidation refuses while
  any seal remains. If an individual store reports `sealed_source`, use its verified PostgreSQL destination.
- When the database is an older copy than the one last used (`stale_dataset`, for example a promoted standby),
  run `sudo spoolwarden datastore rebind`. It shows what it found and asks; what was written after that copy is not
  in it. `datastore revalidate` refuses this record.
- Run `sudo spoolwarden datastore revalidate` only when `verify` recommends it after the cause is fixed.
  It can write only `HOME` or `LEGACY_SPLIT`. With Enterprise installed, the database must answer and
  confirm that there is no cutover row. An unreachable database cannot clear recovery.

Never edit `/etc/spoolwarden-authority/datastore-mode.xml` or remove a `.moved-to-postgresql` marker to
force a different mode.

**If settings are lost**, a split installation with `database.xml` still uses the database sign-in policy.
If the policy cannot be read, protected requests fail with 503 (`ent_db_unavailable`, whose message names
`sudo spoolwarden enterprise policy repair`). This also affects a Hub where Enterprise was
tried and later disabled. A readable setting that explicitly turns Enterprise off keeps its existing behaviour
in `LEGACY_SPLIT`. Legacy sign-in override files (`break-glass.xml` and `setup_code_fallback`) are ignored
in every mode (`HOME`, `LEGACY_SPLIT`, `MIGRATING`, `ENTERPRISE_PG` and `RECOVERY_REQUIRED`). After migration,
emergency access is limited to the local root CLI or console on the Hub.
Neither emergency login nor network recovery grants unauthenticated remote access in `ENTERPRISE_PG`.

**Before restoring after migration**, check the database destination, especially when restoring host files.
The Hub will refuse an archive from before migration or one without a mode, and it must be able to read the
destination before swapping files. To go back to local files, use
[the export](#exporting-a-postgresql-hub-as-local-files). A manual
snapshot made since the Hub last advanced its hourly database counter (epoch) can escape stale-copy detection. If Checks
reports `epoch not recorded`, verify the affected backups before relying on them.

### Database schemas by domain

The `public` schema is dropped. Objects are grouped by domain, and a checked-in manifest (`manifest.xml`) drives grants,
row-level security, views, backups, retention and monthly partitioning:

| Schema | Contents |
|---|---|
| `identity` | Accounts (`app_user`), credential types and per-type credential tables (`credential`, `credential_password`, `credential_totp`, `recovery_code`), enrolment codes, helper failure counters, service accounts, CIDRs, disable records and monthly usage logs |
| `auth` | Active sessions, browser seals and seal credentials, pending sign-ins, helper sign-in proofs, PKCE codes, per-request setup-code grants, revocation marks, lockout counters, attempts and known-network markers |
| `federation` | SAML requests and assertion replay cache, OIDC flows and back-channel logout JTI replay cache, SCIM bearer token hash |
| `policy` | Append-only policy versions (`document`), derived per-source settings, group-mapping rules, typed device roles (`device_role`), function catalogue, roles, role grants and encrypted configuration secrets |
| `audit` | Monthly-partitioned events (`event`), event kind catalogue (`kind`), hash-chain head (`chain_head`), active conditions with full raising-event copies (`condition`), chain starts, spool drain deduplication (`spool_seen`), prune log and SIEM target cursors |
| `ops` | Schema version state, applied migrations, process-to-role map, task grants, operational notes and ACME account records |
| `restore_state` | Never-dropped `restore_pending` marker table readable by every login role for start-up self-checks |
| `ctx` | Per-transaction HMAC context key (`ctx.key`, excluded from backups) and context functions |
| `api` | `SECURITY DEFINER` write functions used by the Hub service (and `api.event_append` / `api.kind_security` also used by the root helper) |
| `v_self`, `v_manager`, `v_auditor`, `v_admin` | Generated `security_barrier` read views scoped by access level |

Entity identifiers use prefixed random text keys (`usr_`, `ses_`, `sa_`, `cr_` + 16 hex characters) generated by
`ops.new_id()`. All timestamps are UTC (`timestamptz`). No table uses JSON/JSONB.

### Database roles and OS-user mapping

Every Hub program connects with least-privilege database roles. No runtime role owns any table, view or function, and all
roles are `NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT`:

| Role | Login | Mapped OS user (local) | Purpose |
|---|---|---|---|
| `sw_owner` | yes | `root` (`db migrate`, `restore`, `maintain`) | Owns schemas, tables and triggers; manages partitions and migrations |
| `sw_views` | no | — | Owns `v_*` security-barrier views; `SELECT` on base tables under RLS |
| `sw_ctx` | no | — | Owns `ctx.*` and `auth.second_factor_required`; reads `ctx.key` and auth state |
| `sw_mint` | no | — | Owns `auth.session_mint`; sole role allowed to `INSERT` into `auth.session` |
| `sw_api` | no | — | Owns `api.*`, `policy.role_for_groups`, `audit._f`, `audit.payload_v2`; performs service-writable DML under RLS |
| `sw_service_r` | yes | `filament-kit` | Read-only Hub service queries through `v_*` views, `ctx.public_policy()` and `ctx.begin_*` |
| `sw_service_w` | yes | `filament-kit` | Hub service writes solely through `api.*` functions; no direct table or view access |
| `sw_web_r` | yes | `filament-kit-web` | Web unit read-only access (`ctx.public_policy()`, `ctx.begin_user()`, `v_self` policy/role views); **no write role** |
| `sw_helper_r` | yes | `root` (helper, CLI) | Direct read access for the root setup helper and root CLI |
| `sw_helper_w` | yes | `root` (helper, CLI, maintenance timer) | Direct writes to root-owned tables (accounts, credentials, policy, roles, seals, local PKCE) plus `auth.session_mint` and `api.event_append` |
| `sw_backup` | yes | `root` (backup, restore, drill) | Read-only `SELECT` across backup-eligible schemas (`ctx` excluded) |
| `sw_inventory_r` | yes | `spoolwarden-inventory` | Read-only role of the inventory service; on a converted Hub it reads the inventory records, before that only the start-up checks and the dataset identity row |
| `sw_inventory_w` | yes | `spoolwarden-inventory` | Write role of the inventory service; on a converted Hub it writes the inventory records, before that there are none to write |

Until you convert the Hub, the inventory service keeps its records in its own SQLite file; the two inventory roles only
prepare the move. On a converted Hub (Checks shows the database mode PostgreSQL) the records are in PostgreSQL, in the
`inventory` schema, and the inventory service connects with both roles.

The table `sw_meta.datastore_singleton` identifies a PostgreSQL dataset that a Hub has made its active database. It is empty
on every Hub that has not made that move. Triggers refuse `DELETE` and `TRUNCATE` for every role, and a dump that holds a row
is refused by `enterprise db restore`.

### Files that stay outside the database

PostgreSQL does not hold host keys, TLS private keys, legacy override files or the base install's own files:

- **Keys:** `/etc/filament-kit/enterprise/master.key` (or its encrypted systemd credential) and `/etc/filament-kit/root-mfa/mfa.key` (root `0600`).
- **Root switches and config:** `key_mode`, `setup_code_fallback`, `break-glass.xml`, `database.xml`, `restore-pending.xml`, and remote credentials under `/etc/filament-kit/enterprise/db/` (root `0700`, files `0600`).
- **TLS material:** `cert.pem`, `key.pem`, `csr_key.pem`, `acme_csr_key.pem`, `mtls_*`.
- **Audit spools:** `/etc/filament-kit/enterprise/audit-spool/` (root `0700`) and `/var/lib/filament-kit/enterprise/audit-spool/` (`filament-kit` `0700`).
- **Base-install break-glass:** `/etc/filament-kit/setup_code`, `.plain`, `setup_lockout.xml`, `setup_trusted.xml`, and `/var/lib/filament-kit/events/` (used while Enterprise is off).

### Root-equivalent assets

Anyone with read/write access to any of the following effectively controls the Enterprise deployment:

- `root` on the Hub (`sudo spoolwarden ...` and the root setup helper socket `/run/filament-kit-setup/setup.sock`);
- the `postgres` OS account and the PostgreSQL data folder `/var/lib/postgresql/<major>/spoolwarden` (mode `0700`);
- the cluster configuration under `/etc/postgresql/<major>/spoolwarden/` (root:`postgres` `0640`, byte-checked on every apply);
- the Unix socket directory `/run/spoolwarden-db`;
- `ctx.key` inside PostgreSQL (leaking it allows forging contexts only inside an existing database session; rotate with `sudo spoolwarden enterprise db rotate-context-key`);
- the PostgreSQL server log (`/var/log/postgresql/postgresql-<major>-spoolwarden.log`, which logs role names and errors, never bind parameters);
- `/etc/filament-kit/enterprise/restore-pending.xml` and `/var/backups/filament-kit/restore-<id>/` (`live.xml` holds token hashes and live security state during a restore and is retained for 7 days).

Root commands refuse to follow symbolic links or hard links in Enterprise folders, or operate on files owned by another user.

### The master key and root MFA key

- **Master key** encrypts configuration secrets (`policy.config_secret`: LDAP bind password, OIDC client secret, SAML SP key, webhook secret, CA bundle) and the ACME account key (`ops.acme_account`) using AES-256-GCM (`enc:v1:`). In file mode it lives at `/etc/filament-kit/enterprise/master.key` (`root:filament-kit` `0640`).
- **Key credential mode.** Where systemd 250+ and `systemd-creds` are available, `features apply` moves the master key into `/etc/credstore.encrypted/spoolwarden-enterprise-master-key` (root-only, host-bound) and deletes `master.key`. Four units receive it via `30-enterprise-master-key.conf`: `filament-kit.service`, `filament-kit-setup@.service`, `filament-kit-setup-job@.service` and `filament-kit-build.service`. (`filament-kit-backup.service` does not read the master key.) While credential mode is active, `rotate-master-key` refuses to run. Inspect or switch modes with `sudo spoolwarden enterprise key-mode [auto|credential|file]`. Every mode change is audited. `SPOOLWARDEN_SECRETS_KEY` is also accepted from the environment (no shipped unit sets it).
- **Root MFA key** (`/etc/filament-kit/root-mfa/mfa.key`, root `0600`) encrypts TOTP seeds (`identity.credential_totp`, `enc:v2:` with per-row AAD). The Hub service never has access to this key or to `identity.credential_totp`.
- **Web key.** `filament-kit-web.service` never gets the master key. The secrets it reads are sealed with a key derived from the master key, and the unit receives only that key as a systemd credential (in file mode from `/etc/filament-kit/enterprise/web.key`, `root` `0600`). A master-key change renews it and restarts the unit. It is in no backup.
- **Keep a copy of the master key off the Hub** using `sudo spoolwarden enterprise key-export --out FILE` (see "Backup and restore"). Neither key is ever placed inside a backup archive.
- **A lost master key is never replaced.** A key is made only on a Hub that never had one. When the key is missing and the Hub's unit settings, its web key, an unfinished rotation or a sealed value in the database show that there was one, `features apply` (and so an install or update), `key-mode` and `rotate-master-key` stop before they change it and name `key-import`. When the database does not answer, this cannot be told, and no key is made either. Without the old key, what was sealed with it cannot be opened: the sign-in and integration secrets, the certificate authority account, printer access codes and other stored tokens, and unused pairing codes. If the key is lost for good, `key-start-anew` (below) is the way on. A key that is there but cannot be used (a damaged key file, a credential that is empty or does not decrypt) is treated like a lost one: `key-import` and `key-start-anew` move the file aside as `NAME.unusable` (never removed) and go on. `datastore migrate` checks for the key before it changes anything. `status` says when the key is missing or cannot be used, and how many stored secrets it does not open.
- **Starting anew without a lost key.** `sudo spoolwarden enterprise key-start-anew` gives the Hub a new master key. It first lists, by kind and count, what cannot be opened any more and what to do about each, then goes on only after you type `new-key`. While the Hub has a key that opens everything stored it refuses; with a key that does not open all of it, it sets aside only those and keeps the key. It also refuses while the database does not answer, and while an unfinished rotation can still be ended. The unreadable values are kept, marked as set aside: the Hub treats them as not stored, `status` and the Hub page say how many wait to be entered again, and ways to sign in that need one are switched off with their settings kept. Accounts, passwords, second factors (they hang on the root MFA key), passkeys, paired devices, spools, history, the event chain and backups are not touched; unused pairing codes and web push subscriptions stop working. Local administrators sign in as before; if there is none with a password, make one with `enterprise create-admin` and `enterprise enable-local-accounts`. Should the old key be found later, `key-import` opens the set-aside values again and keeps what you have entered since. If a run is cut off, run it again; if it says the Hub has a key, run `features apply`.
- **A missing key file and the command line.** A command run as the service account gets the key, certificate and password files that are there. Each one that is not is named on the screen with what helps: put the file back, `key-import`, or `features apply`. Only a command that needs that file fails; `status`, `help` and `port` do not.

---

## 2. Hardening

### Local cluster configuration

`sudo spoolwarden features apply` provisions a dedicated PostgreSQL cluster named `spoolwarden` (Ubuntu 24.04 LTS: PostgreSQL 16; Ubuntu 26.04 LTS: PostgreSQL 18; a newer Ubuntu: the version its `postgresql` package depends on, among 16, 17 and 18). Releases up to 0.8.2 ask for PostgreSQL 16 by name, so Enterprise cannot be installed with them on Ubuntu 26.04. A Hub that already has this cluster keeps its version, also after an Ubuntu upgrade without modifying any existing cluster on the host. Configuration is byte-checked on every apply; drift is rewritten and logged as `check.failed`:

- **`/etc/postgresql/<major>/spoolwarden/conf.d/50-spoolwarden.conf`:**
  - `listen_addresses = ''` and `ssl = off` (no TCP listener at all on the local cluster).
  - `unix_socket_directories = '/run/spoolwarden-db'` and `unix_socket_permissions = 0770`.
  - `max_locks_per_transaction = 256` (a restore rebuilds every table in one transaction; an installed cluster takes it at its next restart, a restore into an external server is its operator's, so the Hub asks nothing of it).
  - `max_connections = 60`, `superuser_reserved_connections = 3`, `reserved_connections = 4` (`pg_use_reserved_connections` granted `WITH INHERIT TRUE` to `sw_helper_w` and `sw_owner`).
  - `password_encryption = 'scram-sha-256'`, `wal_level = replica`, `max_wal_senders = 0`, `max_replication_slots = 0`, `archive_mode = off`, `shared_preload_libraries = ''`, `jit = off`.
  - `timezone = 'UTC'`, `log_timezone = 'UTC'`, `log_connections = on`, `log_disconnections = on`, `log_statement = 'none'`, `log_min_duration_statement = -1`, `log_parameter_max_length = 0`, `log_parameter_max_length_on_error = 0`.
- **`/etc/tmpfiles.d/spoolwarden-db.conf`:** creates `/run/spoolwarden-db` with mode `2750` (`postgres:spoolwarden-db`). The setgid bit assigns the socket to group `spoolwarden-db` without adding `postgres` to that group. Only `filament-kit.service`, `filament-kit-web.service`, the preset build and Filament Catalog update jobs (`filament-kit-build.service`, `filament-kit-library.service`) and the two inventory services (`filament-kit-inventory.service`, `filament-kit-moonraker-inventory.service`) receive `SupplementaryGroups=spoolwarden-db` through `40-enterprise-db.conf`.
- **`/etc/postgresql/<major>/spoolwarden/pg_hba.conf`** (`root:postgres` `0640`): allows only local `peer map=spoolwarden` for the nine login roles and `local all postgres peer`, followed by explicit `local all all reject`, `host all all 0.0.0.0/0 reject`, and `host all all ::/0 reject`.
- **`/etc/postgresql/<major>/spoolwarden/pg_ident.conf`**: maps `filament-kit` to `sw_service_r`/`sw_service_w`, `filament-kit-web` to `sw_web_r`, `spoolwarden-inventory` to `sw_inventory_r`/`sw_inventory_w`, and `root` to `sw_helper_r`/`sw_helper_w`/`sw_owner`/`sw_backup`.
- **No password or remote login for `postgres`:** do not set a password on the local `postgres` account or expose TCP.
- **Core dumps disabled:** `LimitCORE=0` is set via drop-ins on `postgresql@<major>-spoolwarden.service`, `filament-kit.service`, `filament-kit-web.service`, `filament-kit-setup@.service` and the two inventory services. This stops the kernel's core files only. Ubuntu's apport does not follow it: a crash report it writes under `/var/crash` holds the process's memory, database passwords included, readable by the service account and root.
- **Full-disk encryption:** PostgreSQL does not encrypt its data directory on disk; enable full-disk encryption (LUKS) on the Hub host.

### Hardening checklist

- Turn on multi-user login and require MFA for administrators (`mfa_require_admins`). MFA is off by default.
- Consider enabling `admins_local_only` once you have verified a local administrator with MFA (see "The access model").
- Set `sessions.root_op_max_age_s` to 300 or lower where administrators use the Hub page from shared or exposed networks.
- Set a strong backup password. A backup password is required while Enterprise is on because dumps contain password hashes, personal data and the audit trail. Keep an offline copy of the master key (`key-export`).
- Register only the Klipper printers and list only the API clients that need port 7912: with none of either the port is not served, and whenever it is served it binds every interface (`0.0.0.0`). Configure an admin IP allow-list.
- Configure trusted proxies only for reverse proxies actually in front of the Hub, and **include `127.0.0.1/32` (and `::1/128`) if a reverse proxy runs on the Hub host itself** (see "Network").
- Prefer SAML or OIDC with IdP-enforced MFA over LDAP. Leave `verify_tls` on for LDAP (plain `ldap://` outside loopback and AES-CBC SAML assertions are always refused). Leave `allow_private_ip` off unless the endpoint is genuinely on your private network.
- Enable SIEM forwarding and retain `siem.anchor` events in your SIEM. Without forwarding, the audit trail has no tamper evidence.
- Use the root terminal to recover access. Emergency recovery leaves sign-in enforcement unchanged.

---

## 3. The access model

### Row-level security and per-request validity

Every domain table has `ENABLE` and `FORCE ROW LEVEL SECURITY`. Policies read a per-transaction setting (`app.ctx`)
signed with an HMAC-SHA256 key (`ctx.key`) readable only by `sw_ctx`, bound to the current login role, backend PID and
transaction start timestamp.

On every authenticated request, the first transaction calls `ctx.begin_user(sha256(token))` on a fresh connection. That
single database function verifies token existence, idle/sliding/absolute expiry, active user status, revocation marks,
enrolled-second-factor enforcement (refusing AAL-1 sessions once a local user enrols a second factor), password expiry or
`must_change_password`, mandatory factor enrolment (`auth.second_factor_required`), and seal validity. If a later write
transaction in the same request opens `ctx.begin_user` and receives a refusal or a different session/user, the request
aborts with HTTP 401 and writes nothing.

Read roles access tables only through `security_barrier` views (`v_self`, `v_manager`, `v_auditor`, `v_admin`). Secret
and secret-hash columns never appear in any view.

### Assurance levels and step-up

Every session records the authentication methods proven (`amr`), its Authenticator Assurance Level (`aal`: 1, 2 or 3),
whether a phishing-resistant factor was used (`phishing_resistant`), and `auth_time`:

- Policy columns `manager_min_aal` and `admin_min_aal` (default `1`) set the minimum assurance required for manager-level
  and administrator-level database views (`ctx.at_least`, `ctx.is_admin`).
- Sensitive RBAC operations can require recent high-assurance verification. When a session does not meet the required
  `aal` or freshness window, the Hub returns HTTP `403` with `{"error": "step_up_required", ...}` and the user completes
  an in-session second-factor check through the root helper (`enterprise_factor_step_up`), which can only raise assurance
  upward.
- Directory and SSO accounts meet the same floors on the Hub API, the Hub page, the phone web app and the clients'
  sign-in hand-off. A SAML or OIDC session is `aal 2` when the identity provider reports a multi-factor method (`amr`
  `mfa`, `otp`, `hwk`, `swk` or `sc`) or its `acr` / `AuthnContextClassRef` is listed in policy `sso.mfa_contexts`
  (the database decides, at sign-in); otherwise `aal 1`. An LDAP password session is `aal 1`.
- An SSO session short of a floor or of its freshness gets HTTP `403` `{"error": "step_up_required", "options":
  ["reauthenticate_at_idp"], "provider": "saml" | "oidc", ...}`: the Hub page and the phone web app send the user to
  sign in again at the provider. An LDAP session gets `{"error": "step_up_unavailable", ...}`. Policy
  `step_up.directory_exempt` (default `false`) exempts LDAP sessions from the floors, in these checks and in the
  database's own (`ctx.has`, `ctx.at_least`, `ctx.is_admin`); SSO sessions are never exempt.

### Restricted sessions

When a local account has `must_change_password`, an expired password (`password_max_age_days`), or lacks an enrolled
second factor while policy requires one (`auth.second_factor_required`), `ctx.begin_user` returns `restrictions`
(`change_password` and/or `enrol_factor`) and marks the database context restricted:

- **In PostgreSQL:** a restricted context reaches only the `self` level (`ctx.is_admin()` and `ctx.at_least('manager'|'auditor')` return `false`; `ctx.visible_users()` returns only the caller). Its allowed writes are limited to `api.session_touch`, revoking its own session, and its own helper password/factor enrolment operations.
- **In HTTP surfaces:** a single allow-list in `enterprise/auth/restrictions.py` permits only the password-change, factor-enrolment and sign-out routes until every restriction clears.

### `admins_local_only`: administrators through SSO or LDAP

### Repair a damaged policy

A policy document that is damaged, blank or holds no toggle with a valid value is never read as the defaults:
sign-in, the Hub page and the API answer 503 (`ent_db_unavailable`) until it is repaired. On the Hub, as an administrator with root:

```
sudo spoolwarden enterprise policy repair
```

- The command writes a **new whole document** as a new version; earlier versions are never edited or deleted.
- That document is the newest earlier version that still reads, with its settings as they were except the toggles: **all** toggles
  in force (those of the damaged row, which the database keeps enforcing: sign-in, MFA, SIEM, audit and the rest) stay
  as they are, not the version's own; the LDAP, SAML and OIDC server settings come from the restored version. When none reads, it is the
  defaults with the same toggles in force kept and the **admin IP allow-list on**: the one in
  `--allow-list CIDRS` (comma separated), else the last known one (`network-lkg.xml`). A range that matches every
  address is refused. With no allow-list known and none given, the command stops and changes nothing; restore a
  backup (`sudo spoolwarden enterprise db restore DUMP`) or give `--allow-list`.
- It says which document it wrote and leaves an `enterprise.policy_changed` audit event (`setting` `policy`,
  `state` `repaired`). A policy that reads is left alone ("nothing was changed").
- It runs only as root on the Hub itself (the helper's database role is root's only), and asks first unless `-y`.

The policy toggle `admins_local_only` controls whether federated (LDAP, SAML, OIDC, SCIM) accounts may hold
administrator-class roles. Change it on the Hub page (Enterprise > Overview & Toggles) or with
`sudo spoolwarden enterprise policy set admins_local_only on|off`:

- **`admins_local_only = false` (default):**
  - Neither group mapping nor SCIM can assign an administrator-class role; an existing Hub administrator must grant it explicitly through the root helper.
  - Federated sessions are minted by the Hub service with `aal = 1` and `phishing_resistant = false`, and are **never sealed**.
  - A federated administrator can act at administrator level on kit-API routes and `v_admin` views, but cannot perform root-sealed Hub-page operations. Use the root terminal for recovery.
- **`admins_local_only = true` (hardened option):**
  - Database trigger `admins_local_only_guard` and `auth.session_mint` refuse administrator-class roles and sign-ins for any non-local account. `ctx.public_policy().active_admin_exists` counts local administrators only.
  - Policy validation refuses enabling it while any active non-local account holds an administrator-class role (demote them first) or when no active local administrator exists or `local_accounts` is off. While `admins_local_only` and `multiuser_login` are both on, `local_accounts` cannot be switched off, and the root helper refuses any user or role edit that would place an administrator-class role on a non-local account.

### Browser-only seals at AAL 2 and sites with MFA off

Root-level operations initiated from the Hub setup page (users, roles, policy, secrets, certificates, backups, restores)
require a **sealed** browser session (`auth.session_seal` + `auth.seal_credential`) or a valid setup-code confirmation:

- Only the root helper (`sw_helper_w`) creates seals, atomically during local session minting or step-up, and **only for `kind = 'browser'` sessions at `aal >= 2`** (`SEAL_MIN_AAL = 2`). Client sessions (Android, desktop sync, API clients) and federated sessions are never sealed.
- A seal stays valid only while its session is live, within its idle and absolute timers, and while every credential recorded in `auth.seal_credential` remains `active`. Changing the password (the old password becomes `previous`), removing a factor or ending the session immediately voids the seal.
- **Sites with MFA switched off:** local password-only sign-ins succeed and receive an `aal = 1` session, which is **never sealed**. Those administrators can use all kit-API routes and views, but **cannot** execute root-sealed operations from the Hub page. Use the root command line for administration. The setup code is available for initial setup only when policy permits and no active administrator exists.
  To obtain sealed browser sessions, issue an enrolment code (`sudo spoolwarden enterprise mfa-enrol-code <user>`) and enrol a second factor.

### What a compromised Hub service can and cannot do

If an attacker gains full code execution as the `filament-kit` OS user, they hold `sw_service_r`, `sw_service_w` and the
master key:

- **Still possible:**
  - Capture passwords or factor codes typed during the compromise (the service terminates TLS) and act as any user whose live session token passes through it.
  - Assert arbitrary IdP groups via `api.user_upsert_federated` to create or re-map federated accounts to any non-admin role reachable by the policy's group mapping (including manager-level reads of non-admin accounts if a mapped role has `enterprise.users` read).
  - Under `admins_local_only = false`, mint an unsealed federated session for any active federated account that already holds an administrator-class role and act at administrator level through `v_admin` and `api.*` functions.
  - Read all audit events (task `siem`) and decrypt configuration secrets (via the master key).
  - Disrupt availability: lock accounts, refund its own counters, disable service accounts, revoke sessions, burn pending sign-ins, append well-formed false events, or fill its connection limit (`sw_helper_w` and `sw_owner` retain reserved slots).
- **Prevented by PostgreSQL and the root boundary:**
  - Cannot read local password hashes, TOTP seeds (no grant, and encrypted under root-only `mfa.key`), recovery codes or enrolment codes.
  - Cannot list other users' rows without a valid proof-bound context, lift session restrictions, or use an AAL-1 session after a second factor is enrolled.
  - Cannot mint any local account session (`auth.session_mint` checks `session_user` against `helper_w`), nor create, extend or reuse a root seal, nor perform root-sealed operations.
  - Cannot modify policy, roles, role grants, device roles, local accounts, configuration secrets or service-account definitions, nor assign an administrator-class role to any account.
  - Cannot edit, delete or prune audit events, forge a chain hash, or drop helper-emitted events (the helper writes directly to PostgreSQL or its root-only spool).
  - Cannot run DDL, create temporary tables/functions, load extensions or read database server files.

---

## 4. Remote PostgreSQL server

Enterprise supports an organisation-hosted PostgreSQL 16, 17 or 18 server configured in
`/etc/filament-kit/enterprise/database.xml` (`root:filament-kit` `0640`, no secrets inside):

```xml
<enterprise-database version="1">
  <server mode="remote" host="pg1.corp.example" hostaddr="10.20.0.15" port="5432" dbname="spoolwarden_hub"
          sslmode="verify-full" sslrootcert="/etc/filament-kit/enterprise/db/ca.pem" auth="cert" min_tls="TLSv1.3"/>
  <roles service_r="hub_service_r" service_w="hub_service_w" web_r="hub_web_r" helper_r="hub_helper_r"
         helper_w="hub_helper_w" owner="hub_owner" backup="hub_backup" views="hub_views" ctx="hub_ctx"
         mint="hub_mint" api="hub_api" inventory_r="hub_inventory_r" inventory_w="hub_inventory_w"/>
</enterprise-database>
```

### DBA provisioning script and `pg_hba.conf`

The database administrator must create the 13 roles (`NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT`), grant
the four NOLOGIN definer roles (`views`, `ctx`, `mint`, `api`) to the `owner` role `WITH INHERIT FALSE, SET TRUE`, grant
`pg_use_reserved_connections` to `helper_w` and `owner` `WITH INHERIT TRUE` (when `reserved_connections > 0`), create the
UTF-8 database owned by `owner` (`LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0`, `timezone = 'UTC'`), revoke `PUBLIC`,
grant `CONNECT` to the login roles, and apply per-role connection limits and timeouts. Restrict `pg_hba.conf` to TLS from
the Hub's single IP address:

```text
hostssl  spoolwarden_hub  hub_service_r,hub_service_w,hub_web_r,hub_helper_r,hub_helper_w,hub_owner,hub_backup,hub_inventory_r,hub_inventory_w  10.20.0.40/32  cert
```

(Or `scram-sha-256` in place of `cert`.) Print the exact SQL for your `database.xml` on the Hub:

```bash
sudo spoolwarden enterprise db dba-script > spoolwarden-roles.sql
```

The script holds no password. It can be run again: it creates only what is missing and sets every attribute. After an update
that adds roles, the Checks row says "Remote database roles missing". The administrator then runs the new script, adds the new
roles to the `hostssl` line and reloads PostgreSQL. Put the credentials of the new roles beside the others
(`inventory_r` and `inventory_w`, see below) and run `sudo spoolwarden features apply`. Until then the Hub works as before.

### TLS, credentials and start-up refusals

- `hostaddr` is pinned so Hub processes never rely on runtime DNS while libpq still validates the server certificate hostname against `host`.
- Always enforced on TCP connections: `sslmode=verify-full`, explicit `sslrootcert` (private CA PEM), `ssl_min_protocol_version=TLSv1.2` (`TLSv1.3` recommended), `gssencmode=disable`, `connect_timeout=5`, and either client certificates (`cert`) or `require_auth=scram-sha-256 channel_binding=require`.
- `sslrootcert` may name a file only root can read. Each `sudo spoolwarden features apply` checks it and copies its certificates to `/etc/filament-kit/enterprise/db-ca.pem`, which every Spoolwarden service trusts instead; run it again after you change the CA file. The connection is refused while that copy is missing or damaged.
- The units read their credentials when they start. After you change a password or renew a client certificate, replace the file and run `sudo spoolwarden features apply`. Until then `sudo spoolwarden status` names the units still running with the older one.
- Remote connections require a primary server. The read-only roles `service_r`, `web_r`, `helper_r`, `backup` and `inventory_r` use `target_session_attrs=primary` so their sessions can remain read-only. The writer roles `service_w`, `helper_w`, `inventory_w` and `owner` use `target_session_attrs=read-write`.
- Per-role credentials live in `/etc/filament-kit/enterprise/db/` (`root` `0700`, files `0600`) as `<process>.crt`/`.key` or `<process>.pass`. A `<process>.pass` file is one `.pgpass` line, `host:port:database:role:password` (write a `:` or `\` inside a field as `\:` or `\\`). `apply` writes `41-enterprise-db-remote.conf` using systemd `LoadCredential=` so `filament-kit.service` receives only `service_r`/`service_w` and `filament-kit-web.service` receives only `web_r`. The preset build and Filament Catalog update jobs receive the same as `filament-kit.service`, whose account they run as. The inventory services receive only `inventory_r`/`inventory_w`, each only when its file exists, with a default that stands for "missing": a file lost later does not stop the inventory. They also receive a copy of `database.xml` the same way. Root reads `helper_*`, `owner` and `backup` directly.
- **The Hub refuses to open the store** (and reports the exact reason in the Checks row) if:
  - TCP is configured without `sslmode=verify-full`, or `sslrootcert` is missing or set to `system`;
  - authentication would allow `password` or `md5`;
  - any configured role is a superuser or has `CREATEROLE`, `CREATEDB`, `REPLICATION` or `BYPASSRLS`;
  - any runtime role is a member of another configured role or owns any database object;
  - two processes share the same login role, or `current_user` differs from the configured role;
  - a configured login role may not log in, or may not connect to the database (`GRANT CONNECT ON DATABASE <database> TO <role>`);
  - the server is older than PostgreSQL 16 or the database encoding is not `UTF8`.

### Confinement and trust change for remote mode

In local mode the root setup helper runs with `PrivateNetwork=yes` and `RestrictAddressFamilies=AF_UNIX`. In remote mode,
`apply` writes a drop-in for `filament-kit-setup@.service` setting `PrivateNetwork=no`,
`RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`, `IPAddressDeny=any` and `IPAddressAllow=<pinned hostaddr>/32` so the
helper can reach the remote database over TLS. Moving the database onto another server places the remote
PostgreSQL administrators and host inside your Enterprise trust boundary (they can inspect or rewrite database rows;
audit tamper evidence still relies on `siem.anchor` heads held by your SIEM).

---

## 5. Monitoring and maintenance

### The `enterprise_db` Checks row

`sudo spoolwarden status`, the Hub page Overview, the Enterprise "Database" panel, the phone web app and the Android app (read-only) report the `hub.enterprise-db` check, with the module on or on a converted Hub:

| State | Meaning | Action |
|---|---|---|
| Connected (`ok`) | PostgreSQL major version, schema version and pool utilisation (`used/max`) | None |
| Unreachable (`fail`) | Database unreachable since timestamp; Enterprise sign-in paused (`503`) | The Hub's own cluster: `sudo spoolwarden enterprise db start`. A remote server: `sudo spoolwarden enterprise db status`, and `sudo spoolwarden features apply` if its CA certificate was changed |
| Schema too old (`fail`) | Database schema is behind what this Hub requires | `sudo spoolwarden update` |
| Schema too new (`fail`) | Database schema `compatible_from` is newer than this Hub supports | Update the Hub (or restore pre-migrate dump) |
| Rights refused (`fail`) | The database answers, but a role, ownership, encoding or TLS rule is not met; the row names the cause | Do what the row says, on the database server or in `database.xml` |
| Older credential in use (`warn`, its own row) | A unit started before a password or certificate file was changed | `sudo spoolwarden features apply` |
| Ignored recovery files (`fail`) | Legacy files cannot disable sign-in or network policy | See the break-glass runbook below |
| Database mode refused (`fail`) | The database mode does not allow the store to be opened; the reason code is shown | Follow the action in the row |
| Restore incomplete (`fail`) | A restore stopped mid-way; store stays closed | `sudo spoolwarden enterprise db restore --resume` (or `--abandon`) |
| Audit spool backlog (`warn`) | Spooled events are waiting to drain into PostgreSQL | `sudo spoolwarden enterprise db maintain` |
| Restore drill passed / failed (`ok` / `warn` / `fail`) | Latest monthly drill result; two failures in a row escalate | `sudo spoolwarden enterprise db drill` |
| Restore drill unavailable (`warn`) | The last drill could not run; the reason is shown | Follow the action in the row |
| Audit events refused (`warn`) | The database refused spooled events; they are not in the audit trail | Read the `audit.spool_broken` events and the `.refused` files in the audit spool folders, record what they hold, then remove the files |
| Cluster major old (`warn`) | Local PostgreSQL major is below the OS default | Install the new one first (`sudo apt install postgresql-<major>`), then `sudo spoolwarden enterprise db upgrade` |
| Data folder high (`warn`) | PostgreSQL data folder exceeds 80% full (`fail` from 90%) | Free disk space or review retention under Enterprise > SIEM Forwarding |
| Dead tuples high (`warn`) | Table bloat exceeds 30% dead tuples | `sudo spoolwarden enterprise db maintain` (or `REINDEX CONCURRENTLY`) |

Beside that row, a note (`hub.enterprise-db-roles`, `info`) says when a remote database lacks roles that this version adds,
until its administrator runs the new role script (`sudo spoolwarden enterprise db dba-script`). The note never replaces the
row above: the state shown is still the worst one. A second note (`hub.enterprise-db-locks`) says when a restore of the
database would be refused because `max_locks_per_transaction` is too low, and what to change (local database only).

### Other database rows in Checks

| Row | When it fails | Action |
|---|---|---|
| `hub.datastore-mode` | The mode is not healthy (the reason code is shown), or a backup's epoch was not recorded | Follow the action in the row |
| `hub.backup` | Converted Hub only: the last backup failed, no result is recorded or readable, or no backup has finished for too long. On the first day after the database is bound, no result yet is a note | No result yet: `sudo spoolwarden backup create`. Otherwise `sudo journalctl -u filament-kit-backup.service` |
| `hub.inventory-not-sent` | Inventory changes made before a restore were not confirmed and are not sent again | Look for them in the inventory (`sudo spoolwarden inventory not-sent` lists them), then `sudo spoolwarden inventory not-sent seen` |

### Logs and scheduled maintenance

- **PostgreSQL server log (local):** `/var/log/postgresql/postgresql-<major>-spoolwarden.log`.
- **Maintenance timer:** `filament-kit-db-maint.timer` runs `sudo spoolwarden enterprise db maintain` as root every 15 minutes. Each pass drains the root audit spool, calls `render.ensure_partitions()` (keeping 3 months ahead), applies monthly partition retention, batch-deletes expired flow rows and setup-code grants (<= 1,000 per batch), checks disk usage and dead-tuple bloat, runs weekly `ANALYZE` and runs the monthly restore drill.

### Reserved filament in stock advice

A print job that is assigned to a printer reserves filament on the spools it will use. The stock advice on the Hub page (**Spools** → **Spool recommendations**) subtracts the total reserved on each spool from its physical weight, including reservations marked `uncertain`, for everyone who may read the inventory. It does not show the job, owner, project or printer behind a total. A reservation belongs to one inventory and one registration of a spool number.

### Cleaning up old print files

Print Management keeps every print file until you set `print_files.keep_days`: `sudo spoolwarden config set print_files.keep_days 90`, or **Days since a file was last used** under **Production > Print files** on the Hub page (the right that changes Print Management's settings, `production.settings.manage`). `0`, the default, keeps files for ever; other values are 7 to 3650 days. A file's days count from its upload or from the latest job that used it, whichever is later.

The daily maintenance removes the bytes only. The job, its history, name, hash, sizes, weights and approvals stay, and the job shows when its file was cleaned up. Uploading the same file again brings it back. A file that several uploads share stays until every use of it is old, and a file that a waiting, running, held or unsettled job, a reservation, a recovery or an open upload needs is never removed. Nothing is removed while a recovery hold is set. The days that the clean-up counts move forward by at most two per daily run, so a clock that jumps ahead does not empty the store at once. Each run records the event `extension.print_management.files_cleaned` with the number of files and bytes; `sudo spoolwarden status` shows the setting, the last run and the next one.

A removed file cannot be brought back, except by uploading it again or by restoring a backup made before the run. A new job for a removed file is refused (`file_cleaned`), and a download answers `410 file_cleaned`. PostgreSQL uses the freed space again for new data; the database does not get smaller on the disk. The next backup does.

Rolling the schema back below 0080 removes the record of what was cleaned up: the files stay removed, and the older release does not know why.

---

## 6. Switching on, signing in, SSO and network

### Switching Enterprise on, in order

1. Enable and apply the module: `sudo spoolwarden features on enterprise && sudo spoolwarden features apply`. (This creates the local PostgreSQL cluster, applies the 4 base migrations, generates `ctx.key`, imports existing file events and sets up drop-ins. On a Hub that holds no data yet it cannot be undone: the Hub is then on PostgreSQL and Enterprise stays on.)
2. Create a local administrator: `sudo spoolwarden enterprise create-admin <name>`. Multi-user login cannot be enabled while no active administrator exists or while every sign-in method is off.
3. Enable multi-user login and review roles under Enterprise > Users & Roles. Sign in as the administrator before proceeding.
4. Enrol a second factor (`sudo spoolwarden enterprise mfa-enrol-code <user>`) and enable `mfa_require_admins`.
5. Configure additional local accounts or LDAP, SAML, OIDC and SCIM, testing each with a non-sole-administrator account.

The Hub refuses any policy change that would leave no active administrator able to sign in, and refuses mapping directory
or IdP groups to an administrator-class role.

**Client certificates (mTLS) are not a sign-in.** Enabling mTLS requires a client certificate signed by `mtls_ca.pem` on
the Hub's entire HTTPS port for every client (browsers, phones, desktop sync, Home Assistant). Loopback health checks use
`mtls_client.pem` when present. Test with a spare client first and keep root shell access ready.

### HTTP-01 forwarding for Hub certificates

Enterprise ACME renews the Hub's TLS certificate. A reverse proxy that terminates TLS needs its own
certificate. Remote's standalone Certbot handles that certificate separately.

1. Check that public DNS for each domain points to the proxy and that the firewall allows inbound
   HTTP on port 80 during issuance and renewal. The Hub needs outbound HTTPS to the certificate
   authority (CA) and a separate outbound HTTP path to each challenge host on TCP 80.
   By default, `filament-kit.service` restricts access to public addresses. The ACME allowlist
   covers the directory host only. Confirm that the service has an approved route to each challenge
   host. If you use the configured egress proxy, allow CONNECT to port 80 for those hosts.
   Keep the service restrictions in place.
2. Forward only `/.well-known/acme-challenge/<token>` to the Hub's configured HTTPS port. Preserve the
   entire path, including the token, without redirects or a web prefix. Have the proxy verify the Hub's
   certificate and hostname. If the Hub requires mTLS, configure the proxy to present a trusted client certificate.
3. Save the settings and select **Renew Now**. Saving alone does not test the route. Before triggering
   any challenges, the Hub must retrieve the exact expected response over HTTP for every pending domain.
   The CA checks reachability independently. A successful local check cannot guarantee external access.

If the check fails, verify DNS from both the Hub and the public internet, firewall rules, the forwarding
path and the proxy's TLS connection to the Hub. Even when inbound forwarding works, the Hub's own
request can fail. Check the service's outbound policy and any egress proxy logs, then correct the
problem and retry.

### Paired devices and device roles

With multi-user login on, older unscoped phone pairings need "Allow legacy device tokens"
(`sudo spoolwarden enterprise devices --legacy allow`). Slicer Sync uses a paired PC credential scoped to sync
operations. The PC owns its sync state, and the signed-in user's permissions are checked separately. During the
transition, a client that sends just its user session can sync only while that session has a current, unambiguous
link to a still-paired PC. The Hub records the link after verifying both credentials. If there is no valid link,
use the current Slicer Sync client to pair the PC again and sign in.

Enterprise device roles are mapped in `policy.device_role`. **No device key may ever name an administrator-class
role** (enforced in policy validation and database triggers):

| Device kind | Default role | Meant for |
|---|---|---|
| `legacy` (older unscoped pairings) | `device` | Legacy device calls without administration |
| `web` (Web unit) | `device-web` | Web app pages, the MCP connector's tools, preset writes |
| `intake` (Hub phone web app) | `device-intake` | Web unit calls plus voice and alert settings |
| `station` (Weigh Station) | `device-station` | Weigh Station calls only |
| `cli` (CLI pairing) | `device-cli` | Printer map, report and slots, spools, history |
| `ha` (Home Assistant) | `device-ha` | Home Assistant reads and controls |
| `reader` (Tag Reader) | `device-reader` | Tag Reader calls only |

Change mappings with `sudo spoolwarden enterprise devices --role KIND=ROLE`. Built-in device roles cannot be assigned to
user accounts or modified. Approving the MCP connector requires an enterprise administrator login while multi-user login
is on.

### Signing in

- **Local accounts:** passwords are stored in `identity.credential_password` as OWASP PHC scrypt hashes (`$scrypt$ln=17,r=8,p=1$...`, with transparent rehash on sign-in), minimum 12 characters by default, checked against common passwords, keeping a history of 5. Every local password and factor check runs inside the root helper; the Hub service never reads password hashes or TOTP seeds. Browser sessions expire after 8 h idle / 24 h absolute; client sessions after 30 d sliding / 90 d absolute (SSO/LDAP client lifetimes can be shortened via `sso_client_sliding_s` and `sso_client_abs_s`); default cap 10 sessions per user.
- **Second factor for local accounts:** TOTP authenticator app plus single-use salted recovery codes. First enrolment requires a single-use administrator enrolment code (valid 15 minutes), issued from Enterprise > Users or `sudo spoolwarden enterprise mfa-enrol-code <user>`. Adding a second factor when one is already active requires same-request step-up. `sudo spoolwarden enterprise reset-mfa <user>` clears second-factor credentials. Wrong authenticator, recovery or enrolment codes count toward lockout; a correct password alone does not clear the counter.
- **Federated accounts (SAML, OIDC, LDAP, SCIM):** hold no local second-factor credentials (enforced by database trigger `credential_local_only`). SAML and OIDC rely on the identity provider's MFA; LDAP has no second factor at the Hub. Federated sign-in never lands on a local account.
- **Lockout and sign-in lanes:** after `lock_max` (default 5) failures in `lock_window_s` (default 10 min), ordinary accounts lock until the window passes. Administrators are not locked out; instead each try waits 2 s doubling up to 300 s per account and per network (IPv4 `/24` or IPv6 `/64`). Sign-ins queue in per-account lanes (30-day known networks first, then admin allow-list / `web.lan`, then unknown networks capped at 3 waiting tries). Per-IP rate limits (default 20 in 5 min) also apply.
- **Android app and desktop sync (PKCE browser hand-off):** both clients open `/auth/client-login` with PKCE `S256` (Android via Chrome Custom Tab to `spoolwarden://auth/callback`; desktop sync via system browser to a loopback port), show a 5-minute single-use "Allow this sign-in?" consent page, and exchange the code at `POST /api/auth/exchange`, naming the `redirect_uri` the code was issued for (required; a different one spends the code). Client sessions minted via PKCE record the real first-factor `auth_method` (`local`, `ldap`, `saml` or `oidc`, never `pkce`). Pending sign-ins are capped at 20 per client IP and 100 per IPv6 `/64`.

### Setup code

Once an active administrator exists, the setup code is no longer an administrator credential under multi-user login. It
remains a required confirmation for removing the backup password, opening a backup, and backup/restore jobs. Trusted
computers do not stand in for an enterprise sign-in under multi-user login.

The setup code can bootstrap the first administrator when policy allows. A legacy fallback file cannot
restore that access after an administrator exists. Every
use of the setup code under multi-user login records `auth.setup_code_used` and raises the default Hub alert. On each
unlocked request (whether via explicit `X-Setup-Code` or a trusted-computer token), the helper issues a 60-second
per-request `auth.code_grant` held strictly in that single request's memory and dropped on response.

### Single sign-on and SCIM

- **SAML:** requires the IdP entity ID; every assertion issuer must match it. Responses must carry exactly one assertion (plain or encrypted) and either the assertion or response must be signed (AES-CBC encrypted assertions are refused). Accounts are keyed by `(source, issuer, subject)`. Group-to-role mapping runs in PostgreSQL (`policy.role_for_groups`), never assigns an admin-class role, and preserves an existing Hub-assigned admin-class role unless `admins_local_only` is on. A real role change automatically ends the account's sessions.
- **OIDC:** verifies ID tokens and back-channel logout tokens with PyJWT (`cryptography`) using SSRF-pinned JWKS fetches, enforcing PKCE, `iss`/`aud`/`azp`/`exp`/`iat`/`nbf`/`nonce`, `jti` replay protection (`federation.oidc_logout_jti`) and `sid`-based session revocation. Private endpoints are refused unless `allow_private_ip` is set.
- **LDAP:** requires `ldaps://` with a DNS hostname (an IP fails hostname verification) or `ldap://` with StartTLS; referrals are never followed. Hourly directory sync (enabled when `sync_interval_s > 0`) disables removed/disabled directory users and ends their sessions without touching users during directory outages. Re-keying after an LDAP host rename uses `enterprise_ldap_claim`.
- **SCIM 2.0:** `/scim/v2/` authenticated by a SHA-256-hashed bearer token (`federation.scim_token`). Filters supported: `userName eq "x"` and `externalId eq "x"`. SCIM cannot create local accounts, assign admin-class roles, or re-enable Hub-disabled accounts. Deprovisioning always succeeds even if it removes the last administrator (`enterprise.admin_login_lost` alert; recover with `sudo spoolwarden enterprise enable-local-accounts` and a local admin). Disabling or deleting an owner automatically disables their service accounts.

### Network, egress firewall and packages

- **Trusted proxies and same-host reverse proxies:** only connections from listed proxy CIDRs have `X-Forwarded-For` parsed (rightmost non-proxy address wins; missing header counts as non-LAN). While the Enterprise module is off and the database mode does not force sign-in, which includes a Hub in `HOME` without Enterprise, the Hub trusts no proxy (the login policy `multiuser_login` does not change this): it ignores the listed ones and `X-Forwarded-For` and uses the address that connected. **If a reverse proxy runs on the Hub host itself, add `127.0.0.1/32` (and `::1/128`) to trusted proxies** under Enterprise > Network Posture; otherwise loopback traffic is treated as local. The Hub raises status check `hub.proxy-untrusted` for 7 days whenever an unlisted loopback request carries `X-Forwarded-For`. Do **not** put `127.0.0.1` in the admin IP allow-list. **The phone page behind another proxy:** the installation's own router replaces `X-Forwarded-For` with the address that connected to it, so on the public address the phone page sees only that proxy. While the admin allow-list is on, administrators who come through a trusted proxy are refused there (`admin_ip_denied`), also when the proxy's own address is listed. They use the Hub's own port (8710) instead, where the trusted proxies above apply.
- **Admin allow-list:** restricts administrator actions and unauthenticated setup-code requests to listed CIDRs. While multi-user login is off, it also holds the phone page on the Hub and older unscoped pairings with full rights on `/api`; Home Assistant pairings, a pairing that only removes itself and calls from the Hub itself stay open. The phone page at a separate public address does not apply the list while multi-user login is off. Clear with `sudo spoolwarden enterprise clear-allowlist`.
- **Inventory on port 7912:** served only while a registered Klipper printer or a listed API client needs it. Whenever it is served, it binds all interfaces (`0.0.0.0`), for printers and for API clients alike. Access is the printer registry plus the API client list, nothing else. While Enterprise is on, the status row is fine when every admitted address is a registered Klipper printer's ("Klipper compatibility port open for the printers: ..."); with a listed API client, an address that is no registered printer's, or no printer, the row "Klipper compatibility port open to N printers and clients" fails. To close the port, remove the printers (Hub console, `#inventory/klipper`, then `sudo spoolwarden klipper-compat --pending`) and the API clients (Settings > Inventory > API clients or `sudo spoolwarden inventory api-clients`).
- **Outbound firewall:** `20-enterprise-egress.conf` restricts `filament-kit.service` to private ranges plus resolved IPs of enabled LDAP, OIDC, ACME and SIEM endpoints (never "any"). DNS changes are not detected automatically; refresh with `sudo spoolwarden enterprise egress`. Use `--proxy host:port` (`--no-proxy` to clear) to route OIDC, ACME and SIEM through an HTTP CONNECT proxy (LDAP still connects directly; literal private/loopback/link-local addresses remain refused).
- **Enterprise packages:** `features apply` installs PostgreSQL packages via `apt` (`postgresql-common`, `postgresql-<version>`, `postgresql-client-<version>`, `libpq5`; the version of the Hub's cluster, else this Ubuntu's default: 16 on 24.04, 18 on 26.04) and hash-pinned Python wheels (`psycopg`, `psycopg-pool`, `PyJWT`, `signxml`, `ldap3`, `cryptography`, etc.) from `enterprise-requirements.txt` with `--require-hashes`.

### Audit trail, hash chain and retention

- **Security events are always recorded** regardless of the "User activity audit" toggle. When Enterprise is on, all events are written into monthly-partitioned `audit.event` (partitioned by `stored_at`) via `api.event_append` inside the caller's transaction, last before `COMMIT`. Security events commit atomically with their state change (lock timeout aborts the transaction with `503`); non-security events use a savepoint and spill to the local audit spool on failure.
- **Continuous event IDs:** turning Enterprise on verifies and imports the base install's file events (`chain_version = 1`) and continues the gapless ID sequence and hash chain (`chain_version = 2`). Turning Enterprise off carries the ID and chain head back to `/var/lib/filament-kit/events/`; if the database is unreachable when disabling, IDs advance past the `events/db-high.xml` high-water mark by 10,000 and the next re-enable writes an `audit.chain_merge` event linking both heads.
- **Breaks in the event history:** nothing repairs, renumbers or drops a trail.
  - **Explained by rule** and named by `audit verify`: what retention removed (also a month a wrong clock removed between kept ones), the database heads of a switch off, and gaps an earlier version left, in the files or already in the database.
  - **Named, never passed over:** file events that were not taken into the trail, and events a note or chain head names that the trail does not hold.
  - **Everything else stops** the switch on (`features`) and the conversion (`datastore migrate`), changes nothing, and lists every entry, one per line, with its ids, dates and kind, and a code worked out from exactly that list. No stop comes without the list and the code. To go on all the same, root runs `sudo spoolwarden features apply --trail-word CODE` (conversion: `sudo spoolwarden datastore migrate --resume --trail-word CODE`), or a person who may switch Features types the code under Features on the Hub page, with a fresh sign-in. The trail then holds an event with who, when, which ids, "not explained", and `audit verify` names it from then on and exits 0, also after retention has removed events beside it. Another entry, one more missing id, or a listed event changed once more gives another code.
  - The kinds: events missing between two others; the start missing; a chain head that names an event the trail does not end with; an event that was changed (it stays named as changed for as long as the trail holds it); an event without a readable hash; a file event with a text longer than the database takes, kept shortened (the full text stays in the event files only); a file event the database cannot take, or of a kind only the database writes (left in the event files, and named); a record of removed events, or a merge record, that no longer fits the events around it; a removal in the database's prune log that no record shows; and, for a failure of the check that none of these describes, its own text. Events that are missing may have been removed by someone, and nobody can tell afterwards.
  - A removal in the prune log counts as shown once retention has dropped the month that held its record. `audit verify` alone also lists a failure against the SIEM's anchors; no code covers that.
- **SIEM forwarding:** reads `audit.event` using cursors in `audit.siem_target` (at-least-once delivery, exponential backoff, `siem.gap` on pruned/overflowed backlogs > 10,000, Checks warning after 5 consecutive failures). Syslog over TLS (octet counting) is the default; plain syslog warns; loopback/link-local syslog is refused; private webhooks require `allow_private_ip`. Forwarding changes, disabling Enterprise and restores attempt a 5-second notice to the previous SIEM target (best-effort; not guaranteed if the SIEM is unreachable, and always recorded in `audit.event`).
- **The hash chain (unkeyed; SIEM-anchored):** every security event hashes its canonical payload (`sw-event-v2`) with the previous security event's hash inside `api.event_append`. While SIEM forwarding is on, the Hub sends an hourly `siem.anchor` event carrying the chain head (even when idle, as a heartbeat). **Tamper evidence exists only against anchors already held by the SIEM:**
  - Events written **after the newest anchor held by the SIEM** (up to roughly one hour of tail events) are not yet anchored and could be altered by someone with superuser/owner/DBA access without contradicting existing SIEM anchors.
  - **With SIEM forwarding off, no anchors are sent**, so there is no tamper evidence for that period. Because the hash chain is unkeyed, anyone who can rewrite the database (or who controls both the Hub database and the SIEM) can recompute a self-consistent chain. Keep SIEM forwarding on and protect SIEM-stored anchors.
  - Non-security events (`outside-chain`) are not part of the security chain. Export the trail at any time (even with Enterprise off) with `sudo spoolwarden enterprise audit export`, and check it with `sudo spoolwarden enterprise audit verify --anchors FILE`, where FILE holds the `siem.anchor` events (or `head_id`/`head_hash` pairs) the SIEM received.
  - The audit export and the forwarded events hold each event exactly as it was stored, because the chain is checked against it. Secrets that an event quotes (for example the address in a database error) are not taken out of them, as they are on the pages and in the activity export.
- **Effective retention:** `audit_keep_days` is `siem.retention_days` when it is above 0, else `events.keep_days` (capped at 3,650 days) with an **Enterprise floor of 365 days**. Lower base-install `events.keep_days` values are automatically raised to 365 while Enterprise is on (with a notice), and `siem.retention_days` values of `1`–`364` are refused while Enterprise is on (`0` follows `events.keep_days`, default 400). The field **Local audit retention** under **Enterprise > SIEM Forwarding** takes 365 to 3,650 days and may be longer than `events.keep_days`; a longer time counts from the next maintenance run (at most 15 minutes), and records already removed do not come back. Retention drops whole monthly partitions (`DETACH PARTITION` + `DROP TABLE`) in a single transaction, recording an anchor in `audit.prune_log` and `audit.pruned`, and refuses to drop any partition whose highest event ID has not yet been delivered to an active SIEM target.

---

## 7. Upgrades and rollbacks

- **PostgreSQL minor versions:** arrive through normal Ubuntu `apt` security updates. Sign-in and Enterprise changes pause briefly (returning `503 ent_db_unavailable`) while the cluster restarts, then resume automatically.
- **PostgreSQL major versions (after upgrading Ubuntu):** Ubuntu 24.04 offers only PostgreSQL 16. After an upgrade to 26.04, run the installer once more (the Hub does not start before that). The database stays on 16 and works, but 26.04 has no package of 16, so it gets no more updates from there. Then run `sudo apt install postgresql-18`, and then `sudo spoolwarden enterprise db upgrade`. It stops Hub units, the preset build's path unit and the Filament Catalog timer, takes a pre-upgrade dump, runs `pg_upgradecluster` to the target major, re-verifies configuration, grants, policies and start-up self-checks, and restarts the units while keeping the old cluster stopped until you run `sudo spoolwarden enterprise db upgrade --drop-old`. If the upgrade fails, the path unit and the timer are started again. The Checks row warns whenever the local cluster major is below the system default.
- **An update that was cut** (power, a closed session) while or after the database was migrated is finished by one command: `sudo spoolwarden update`. It migrates what is left, sets the Hub up and starts it, without asking the release server and without a reboot.
- **Schema migrations:** `modules apply` and updates run `sudo spoolwarden enterprise db migrate` as `sw_owner` in a single transaction (taking a pre-migrate dump to `/var/backups/filament-kit/pre-migrate-<from>-<to>-<date>.dump` when migrations are pending). If a migration fails, the entire transaction rolls back and the updater restores the previous release.
- **Rolling back a Hub release:** schema changes follow an expand-and-contract discipline (`compatible_from` only advances one release after an expansion). When an older release runs `db migrate` over a newer compatible schema (`compatible_from <= required`), it applies nothing, never drops or revokes anything, and renders only its own manifest entries additively. If the target release is older than `compatible_from`, `sudo spoolwarden update --rollback` refuses before installing anything, and the Hub keeps Enterprise closed with a Checks row directing you to update or restore the pre-migrate dump.

---

## 8. Backup, restore and disaster recovery

### Logical snapshot dump

`filament-kit-backup.service` and manual backups (`sudo spoolwarden backup create` or the Backup tab) include
`enterprise/spoolwarden.dump` created as `sw_backup` using a consistent exported snapshot (`pg_dump --snapshot=<id> --data-only --format=custom --compress=zstd:1 --enable-row-security`; `--compress=6` with a client without zstd). The included schemas and excluded tables come from `manifest.xml`:

- **Backed up:** accounts, credentials, policy history and derived rows, roles and grants, service accounts, encrypted configuration secrets, SAML/OIDC replay caches, revocations, audit events, conditions and SIEM targets.
- **Excluded (`schema-only`):** active sessions, seals, seal credentials, pending sign-ins, proofs, PKCE codes, code grants, lockout counters/attempts, known-network markers, enrolment codes, helper attempts, OIDC flows and SAML requests. Every restore therefore signs everyone out.

### Encryption, keys and key transport

- A **backup password is required** while Enterprise is on; backups are encrypted (`.zip.enc` / `.tar.gz.enc`).
- **Neither `master.key` (nor its systemd credential), nor `mfa.key`, nor `backup_password`, nor `/etc/filament-kit/enterprise/db/*`, nor `restore-pending.xml` is ever included in a backup.**
- To carry the master key to a new or rebuilt Hub: run `sudo spoolwarden enterprise key-export --out FILE` (passphrase >= 12 characters, mode `0600`, refuses overwrite), copy it securely, and run `sudo spoolwarden enterprise key-import FILE` on the destination Hub. Both operations (including refused attempts) are audited.
- `sudo spoolwarden restore <zip> --disaster` (Hub on PostgreSQL, its own backup) skips the never-wider rules: accounts, credentials, roles and policy come back as the backup has them, service-account keys and the SCIM token are invalidated. Paired devices, readers and connector tokens come back as the backup had them: remove again any you removed since that backup. It asks for its typed confirmation even with `--yes`.
- A restore onto a new machine does not restore the backup's certificate: the new machine has its own. Paired devices notice the change and must be paired again. The restore shows the new fingerprint before the confirmation and when it ends; compare it on each device before you trust the certificate (`sudo spoolwarden certificate` shows it again).
- Backups skip symlinks, hard links and paths longer than 1,024 characters and log what was skipped.

### Automatic verification and monthly restore drills

At write time, backups record the dump SHA-256, PostgreSQL major, schema version, `compatible_from`, per-table row counts,
chain head and partition ranges, and verify the table of contents with `pg_restore --list`.

Once a month (or on demand via `sudo spoolwarden enterprise db drill`), the maintenance timer runs the production
restore sequence (`store/restore.py`) against a temporary PostgreSQL cluster under `/var/tmp/spoolwarden-drill-<rand>`
using a read-only snapshot of live security state (never writing the production host marker). It verifies row counts
(accounting for never-wider removals), runs chain verification from anchor to head, runs the start-up self-check and five
sample RLS reads, deletes the temporary cluster, and updates the Checks row (two consecutive failures escalate).

### Restore a Hub on PostgreSQL

`sudo spoolwarden restore` restores the backup of a Hub on PostgreSQL. `enterprise db restore` is refused on such a
Hub.

A Hub that is not on PostgreSQL, whose user database is emptied or gone, is brought back with
`sudo spoolwarden enterprise db restore <backup file> --disaster` and then `sudo spoolwarden restore <backup file>`.
The file can be the `.zip`, the `.zip.enc` or a nightly `.tar.gz` / `.tar.gz.enc`. The restore's refusal names this
command.

**Before you start** have:

- The backup zip, made by this Hub after it moved to PostgreSQL, by this release or an older one. A backup of another
  installation is refused.
- The backup password. The command tries the one saved on the Hub, then asks; `--password-file FILE` reads it from a
  file.
- The enterprise master key the backup was made with. A new or rebuilt machine needs the `enterprise key-export` file
  and its passphrase. It is in no backup. If it is lost for good, `restore ZIP --without-sealed-secrets` removes the
  sealed secrets and names what to set up again, including who can sign in.
- A local database. With a remote PostgreSQL server the command is refused: its operator restores it (see "Restore into a database on a remote PostgreSQL
server").

The Hub is stopped while it runs: the Hub service, web app and setup page, the inventory and Weigh Station services
and the scheduled jobs. It refuses, changing no data, while a Hub job runs, a Weigh Station save or an inventory
change is still waiting, or the database kept from an earlier restore is still there (`restore --drop-kept` removes
it).

**Same machine.** Run `sudo spoolwarden backup create` first: the files the restore replaces are not kept. Then run
`sudo spoolwarden restore ZIP` and type `restore`. `-y` skips that word. The command reads the backup password saved
on the Hub and the master key the Hub has; the password is typed only if the saved one does not open the zip. Everything written since the backup leaves the
Hub's database. Accounts, devices, tokens and roles that you have since removed or narrowed are not brought back (see
"Never-wider rules"). `--disaster`, on the same machine only, skips those rules and always asks.

**Switch the old Hub off first.** When the restore goes to another machine, switch the old Hub off before you begin
and leave it off. Two Hubs would both send work to the same printers, and whatever is written on the old one after its
backup is lost.

**New or reinstalled machine.** From a release tarball of the backup's release or newer:

```bash
sudo ./install.sh --modules server,enterprise --restore ZIP --password-file FILE --key-file KEYFILE [--with-host-files]
```

- Do not set Enterprise up first with `features on enterprise`: on an empty Hub that activates an empty database of its
  own, and the backup is then refused as another installation's. The refusal names `install.sh --restore`.
- The installer does not ask for the typed word `restore`, and without `--password-file` it cannot open the backup. It
  asks, in this order:
  1. The display name shown in the phone app. Enter keeps the machine's name.
  2. `Use the default storage locations? [Y/n]`. Enter keeps them.
  3. The passphrase of the key file.
  4. Whether to replace this Hub's master key with the one in the file, `[y/N]`. Answer `y`. Enter means no: no key is
     imported, nothing is restored, and the installer stops; go on as below.
- The backup password is in no backup. The one that opened the zip becomes the new machine's backup password, so the
  nightly backup goes on; `sudo spoolwarden backup password` changes it.
- Nothing is sent outward from a new machine until you turn it on again: webhook rules, project subscriptions, queued
  deliveries, library pointers, forwarding the audit trail to a log server and automatic certificate renewal. Inventory
  changes still waiting to be sent are not sent.
- `--key-file` needs a terminal. If the installer stops after setting Enterprise up, import the
  key with `sudo spoolwarden enterprise key-import KEYFILE` if that is still to do, then run
  `sudo spoolwarden restore ZIP`.
- `database.xml` is never restored: the new machine keeps the one its set-up wrote. It keeps its own certificate too,
  so paired devices must be paired again; compare the fingerprint the restore shows.
- Accounts, devices, the inventory client list, phone notification subscriptions and certificate pins come back as the
  backup had them. Check them and remove again any you had removed.
- The key for authenticator codes (`/etc/filament-kit/root-mfa/mfa.key`) is in no backup. The restore names the
  accounts whose codes cannot work, when it ends and in the system log (`journalctl -t spoolwarden-restore`). Run
  `sudo spoolwarden enterprise reset-mfa USERNAME` for each; if sign-in then asks for an enrolment code,
  `sudo spoolwarden enterprise mfa-enrol-code USERNAME`.

**A home backup** (of a Hub not on PostgreSQL). If it goes to another machine, switch the old Hub off first. On a Hub already set up, `sudo spoolwarden restore ZIP`; type
`restore`, and the backup password if the zip is encrypted and the saved one does not open it. On a new machine,
`sudo ./install.sh --restore ZIP --password-file FILE`: nothing is typed, and the password is read from the file. Without
Enterprise no master key is involved.

**A home backup with Enterprise on, onto a new machine.** The accounts are in the backup's Enterprise database, which
is restored first, by itself:

1. `sudo ./install.sh --modules server,enterprise --restore ZIP --password-file FILE --key-file KEYFILE`. It asks as
   above (`KEYFILE` is the old Hub's `enterprise key-export` file). It ends with "the live Enterprise database has no users or
   service accounts": that is expected on a new machine.
2. `sudo spoolwarden enterprise db restore ZIP --disaster --password-file FILE`, and answer `y`. It ends with
   "restored (disaster)" and names the accounts whose authenticator codes no longer work.
3. `sudo spoolwarden restore ZIP --password-file FILE`, and type `restore`. It ends with "Restored. The Hub is back."
4. For each account it named: `sudo spoolwarden enterprise reset-mfa NAME`. Enrol again at sign-in; if sign-in asks for
   an enrolment code, `sudo spoolwarden enterprise mfa-enrol-code NAME`.

Service-account keys and the SCIM token do not work after step 2 and must be issued again.

**With or without the Hub's own files.** The certificate and its key, the setup code and lockout, the trusted
computers, the certificate request keys and the mTLS files stay as this machine has them. `--with-host-files` replaces
them with the backup's. On a new machine give `--with-host-files` to `install.sh`; on the same machine give it to
`sudo spoolwarden restore`.

**From the setup page.** On a Hub on PostgreSQL with its own database server, **Settings > Backups and restore** takes
a backup of this Hub and runs the same command: it asks for the backup password when the saved one does not open the
zip, and for the typed word `restore`. Before the upload it names what is typed on the Hub instead:
`--without-sealed-secrets`, `--disaster`, `--with-host-files`, `enterprise key-import` and `restore --drop-kept`. The
page is away while the Hub is stopped. A Hub that is set up for PostgreSQL and not on it yet does not restore such a
backup from the page: it names the command. With a remote server the page offers no restore.

The result lists what was switched off or left out, such as webhooks. Read it before you close the terminal.

**What is kept afterwards.**

| Kept | For how long | To remove |
|---|---|---|
| The database from before, `spoolwarden_before_restore` (on a new machine the installer's empty one) | Until you remove it; the next restore is refused while it is there | `sudo spoolwarden restore --drop-kept` |
| New machine: the installer's empty stores, under `/var/lib/spoolwarden-authority-archive/` | 90 days | Removed by itself |
| `cert.pem.from-backup`, `key.pem.from-backup` or `.before-restore` files in `/etc/filament-kit`, when your own working pair was kept | Until you remove them | Delete the files; they include a private key |
| `/etc/spoolwarden-authority/restore-prior-kept`, the earlier files when the restore's list of them was lost | Until you remove it | Delete the folder |

`--drop-kept` shows the database's name and size and the date of the restore that kept it, and asks you to type
`remove` (`-y` skips that). It removes nothing while a restore is unfinished, or unless the Hub's database and the kept
one are what the record says they are and carry the marks of the same finished restore. Remove it only once you are sure the restore is good.

### Restore into a database on a remote PostgreSQL server

The Hub creates, renames and drops no database on a remote server. A backup is brought back into a new, empty database
that the database administrator makes; the Hub then checks it and binds itself to it. The Hub's own files (settings,
master key, certificates) are not touched: the Hub must still have the master key of the backup.

In the examples `spoolwarden` is the old database name (`dbname` in `database.xml`), `spoolwarden_new` the new one and
`hub-backup.zip` the backup.

1. **Freeze the writers.** On the Hub, stop its services and timers and leave them stopped until step 6. If the old database still
   works, make the backup now, after the stop, so nothing is written after it:

   ```bash
   sudo systemctl stop 'filament-kit.*' 'filament-kit-[!v]*' 'spoolwarden-[!v]*'
   sudo spoolwarden backup create
   ```

   A label reader installed on this Hub keeps running: it does not write to the database.

2. **Another server only.** Put its address (`host`, `hostaddr`, `sslrootcert`) in `database.xml` and its credentials in
   the folder `db/` beside it (step 4 shows where that is). Leave `dbname` as it is.

3. **Make the empty database.** On the Hub:

   ```bash
   sudo spoolwarden enterprise db dba-script | sed 's/\bspoolwarden\b/spoolwarden_new/g' > new-database.sql
   ```

   The database administrator runs it as a superuser (`psql -d postgres -f new-database.sql`), adds `spoolwarden_new`
   to the database names of the `hostssl` line in `pg_hba.conf` and reloads PostgreSQL. On another server the
   administrator also sets the role passwords.

4. **Bring it to the backup's schema.** With password sign-in (`<process>.pass` files), first change the database name in
   those files: each line names the old database, and the commands below would fail with `fe_sendauth: no password
   supplied`. Put `*` in its place, so that the line serves both the old and the new database. On the Hub (this edits every
   `.pass` file as root and keeps its owner and mode):

   ```bash
   sudo sh -c 'sed -i "s/:spoolwarden:/:*:/" /etc/filament-kit/enterprise/db/*.pass'
   ```

   With client certificates there is nothing to change. Then, on the Hub:

   ```bash
   sudo spoolwarden datastore migrate-schema --database spoolwarden_new --archive hub-backup.zip --out /root/db-load
   ```

   It asks for the backup password when it needs one (or `--password-file FILE`). `--to VERSION` checks that the backup
   has the schema version you expect. The folder `/root/db-load` gets the database dump and the list of what is loaded.

   If this step was stopped part way (power loss, a lost session), the folder `/root/db-load` may be left behind and may
   hold the database unencrypted: remove it (`sudo rm -r /root/db-load`), then run the step again. If it then says the
   database is not empty, drop `spoolwarden_new` and repeat step 3.

5. **Load the data.** Copy the folder to the database server. A PostgreSQL superuser runs, inside it:

   ```bash
   pg_restore --data-only --disable-triggers --single-transaction --exit-on-error --use-list=restore.list --dbname=spoolwarden_new spoolwarden.dump
   ```

   Run it exactly so. Step 6 compares the loaded tables with the backup's and refuses a load that differs from them.
   The folder holds the database unencrypted: remove every copy afterwards.

6. **Check and bind.** On the Hub:

   ```bash
   sudo spoolwarden datastore rebind --database spoolwarden_new --archive hub-backup.zip
   sudo spoolwarden modules apply
   ```

   `rebind` compares every table's row count and digest with the backup's, asks you to type `bind`, migrates the
   database forward, takes away again every account, role, session and device that the old database no longer has,
   switches off webhook rules and project subscriptions, checks the audit chain and the privileges, and only then names
   the new database in `database.xml` and writes the record. Then it starts a new print admission epoch, with prints
   held. A stop before `database.xml` and the record change leaves the old binding; a stop after that leaves the Hub
   bound to the new database with the run unfinished. In both cases run the same command again, with the same backup: it
   goes on or finishes, and says so, and says again what there is to check.

   When the old database cannot be read (another server, it is gone, or it is damaged), add `--disaster`: accounts,
   devices and connector tokens are then as the backup had them and you check them yourself. Sessions are ended, every
   service account is switched off and the SCIM token is removed: issue new keys and a new token.

Drop the old database when you are satisfied; the Hub does not use it any more.

| Refused because | What to do |
|---|---|
| the archive is of another installation | Use a backup of this Hub. |
| the folder for `--out` exists | Name another one. If a stopped run made it, remove it: it may hold the database unencrypted. |
| not a lowercase PostgreSQL identifier, or a reserved name | Give the new database a name of lowercase letters, digits and `_`, such as `spoolwarden_new`. |
| the database is not empty | Drop it and make a new database (step 3). |
| it is the database this Hub is bound to | Name the new one. |
| not prepared by `migrate-schema`, or holds no data | Do steps 4 and 5. |
| the loaded tables differ from the archive | Drop the database and repeat steps 3 to 5 with the command as written. |
| the bound database cannot be read, or the server is another one | Repeat step 6 with `--disaster`. |
| the services are running | Stop the named units, then repeat. |
| Weigh Station saves have not finished (said after you type `bind`) | Ending a save needs the inventory service, which step 1 stopped: `sudo systemctl start filament-kit-inventory.service`. `sudo spoolwarden status` shows each unfinished save with its command, `sudo spoolwarden inventory end-save <number>`; the number is the save's own, not the spool's, and a save is listed five minutes after its spool was made. Run those, stop the service again with `sudo systemctl stop filament-kit-inventory.service`, then repeat step 6. |
| inventory changes are still waiting to be sent (said after you type `bind`) | Start the Hub, let it send them, and begin again at step 1 with a new backup. Or add `--disaster`: they are not sent. |

### An interrupted restore

Once an unfinished restore has begun to replace the database, the Hub is held: its services stay stopped, a restart
does not change that, and updates and removal refuse. A restore that stopped earlier has replaced nothing: after a
restart the Hub runs as it was, and `status` and `datastore verify` do not mention the restore. End it with
`restore --abandon`, or with `--resume` if the command names only that, then run the restore again. The reason is `restore_interrupted`. The message names the word that can go on; when it names both,
choose:

| Command | Result | Data |
|---|---|---|
| `sudo spoolwarden restore --resume` | The restore is finished | The restored database stays. What was written after the backup is only in `spoolwarden_before_restore` |
| `sudo spoolwarden restore --abandon` | Back to how the Hub was | The earlier database returns with all it held; the loaded copy is dropped, with anything in it |

- Stopped while loading, or before the Hub's database was replaced: `--abandon` only. It keeps what the Hub wrote in
  the meantime.
- Once the Hub is bound to the restored database: `--resume` only.
- A file you changed after the restore placed it is kept and named.
- A lost or damaged restore note or mode record is written again from the other, and the command says so.

If no word is named, the message says why. PostgreSQL does not answer: get it running, then try again. The databases
are not as a restore leaves them: change nothing until you know which one is the Hub's. To get help, bring the message,
the output of `sudo spoolwarden datastore verify` and of `sudo -u postgres psql -h /run/spoolwarden-db -p 5433 -l`, the
backup zip and a copy of `/etc/spoolwarden-authority`. Do not drop or rename a database or edit those files first.

### Restore runbook (`--resume`, `--abandon`, `--allow-wider`)

This is for a Hub not on PostgreSQL. Run `sudo spoolwarden enterprise db restore DUMP [--allow-wider | --disaster]` or start a normal restore job from
the Backup tab. Use `--resume` or `--abandon` for an interrupted restore. Restore runs in six crash-safe steps while
keeping the Enterprise store closed:

0. Writes `/etc/filament-kit/enterprise/restore-pending.xml` (`step="started"`).
1. In normal mode, takes a pre-restore dump and records live security state to `/var/backups/filament-kit/restore-<id>/live.xml` (root `0600`). Unreadable live state stops the normal restore. With explicit `--disaster`, records `mode="disaster"` and skips the pre-restore dump.
2. In one transaction as `sw_owner`: writes `restore_state.restore_pending` (`step="schema"`), drops data schemas (`ops`, `identity`, `auth`, `federation`, `policy`, `audit`) plus `ctx`, `api` and `v_*` (keeping `restore_state`), rebuilds the schema up to the dump's version (`migrate --to <v> --no-render`, RLS not yet forced), creates partitions for the dump's ranges, and clears migration seed rows so data-only load never hits duplicate keys.
3. Runs `pg_restore --data-only --single-transaction --role=sw_owner` and advances markers to `loaded`.
4. In one transaction as `sw_owner`: migrates forward to the current schema version, applies the **never-wider rules** (strictly in order: live policy first, then live roles/grants, then accounts/credentials/service accounts/SCIM), raises `audit.chain_head.last_id` so event IDs never repeat, writes a fresh `ctx.key`, renders the full manifest (grants, forced RLS, policies, views), runs the end-of-migrate RLS gate, appends `audit.restored` and deletes `restore_state.restore_pending`.
5. Removes `/etc/filament-kit/enterprise/restore-pending.xml` (retaining `restore-<id>/` for 7 days) and restarts the units.

**Crash recovery:** while either `/etc/filament-kit/enterprise/restore-pending.xml` or `restore_state.restore_pending`
exists, every process refuses to open the Enterprise store (`503 ent_db_unavailable`):

- **`--resume`:** resumes cleanly from whichever step was interrupted (after step 2 or 3 it restarts cleanly from step 2 using the saved dump and `live.xml`; after step 4 it verifies the render gate, removes the host marker and starts the units).
- **`--abandon` (same-host restore):** if interrupted before step 2, removes the marker file; if interrupted at or after step 2, replays the restore sequence using the pre-restore dump and `live.xml` to put the previous state back.
- **`--abandon` (disaster mode, no pre-restore dump):** removes **only** `/etc/filament-kit/enterprise/restore-pending.xml` and deliberately leaves `restore_state.restore_pending` in the database so the store remains closed until a clean restore completes.

### Held print work after a restore

With Print Management, a restore holds every open attempt, claim and material reservation as `uncertain`, and job intake stays closed. `sudo spoolwarden datastore verify` names a restore that is not finished, with the command that ends it, and fails.

Do these steps in this order.

1. Run `sudo spoolwarden print-management admission-anchor --recover`.
2. On the Production page, show the jobs in state `recovery_held`, open each one and look at the printer.
3. Press **Reconcile** on the attempt and record what you saw. The run identity is filled in with the run the Hub recorded; leave it unless the printer shows another run. Where the form asks for the **Command outcome**, say whether the printer took the command. `not_started` is refused for a print that had started.
4. Under the same attempt, choose for its filament: **Release** gives the grams back (a print that has ended or never started); **Keep** holds them for the print until its usage is confirmed (a print that started). A running or paused print can only be kept, a print that never started only released. Neither changes the spool's recorded weight. Both need `production.execution.reconcile`, ask for evidence and are recorded.
5. Run `sudo spoolwarden print-management admission-anchor --clear-recovery-hold --evidence "..."`, then `sudo spoolwarden print-management admission-anchor --open-intake`. The Hub now takes new jobs. The jobs from before the restore are still held.
6. Open the **Reconciliation** tab of the Production page. Each entry there is one submitted job; **Open the job** shows which. Press **Reconcile** on the entry, choose `retained_original` (the job is still wanted) or `already_fulfilled` (it must not be made again) and record why. This needs `production.submissions.reconcile`. It is refused while a print of the job still runs or its kept grams are not confirmed; do it after that. The tab lists the newest 100 submissions made without a project.
7. A job that was waiting for a printer is then `held`. Open it and press **Release** to queue it again.

### Never-wider rules and `--allow-wider`

On a same-host restore (`live.xml` present), restored data never widens access beyond what was live immediately before
the restore:

- **Policy (applied first):** the live latest policy document (with its source settings, group rules and device roles) is appended as a new version on top of restored history so an older backup cannot weaken MFA, `admins_local_only`, session lifetimes or group mappings.
- **Roles and grants (applied second):** the live custom role set and grants replace the dump's (built-in roles stay untouched), and any restored account whose role no longer exists live is removed.
- **Accounts, credentials, service accounts and SCIM (applied third):** accounts present in the dump but deleted live are deleted; accounts in both keep `active = live AND dump` and the live role; live credentials replace dump credentials so revoked factors and old passwords never return; service accounts keep only live entries with live hashes/disable state; the SCIM token keeps the live hash.
- **`--allow-wider` (root-only, interactive confirmation):** skips the account, credential and service-account narrowing rules so you can recover an account deleted by mistake. Live policy and roles are **always** carried forward.

### Disaster recovery and moving to another host

**A new machine.** Restore the whole Hub from its backup zip with `install.sh --restore`, and do not turn Enterprise on
first: on a Hub without data that starts PostgreSQL, where `enterprise db restore` is refused and Enterprise cannot be
turned off. The steps are in [Restore a Hub on PostgreSQL](#restore-a-hub-on-postgresql): "New or reinstalled machine"
for a Hub on PostgreSQL, "A home backup with Enterprise on, onto a new machine" for any other. A database dump alone
does not bring a Hub back on a new machine; you need the backup zip and the key file.

**The same machine, on a Hub not on PostgreSQL, when its user database is emptied or gone.** Run
`sudo spoolwarden enterprise db restore DUMP --disaster`. `DUMP` is a database dump with its `.manifest.xml` beside it,
or the Hub's backup zip (then run `sudo spoolwarden restore ZIP` after it).

The flag is required for disaster mode. A restore with or without `--allow-wider` refuses a principal-bearing dump
when the target has no users or service accounts unless you chose disaster mode. Use a normal restore for a populated
host when its live access policy and account restrictions must carry forward.

In disaster mode, the dump's policy, roles and password hashes stand, while **all service-account keys and the SCIM bearer
token are invalidated** and must be reissued. Because TOTP seeds are encrypted under the host's root MFA key
(`/etc/filament-kit/root-mfa/mfa.key`, which is never backed up), **all TOTP accounts must re-enrol after a restore to
another host** using `sudo spoolwarden enterprise mfa-enrol-code <user>` (until `root-mfa key-export` is built in a later
release). On the same host with its `mfa.key` intact, TOTP credentials keep working.

---

## 9. Break-glass runbook

### Behaviour when the database is unreachable

If PostgreSQL is stopped or unreachable, Enterprise **fails closed**:

- Every Enterprise sign-in (local, LDAP, SAML, OIDC, PKCE, service accounts, SCIM) and session check returns HTTP `503` (`ent_db_unavailable`), never `401`, so clients keep their tokens across transient outages.
- `ctx.public_policy()` fails closed (login assumed required, administrator assumed to exist, legacy device tokens refused).
- The preset build and the Filament Catalog update do not start a database that was stopped by hand: they end with an error, and `status` says what failed, when, and what happens next. A preset build still waiting is started again by the Hub when the database is back (in its 5-minute round) and when the Hub restarts.
- The daily Filament Catalog update never gets the master key: it is the job that talks to the internet. For a stored GitHub token and for its event log entries it asks the Hub over `jobs.sock` in the Hub unit's runtime directory (`0600`, the service account and root only), which opens that one token and records `catalog.changed` events and nothing else. While the Hub is stopped or restarting, a public catalog still updates, a private one fails and says the token was not used, the next daily run tries again, and the run's event log entries are said to be lost (they are not queued). `sudo spoolwarden catalog update` and the Hub page have the key and do not use the socket.
- Base Hub functions that need no Enterprise user (inventory sync, printer bridges, TLS listener, `/api/hub`) keep running. The Hub page does not open: it answers `503` with "Enterprise database is unavailable. Sign-in and changes are paused until it returns.", so its Checks cannot be read there. `sudo spoolwarden status` and `sudo spoolwarden enterprise db status` show the `enterprise_db` row.
- Alerts from the Checks wait for whatever cannot be read (all of them while the database does not answer, a restore is unfinished, the schema does not fit or no connection is free; one row or step when only that read fails): none is raised or cleared, `status` has a row that says so, and the Hub's log has one line when the wait begins and one when it ends.

### Recover access at the root terminal

Use SSH or the Hub keyboard. The setup page has no emergency exception, even over loopback.

1. If PostgreSQL is down, check `sudo spoolwarden enterprise db status` and restore service first.
2. Run `sudo spoolwarden enterprise reset-password <username>` for a local account. If there is no administrator,
   run `sudo spoolwarden enterprise create-admin <username>` instead.
3. To revoke all sessions and clear lockouts, run `sudo spoolwarden enterprise emergency-unlock`. This requires
   the database and leaves the sign-in policy unchanged. For a specific problem, use `enable-local-accounts`,
   `reset-mfa`, `clear-allowlist` or `revoke-all-sessions` under `sudo spoolwarden enterprise`.

Checks reports ignored legacy files. On each affected host, use `sudo spoolwarden enterprise break-glass clear`
to remove `break-glass.xml` and `sudo spoolwarden enterprise setup-code-fallback off` to turn off the old
fallback. Both commands work without PostgreSQL. During an outage the Hub keeps the last known network
policy in `network-lkg.xml`. Without that file, the presence of `mtls_ca.pem` requires client certificates.

- **Works without the database:** `break-glass clear`, `setup-code [--new] [--revoke-trusted]`, `enterprise setup-code-fallback off`, `enterprise key-mode`, `enterprise key-export`, and `enterprise db status|start|restore|upgrade`.

### Audit spools during outages

While PostgreSQL is unreachable, root commands and the root helper append hash-chained XML files to
`/etc/filament-kit/enterprise/audit-spool/` (root `0700`, also mirrored to the system journal), and the Hub service
spools to `/var/lib/filament-kit/enterprise/audit-spool/` (`filament-kit` `0700`, with the same trust boundary as the
service). When PostgreSQL returns, the helper, maintenance timer and service drain their spools through
`api.event_append` using `audit.spool_seen` for exactly-once deduplication; a missing or tampered spool file records a
high-severity `audit.spool_broken` event.

---

<a id="10-growth-paths"></a>
## 10. Deployment limits

Enterprise supports a local or remote PostgreSQL database. The Hub does not provide automatic failover, multiple active Hub instances, read-replica routing or point-in-time recovery in this release. Use the [backup and restore procedures](#8-backup-restore-and-disaster-recovery) for recovery. Do not treat an external database deployment as a high-availability Hub.

---

## Passkeys (WebAuthn)

Spoolwarden Enterprise supports FIDO2/WebAuthn passkeys (`webauthn` provider) for **local** user accounts (non-local directory/SSO accounts are refused).

- **Relying Party & Origins (`webauthn` policy):**
  - `rp_id`: The DNS domain name bound to passkey credentials (never derived from the HTTP `Host` header). Changing `rp_id` while active passkeys exist is protected unless existing passkeys are explicitly retired.
  - `allowed_origins`: Explicit `https://` origin allow-list (IP addresses are refused; untrusted/self-signed certificates trigger warnings because browsers require a trusted HTTPS origin for WebAuthn).
- **Passwordless vs. 2FA:**
  - When `allow_passwordless` is enabled, a discoverable resident passkey with User Verification (`uv`) can satisfy both primary and second-factor assurance (`AAL 2`, `phishing_resistant = true`) in a single challenge-first step (`input_kind = "webauthn"`, `challenge_first = true`).
  - When a passkey is used as a second factor after password sign-in, the presence of any active `webauthn` credential prevents silent downgrade back to password-only.
- **Synced vs. Device-Bound Policy:**
  - `allow_synced` controls whether multi-device/cloud-synced passkeys (`backup_eligible = true`) are accepted; `device_bound_roles` restricts listed roles to hardware/device-bound passkeys (`backup_eligible = false`).
- **Phishing-Resistant Enforcement & Recovery Codes:**
  - `require_phishing_resistant_admins` (and `require_phishing_resistant_users`) require phishing-resistant factors (`webauthn`) for those accounts and reject TOTP-only sign-in.
  - Enrolling the first second factor generates single-use recovery codes (returned once on enrolment confirmation). Signing in with a recovery code under a phishing-resistant policy yields a restricted session (`enrol_phr`) until a phishing-resistant factor is enrolled.
- **CLI Management:**
  - `sudo spoolwarden enterprise passkey list <username> [--json]` — lists active passkeys (`id`, `name`, `rp_id`, `created_at`, `last_used_at`, `backup_eligible`) for a local user.
  - `sudo spoolwarden enterprise passkey remove <username> <credential_id> [--json]` — revokes an active passkey, clears seals/sessions for the user, and records an `auth.factor_revoked` audit event (`actor="cli"`, `reason="cli_remove"`).

---

## Break-glass and database command reference

All commands run on the Hub with `sudo`, except `datastore show`, `enterprise status` and `enterprise devices` without options, which need none. While demo mode is on, the `datastore` commands other than `datastore show` and `datastore check-start`
are refused. `enterprise status`, `enterprise devices` without options and `enterprise db dba-script` only print, and record no audit event.

| Command | What it does |
|---|---|
| `datastore export-legacy DIR [--check]` | Writes a PostgreSQL Hub's data out as local files into DIR, with a signed report; `--check` compares a written folder with its report. See [Exporting a PostgreSQL Hub as local files](#exporting-a-postgresql-hub-as-local-files) |
| `enterprise status` | Shows module status, login policy, user/session counts and database summary |
| `enterprise db status` | Shows local/remote mode, PostgreSQL major, schema version, pool, drill and spool status |
| `enterprise db start` | Starts the local `spoolwarden` PostgreSQL cluster |
| `enterprise db migrate [--to N] [--no-render]` | Runs pending migrations transactionally and renders manifest grants/RLS/views |
| `enterprise db maintain [--drill]` | Runs one maintenance pass (spool drain, partitions, retention, cleanup, bloat/disk check); `--drill` runs the restore drill too |
| `enterprise db restore DUMP\|ZIP [--allow-wider \| --disaster] [--password-file FILE]` or `enterprise db restore --resume [--allow-wider]` or `enterprise db restore --abandon` (`-y` answers the question) | Runs, resumes or abandons a crash-safe database restore on a Hub not on PostgreSQL. `--disaster` is for a user database that is emptied or gone. |
| `enterprise db drill [--dump FILE]` | Runs an end-to-end restore verification drill in a temporary cluster, of the latest backup dump or of FILE |
| `enterprise db upgrade [--drop-old] [--target-major N] [-y]` | Upgrades the local PostgreSQL cluster major version via `pg_upgradecluster` |
| `enterprise db rotate-context-key [-y]` | Rotates the HMAC key in `ctx.key` |
| `enterprise db dba-script` | Prints the role script for the administrator of a remote database; it can be run again after an update |
| `enterprise remove [-y]` | Removes Enterprise from a split Hub whose Enterprise feature is turned off, after a verified encrypted backup with the database; the database is stopped, never deleted. A removal that was stopped is finished or undone at the next start from its journal; a journal deleted by hand, or lost through a restored folder, is not supported |
| `enterprise policy repair [--allow-list CIDRS] [-y]` | Writes a new whole policy when the stored one is damaged or blank (root, on the Hub) |
| `enterprise policy set admins_local_only on\|off [-y]` | Enables or disables local-only administrator enforcement |
| `enterprise audit export [--out FILE] [--format jsonl\|csv\|json] [--since ID] [--until ID] [--kind PREFIX] [--security-only] [--limit N]` | Exports the audit trail and hash-chain columns (works even when Enterprise is off) |
| `enterprise audit verify [--anchors FILE]` | Verifies the whole kept hash chain against the chain heads the SIEM received in FILE (every `siem.anchor` event the SIEM holds, or `head_id`/`head_hash` with the SIEM's time). Prefer `received_at`, the SIEM's own receipt time (when present only it is used), over `at`, the time in the forwarded event; a time later than the verification time plus one day, or earlier than the time of an anchor with a lower id, is not used. Exit 0: verified; exit 1: any mismatch. The SIEM's anchors and their times are the authority: a prune counts only once an anchor covers it, and may have removed an anchored event only if, by the SIEM's time, that anchor was older than the retention period. **Without `--anchors` the command still exits 0 for a consistent chain but warns that the start of the chain is unproven** (the oldest events, or the whole trail, could have been removed with a forged prune). Checking a partial export (`audit export --since`) on its own can report a false failure at an `audit.chain_merge` whose base event lies before the export; this command checks the whole trail and has no such false failure |
| `enterprise create-admin <name> [--display-name NAME]` | Creates a local administrator (password prompted twice) |
| `enterprise reset-password <user>` | Sets a local user's password |
| `enterprise reset-mfa <user>` | Clears a local user's second-factor credentials |
| `enterprise mfa-enrol-code <user>` | Issues a single-use 15-minute enrolment code |
| `enterprise passkey list <user>` | Lists active passkeys for a local user |
| `enterprise passkey remove <user> <id>` | Revokes a local user's passkey, clears seals/sessions, and emits `auth.factor_revoked` |
| `enterprise disable-login [-y]` | Refused. Use `reset-password` or `create-admin` at the root terminal |
| `enterprise emergency-unlock [-y]` | Revokes sessions and seals and clears lockouts without changing sign-in |
| `enterprise break-glass clear [-y]` | Removes the ignored `break-glass.xml` file |
| `enterprise break-glass --network-open` | Refused. Network policy stays in force |
| `enterprise enable-local-accounts [-y]` | Turns local sign-in back on |
| `enterprise setup-code-fallback on\|off [-y]` | `off` disables the legacy fallback file. `on` is refused |
| `enterprise revoke-all-sessions [-y]` | Ends every session and every root seal |
| `enterprise rotate-master-key [-y]` | Generates a new master key and re-encrypts `policy.config_secret` and `ops.acme_account` in one transaction |
| `enterprise key-mode [auto\|credential\|file]` | Shows or changes where the master key is stored |
| `enterprise key-export --out FILE`, `key-import FILE [-y]` | Exports or imports the master key wrapped under a passphrase |
| `enterprise key-start-anew` | Goes on without a lost master key (a new one, or the present one where it opens only part); lists what is lost and asks for a typed word |
| `enterprise clear-allowlist [-y]` | Empties the admin IP allow-list |
| `enterprise devices [--legacy allow\|block] [--role KIND=ROLE]` | Shows or sets paired-device role mappings |
| `enterprise egress [--proxy host:port \| --no-proxy \| --scheduled]` | Rewrites the outbound allow-list or configures the HTTP CONNECT proxy; `--scheduled` is the hourly timer's run |
| `enterprise ldap-sync [--confirm] [--scheduled] [-y]` | Runs one LDAP sync pass; `--confirm` removes the accounts the share guard held back; `--scheduled` is the hourly timer's run |
| `enterprise ldap-claim OLD_HOST [-y]` | After the LDAP server was renamed, moves the accounts of the old host to the directory configured now |
| `datastore show` | Displays the database mode recorded in `/etc/spoolwarden-authority/datastore-mode.xml` |
| `datastore verify` | Checks the record and whether the root rules agree with it (read-only) |
| `datastore check-start` | Boot check: writes a missing record, updates a `HOME` or `LEGACY_SPLIT` record that no longer fits, or ends a dead migration; ends the hold of a missing record written while PostgreSQL could not be asked, once it answers and shows no restore, or at once when the settings say Enterprise is off (the next switch on asks the database); never fails the boot |
| `datastore establish` | Writes the database mode record when it is missing (used by `install.sh` and root entry points) |
| `datastore revalidate` | Re-reads current facts and leaves `RECOVERY_REQUIRED` only when they yield `HOME` or `LEGACY_SPLIT`; also ends the hold of a missing record written while PostgreSQL could not be asked, once it answers and shows no restore, or at once when the settings say Enterprise is off (the next switch on asks the database) (a Hub on PostgreSQL then reads `cutover_row`) |
| `datastore rebind [--database NAME] [--archive FILE [--password-file FILE] [--disaster]] [-y]` | Shows the server, port, database and epoch found, asks, then binds the record to that database again (`ENTERPRISE_PG`). With `--archive`, checks a loaded backup and binds the Hub to it (remote server) |
| `datastore clear [-y]` | Removes an `ENTERPRISE_PG`, `MIGRATING` or `RECOVERY_REQUIRED` record left by an earlier installation, when `database.xml` is absent (never a `sealed_source` record) |
| `datastore discard-rename [-y]` | Discards an unfinished location or printer rename |
| `datastore discard-damaged [-y]` | Removes damaged records that block a conversion, after saving a copy of each file |
| `datastore prepare-backup` | Creates an encrypted backup with the database before a conversion |
| `datastore migrate [--resume \| --abandon \| --resolve REPORT --keep existing\|source [--row N]] [-y] [--trail-word CODE]` | Converts to PostgreSQL, resolves collision report rows, or resumes/abandons an unfinished conversion. `--trail-word` goes on past exactly the breaks in the event history that were listed (see "Breaks in the event history"). Converting stops the Hub until it ends; activation cannot be undone, and `-y` answers the question in advance |
| `datastore migrate-schema --database NAME --archive FILE --out DIR [--to VERSION] [--password-file FILE]` | Brings an empty database to the backup's schema and writes what is loaded into it (remote server) |
| `backup create [--out FOLDER]` | Writes a backup zip; with Enterprise on it holds the database |
| `backup list` | Lists the backups on the Hub |
| `backup keep DAYS` | Keeps the nightly backups for 1 to 365 days |
| `backup password [--show \| --remove] [-y]` | Sets, shows or removes the backup password |
| `restore ZIP` or `restore --uploaded` `[--password-file FILE] [--with-host-files] [--import] [--check] [-y] [--without-sealed-secrets] [--disaster]` | Restores the Hub from a backup zip. `--without-sealed-secrets` and `--disaster` are only for the backup of a Hub on PostgreSQL (see [Restore a Hub on PostgreSQL](#restore-a-hub-on-postgresql)) |
| `restore --drop-kept [-y]` | Removes the database a finished restore kept from before, after showing it and asking |
| `restore --resume` or `restore --abandon` | Ends an unfinished database restore |

**Ending a Print Management drain.** On the Hub, run `sudo spoolwarden print-management end-drain`, or press **End drain** under Production on the Hub page. It is refused while a run, command or material reservation is open, a recovery hold is set, or closing job intake is not confirmed. Job intake stays closed until you run `sudo spoolwarden print-management admission-anchor --open-intake`.

## Uninstall behaviour

- **Default (`uninstall.sh`):** stops and disables `postgresql@<major>-spoolwarden`, keeping the cluster, its data directory and its configuration intact.
- **`--purge`:** PostgreSQL's packages stay while any PostgreSQL cluster that is not Spoolwarden's is on the machine. It runs `pg_dropcluster --stop <major> spoolwarden` only if `.fk-installed` is present, then removes its own `.fk-installed` and `conf.d/50-spoolwarden.conf` and the folders that are then empty (other files stay and are listed), removes only PostgreSQL packages installed by Spoolwarden, removes `/etc/tmpfiles.d/spoolwarden-db.conf`, the `spoolwarden-db` group, all `filament-kit*.service.d` drop-ins and `/etc/credstore.encrypted/spoolwarden-enterprise-master-key`. Before the drop it reads the cluster's data folder from its settings, and after it checks that the data is gone. If it is not, the two files and the PostgreSQL packages stay, the output names the folder, the closing message names the cluster, and the command ends with status 1. Data behind a link (the data folder, a folder above it, `pg_wal` or a tablespace) is not deleted: the cluster stays and the output names the real place. The same holds when the data folder is, contains or lies inside the data folder of another cluster, or when the other clusters cannot be read: nothing is dropped, and the output names both clusters and the folder. The first purge deletes only when the folder is proven to be this cluster's: `PG_VERSION` holds the version of the settings, and `global/pg_control` can be read. It then notes in `.fk-installed` what tells that folder from others (file system, disk, the folder's number and time of birth, the cluster's own identifier). A later purge deletes only in that folder: if another disk, a copy, a restored snapshot or a new folder is in its place, or if the note says too little (file systems without an identifier or a time of birth, such as NFS), it deletes nothing there, keeps the note and says what to check by hand. If `global/pg_control` is gone by then, only PostgreSQL's own files and folders are deleted; anything else stays and is named. Data counts as deleted, and "including all data" is said, only after a purge deleted it itself and noted that. A purge that finds neither settings nor a cluster, such as a second one, does not say it: an earlier purge may have left data that it did not find. A data folder or disk that is not there, or is empty, is "not found": the purge stops with status 1, keeps the note and the settings, and names the folder and the disk it looks for. Nothing is deleted while another disk is mounted inside the data folder, or when `.fk-installed` is empty, is a link or is reached through one. If such a record cannot be put right, check the data by hand and drop the settings with the command that the output names: the next purge then finishes, and the PostgreSQL packages stay, unless another cluster's record names them: an empty record names none, and what is behind a link is not trusted. If a disk is mounted at the data folder itself, the empty mount stays after the drop, and the output says so. An empty mount where no data was seen must be unmounted before the purge is run again: what lies under it is then checked like any data folder. Two things cannot be noticed: a block copy on a disk that reports no number of its own, and a disk that is mounted over the folder while the purge runs. If the packages could not be removed, they are named, with status 1. `.fk-installed` goes last, so after a failure or an interruption run `sudo ./uninstall.sh --purge` from the unpacked release file again when the cause is gone.
- **Which script purges:** `install.sh` (so also the updater) keeps the release's own `uninstall.sh` beside the program. `sudo spoolwarden uninstall --purge` runs only that one, and only unchanged; if it is missing or damaged, nothing is removed and the message names the release file to download. A script of an older release asks for no proof: never purge with `uninstall.sh` from the folder or archive of an older version. A Hub rolled back to 0.8.2 has 0.8.2's own program and script again, which purge without this check.
- **Remote database:** never modified by uninstall; `uninstall.sh` prints the DBA drop script instead.

### Proof before a purge

On a Hub whose database mode is not `HOME` or `LEGACY_SPLIT` (`MIGRATING` and `RECOVERY_REQUIRED` included), or whose mode record cannot be read, `--purge` removes nothing until it is shown a way back. The same holds with a `HOME` or `LEGACY_SPLIT` record beside a `spoolwarden` cluster in which a database holds an activated conversion, or whose database cannot be asked:

```bash
sudo ./uninstall.sh --purge --backup FILE [--backup-password-file FILE] [--accept-older TIME] [--discard-database CLUSTER]
```

Run it from the unpacked release file of the installed version, or give the same options to `sudo spoolwarden uninstall --purge`, which passes them on. That command cannot ask for a password: with an encrypted backup name `--backup-password-file`. A cluster that does not answer is started so that the proof can be checked against it. The script reads the mode from the kept record itself, and the check goes by the same reading; a record that is a link, is not root's, can be written by others or is not exactly as the Hub writes it counts as unreadable. `FILE` is one of:

- an encrypted backup made by this Hub after the move, which holds the database. It is decrypted and verified whole. The password is asked for, or read from the file named by `--backup-password-file`;
- the `export-report.json` of `datastore export-legacy`. The signature is checked with the key in `/etc/spoolwarden-export-trust`, and every listed file with its hash.

The file, every file of an export and the password file must lie outside every folder the purge removes, also when reached through a link or a bind mount. A hard link is mentioned and accepted. In a chroot whose `/` is no mount point the check refuses, because it cannot tell which file system a file is on. A file on an overlay file system is refused too: it cannot be shown to be outside.

The order is: the script shows what it can tell without deciding (the file is there and outside the purge, which other clusters are given up), and says that this is information; it asks you to type `purge`; after that word it stops the Hub's services and compares the proof with the database, once; then the database is removed next, before anything else of the Hub. If the check says no, nothing is removed and every service that ran is started again.

The check prints the proof's age. It refuses when the database holds events newer than the snapshot, when its events up to the snapshot's last one are not the ones the snapshot has (by the chain hash, and by the time the last event of any kind was stored), or when it does not answer and so cannot show either. A database in the cluster that takes no connections counts as one that cannot be asked. A backup made by an earlier release does not say when its last event was stored: make a new one. For an export it also refuses when vendors, filaments, spools, settings or fields were changed since (the fields the Hub adds itself when its inventory service starts do not count). The Hub's own notes about itself (start, checks, cleared conditions, storage, devices not seen or seen again, certificate expiry) do not count; everything a person or a printer caused does. It then says:

> Proven: FILE is this installation's and holds everything recorded up to event N of TIME; changes that make no event are not seen.

That is the limit: with a backup, a change that writes no audit event is not noticed, and with an export only the five tables named above are compared besides. Such a change made after the snapshot is lost with the purge. `--accept-older TIME`, with the snapshot time exactly as printed, goes on anyway. A copy of the audit records (the audit spools and the audit events of the database) is written to a new `spoolwarden-audit-copy-<time>` folder beside the backup, or beside the export folder.

The script asks each cluster by its socket folder and checks that the server that answers names that cluster's data folder, and on a converted Hub that the database is this installation's. Every `spoolwarden` cluster on the machine is named: a proof covers the one its database runs in, and each other one has to be given up by name, with `--discard-database MAJOR/spoolwarden`. With a remote database no local cluster is covered.

Where no new backup or export can be made any more (the record says `RECOVERY_REQUIRED` or `MIGRATING`, or cannot be read, or the database does not answer, or a `HOME` or `LEGACY_SPLIT` record stands beside an activated conversion), an earlier one of this installation still counts. Without one, the refusal names the option that gives the database up, and only then is it taken:

```
sudo ./uninstall.sh --purge --discard-database MAJOR/spoolwarden
```

A Hub whose record says `HOME` or `LEGACY_SPLIT` and has no activated conversion in a cluster, and an installation with no mode record and without Enterprise, purge as before, with or without the program. If another record or a Spoolwarden cluster is left and the program is gone, the purge refuses and says how to go on: install again (it binds to the kept record), or remove the named paths by hand.

**What happens after the word.** Every unit of the Hub, running instances included, is stopped, held down with a runtime mask in `/run/systemd/system.control` and checked to be down; if one is not, nothing is removed and everything is started again. The local cluster is stopped and started for the purge alone: no network address, a socket in `/run/spoolwarden-purge` that only root can reach, no file of the cluster changed. The proof is compared with that database once, and the database is removed without opening it again. A cluster that cannot be started that way refuses the purge. The masks are removed after a refusal, when the purge ends or is interrupted, by the next purge and by `install.sh`; a restart of the machine removes them too.

**A purge that was cut off.** Before a database is removed, the purge writes `/etc/spoolwarden-export-trust/database-removed` (which cluster, or that a remote database is left alone, and the command that finishes) and keeps a copy of its script beside it. While that mark is there, `install.sh` and the updater change nothing and name the command, for example `sudo bash /etc/spoolwarden-export-trust/finish-purge.sh --purge --backup FILE`. While a Spoolwarden database is still there, it is checked again, with a proof. Once it is gone, the rest is removed without a proof and without the Hub's program. The program, the settings and the record are removed only after every database: if a cluster cannot be removed, the purge stops there and says so; if nothing at all was removed, it takes the mark away again. Only a finished purge removes the mark. `/etc/spoolwarden-export-trust` stays after a purge when it holds the export's key.

## Data handling

Personal data stored in PostgreSQL:

- **Users (`identity.app_user`):** username, display name, e-mail, role, source, external issuer/subject (for federated accounts), status, timestamps. Disabled federated accounts remain until deleted.
- **Credentials (`identity.credential*`):** PHC scrypt password hashes and history, encrypted TOTP seeds, WebAuthn public keys/handles (`identity.credential_webauthn`), salted recovery-code hashes, single-use enrolment-code hashes.
- **Service accounts (`identity.service_account*`):** name, role, owner, SHA-256 token hash, expiry, CIDR allow-list, monthly usage logs.
- **Ephemeral sign-in state (`auth.*`, `federation.*`):** active sessions (user, role, client IP, user agent, assurance metadata), pending sign-ins, PKCE codes, SAML/OIDC flow records, 30-day known-network markers (IPv4 `/24` or IPv6 `/64`), and hashed lockout counters.
- **Audit trail (`audit.event`, `audit.condition`):** acting and target user names, client addresses, typed event values and failed-login typed usernames (subject and actor fields truncated at 1,000 characters).

Deleting a user cascades to their credentials, enrolment codes, sessions and seals. **Audit events retain the username**
until their monthly partition is dropped by retention (`audit_keep_days`, minimum 365 days under Enterprise). Backups
retain snapshots for `backup.keep_days` (default 14). Outbound data is sent only to configured SIEM, LDAP, SAML/OIDC and
ACME endpoints.

## Known limits

- A compromised Hub service that captures a user's password and factor code live during sign-in can relay them to the root helper (TLS terminates in the Hub service).
- A compromised Hub service can keep an already-sealed browser session's idle timer alive until its absolute expiry by making root requests with its live token.
- The audit hash chain is unkeyed: tamper evidence holds only against `siem.anchor` heads already stored by the SIEM, and there is no tamper evidence while forwarding is off or for unanchored tail events after the latest anchor.
- LDAP sign-in has no second factor at the Hub.
- The outbound egress drop-in goes stale when an endpoint's IP address changes until `sudo spoolwarden enterprise egress` is run; with an egress proxy, validating resolved IPs against private ranges is the proxy's responsibility.
- Android and desktop sync rely on PKCE plus the "Allow this sign-in?" consent page; another Android app registering `spoolwarden://` could receive the authorization code if a user confirms an uninitiated prompt.
- Distributed password-guessing across many distinct client networks is slowed per network with a bounded account-wide slowdown; during an active attack, sign-ins from a brand-new unknown network may be refused while known networks continue working.
- With a remote PostgreSQL server, the root helper is permitted outbound TCP to the single pinned database address, and the database host's administrators become a trust anchor.
- After a disaster restore onto a different host, TOTP accounts must re-enrol until `root-mfa key-export` is available.
- Database administration is intentionally absent from the phone web app and Android app; break-glass and upgrades remain root-only on the Hub.
