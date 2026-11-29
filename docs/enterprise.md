# Enterprise: security model, hardening and data handling

This page is for the person who runs the Hub. It says what the Enterprise Feature does, what it trusts, how to switch
it on in a safe order, and what it keeps. Commands start with `sudo spoolwarden enterprise` and run on the Hub itself.

## What it adds

The Enterprise Feature adds multi-user sign-in, roles, sign-in by LDAP, SAML or OIDC, user provisioning by SCIM,
a second factor for local accounts, a tamper-evident audit trail with SIEM forwarding, certificate management
(ACME, and an optional client-certificate requirement on the Hub port) and a firewall for the Hub's outbound traffic.

Turn it on with `sudo spoolwarden features on enterprise`. With the Feature off, sign-in, permissions and the paired
devices behave as they did before it was installed. The settings below do nothing until it is on. The Feature is
still in testing and has not been released.

## Trust model

Two things are the root boundary:

- The root command line (`sudo spoolwarden ...`). Whoever has root on the Hub can change anything.
- The root setup helper. The Hub page asks it to make the changes that need root. It checks who is asking before it
  acts.

The Hub service runs as the unprivileged account `filament-kit`. It cannot write `/etc/filament-kit`, so it cannot
change the Enterprise policy, the roles, the local user list or the stored secrets. It can write the state folder
`/var/lib/filament-kit`, which holds the sessions, the second-factor state, the lockout counters and the users that
came from LDAP, SAML, OIDC or SCIM. It can also read the master key (below).

What this means in practice:

- A flaw in the Hub service does not let an attacker change the policy, the roles or the local accounts. It does
  expose some things: the service can read every local password hash (the user file is readable by its group) and the
  master key. It can also write the file of SSO users, so a compromised service can create an SSO administrator. After
  that, only the setup code stands between it and the root operations of the Hub page.
- A root operation started from the Hub page needs a session that the root helper itself sealed when a local account
  signed in with its password (or the setup code as a confirmation, see "Setup code"). A session record written into
  the state folder carries no seal and gets no root access for the root operations. (The one exception is changing an
  account's own second factor, which any valid session may do for its own account.) The root helper keeps each seal's idle and absolute
  expiry in its own records, renews the idle timer only when the seal is used for a root operation, and drops the seal
  when the Hub removes the session for any reason. A console that stays open longer than the idle time without a root
  operation signs in again for the next one. The helper writes its security events (such as use of the setup code) to
  the system journal as well as handing them to the Hub, whatever the log level.
- Changing a password, disabling or deleting an account, resetting its second factor, signing out, or revoking all
  sessions ends the root access of that account's sessions.
- Root commands refuse to act through a symbolic link or a hard link in the Enterprise folders, or on a file owned by
  another user. The error names the path.

### The master key

Stored secrets (the LDAP bind password, the OIDC client secret, the SCIM and webhook secrets, the ACME account key and
the second-factor seeds) are encrypted with one key in `/etc/filament-kit/enterprise/master.key`. The file is owned by
root, group `filament-kit`, mode 0640. The Hub service must read the key to use the secrets, so it is readable by the
service account. Anyone who gets code execution as `filament-kit` can read the key and decrypt the secrets.

The code also accepts the key from the environment variable `SPOOLWARDEN_SECRETS_KEY` or from a systemd credential
named `enterprise_master_key`. Spoolwarden does not ship a unit that supplies either. **Known limit:** the root helper and the command line also write
secrets. If a process that writes a secret finds neither the variable nor the credential, it creates a new `master.key`
on disk, and secrets saved that way cannot be read by a service that uses a different key. So the credential must be
given to every unit that writes secrets: `filament-kit.service`, `filament-kit-setup@.service` and
`filament-kit-setup-job@.service`, and the command line must have the variable set too. If you cannot do all of that,
do not use the credential. While either is in use, `sudo spoolwarden enterprise rotate-master-key` refuses to run.

**Keep a copy of the key off the Hub** (on a different machine or in a password manager). If the key is lost, every
second-factor seed and every LDAP, OIDC, SCIM and webhook secret, and the ACME account key, cannot be read any more:
for each local account run `sudo spoolwarden enterprise reset-mfa <user>`, then the user enrols again, and the secrets must be entered again. A rotation also makes the secrets in every older
plain backup unreadable, so take a new backup after rotating.

## Hardening checklist

- Turn on multi-user login, and require MFA for administrators (`mfa_require_admins`). MFA is off by default and is not
  required for administrators.
- Keep Spoolman on `127.0.0.1` if nothing else needs it, and set an admin allow-list. Set trusted proxies only if a reverse proxy really is in front of the Hub: a proxy listed but not there makes anyone who can reach it able to choose the client address.
- Prefer SAML or OIDC with MFA at the identity provider over LDAP.
- Leave `verify_tls` on for LDAP. Use `ldaps://` or StartTLS: plain `ldap://` (loopback excepted) and AES-CBC encrypted
  SAML assertions are always refused and cannot be switched on. Leave `allow_private_ip` (OIDC, ACME, webhook) off unless
  the endpoint really is on your network.
- Set a backup password only if you also keep it safe: with a password, the backups contain the master key.
- Keep the master key's copy off the Hub, and keep the SIEM's anchors (see Audit).
- After `disable-login` or `emergency-unlock` the page is protected by the setup code alone. Turn multi-user login on
  again as soon as you can.

## Switching it on, in order

1. Turn the Feature on and apply it.
2. Create an administrator: `sudo spoolwarden enterprise create-admin <name>`. Multi-user login cannot be switched on
   while there is no active administrator, and it cannot be switched on with every sign-in method off.
3. Switch on multi-user login. Set up roles at the same time (the Roles section of the Enterprise page; the built-in
   roles are a start). Sign in as the administrator before you do anything else.
4. Add the other sign-in methods and users: more local accounts, then LDAP, SAML, OIDC or SCIM, each tested with an
   account that is not the only administrator.

The Hub refuses to switch multi-user login on with no active administrator or with every sign-in method off. It also
refuses a policy under which no active administrator can sign in, counting the setup code as a sign-in only while the
fallback is actually in effect (it is off once an administrator exists, see "Setup code"), and it refuses a change on the
Hub that would take away the last administrator who can sign in. It refuses to map
directory or SSO groups to an administrator-class role: an administrator is made on the Hub, never by a directory or an
IdP. 

**Client certificates (mTLS) are not a sign-in.** Switching them on makes the Hub's whole HTTPS port require a client
certificate signed by your CA (`mtls_ca.pem`, which must be installed first). No certificate is mapped to a user. Every
client of that port then needs a certificate: browsers, phones, PC sync and Home Assistant. Loopback health checks use
`mtls_client.pem` when it exists. Whether the web unit keeps working is not verified. Try it with a spare client first, and
keep the root command line at hand to switch it off.

### Devices paired before multi-user login

With multi-user login on, a phone or PC paired before it is blocked by default. To let them in, switch on "Allow legacy
device tokens" (Sessions & Password Policy), or run `sudo spoolwarden enterprise devices --legacy allow`. They then get
the role `device`. Change it with `--role legacy=<role>`. `sudo spoolwarden enterprise devices` shows the current
settings. There is no migration: a policy file that already holds this setting keeps it.

While multi-user login or roles are on, every paired device is checked against a role. The defaults give each kind
only what its own job calls:

| Device | Role | Meant for |
|---|---|---|
| Phone app, PC sync (legacy) | `device` | what the Android app and PC sync call; no administration |
| Web unit | `device-web` | the web app's pages, the Claude connector's tools, preset writes |
| Kit's phone web app | `device-intake` | the web unit's calls plus voice and alert settings |
| Weigh Station | `device-station` | the station calls only |
| Command line pairing | `device-cli` | printer map, report and slots, spools, history |
| Home Assistant | `device-ha` | the pairing's own reads and controls |

Set them with `sudo spoolwarden enterprise devices --role KIND=ROLE` (kinds: `legacy`, `web`, `intake`, `station`,
`cli`, `ha`). These built-in device roles are not shown for users and a custom role file cannot replace them.
Approving the Claude connector needs an enterprise administrator login while multi-user login is on.

## Signing in

**Local accounts.** Passwords are at least 12 characters by default, checked against a list of common passwords, and
the last 5 are remembered. User names may be up to 64 characters. Browser sessions end after 8 hours idle or 24 hours.
Phone, PC and other client sessions last up to 30 days without use and 90 days in all. A user may hold 10 sessions. Client tokens from SSO and LDAP sign-ins can be given a shorter life
(`sso_client_sliding_s` and `sso_client_abs_s`; by default they equal the client lifetimes above).

**Second factor for local accounts.** The setting "MFA" applies to local accounts only. A user enrols an
authenticator app (TOTP) and gets recovery codes. The first enrolment needs a code from an administrator. The code works
once and for 15 minutes. Issue it:

- on the Hub setup page: Enterprise, Users, the user's "MFA Enrollment Code" button;
- or at the Hub: `sudo spoolwarden enterprise mfa-enrol-code <user>`.

If MFA is required for administrators and no administrator is enrolled yet, nobody can reach the Hub page to issue a
code, so use the command line. `sudo spoolwarden enterprise reset-mfa <user>` clears an enrolment.
A wrong authenticator, recovery or enrolment code counts toward the lockout. A correct password alone does not reset
the counter. A damaged second-factor state file makes every local password sign-in refuse (event `auth.login_failed`
with reason `mfa_state_unreadable`). Restore the file from a backup, or remove it as root. A missing file reads as empty, and every
account that is marked as enrolled is then refused ("the state of an enrolled account is missing"), administrators too.
Run `sudo spoolwarden enterprise reset-mfa <user>` for each of them, then have them enrol again with a new code. An
older state file refuses every account that enrolled after that backup in the same way.

**Users who sign in by SAML, OIDC or SCIM** have the second factor of their identity provider. The local MFA does not
apply to them and is not offered to them. An SSO sign-in never lands on a local account, whatever the name or e-mail.

**LDAP has no second factor at all.** The directory password is the only thing checked. Prefer SAML or OIDC with MFA at
the identity provider where you can.

**Lockout.** After 5 wrong passwords within 10 minutes an ordinary account is locked until the window passes
(`lock_max` and `lock_window_s` in the policy). Administrators are not locked out. After `lock_max` failures each
try waits 2 seconds, doubling up to 300 seconds, counted per account and per client network (an IPv4 /24 or IPv6 /64).
Every sign-in goes through one gate per account, in lanes. Networks with a successful sign-in for that account in the last 30 days
come first, then networks inside the admin allow-list or `web.lan`, then every other network. All unknown networks share
one queue per account with room for 3 waiting tries; one more gets the wrong-password answer at once. Known networks are
never refused because of another network's queue. During an attack on an account, a user (an administrator or not) on a
brand-new network can therefore be refused while the unknown-network queue is full: sign in from a known network, or use the root command line. The account's total
failures slow a try by at most 3 seconds. A sign-in from an address outside the admin allow-list
gets the same "Invalid username or password" answer as a wrong password. There is also a limit on tries per client
address (20 in 5 minutes by default).

**Sign-in for PC sync and the Android app.** A client that signs in through a browser (SAML, OIDC or the password page)
shows a page "Allow this sign-in?" that names the program and its local port, or the phone app. Allow it only when you
started the sign-in yourself a moment ago. The page is valid for 5 minutes and works once. Pending SSO sign-ins are limited: a
client address (an IPv6 /64 counts as one) that holds 20 loses its oldest one when it starts another. When the store of
1000 is full, the oldest pending sign-in of the biggest holder is dropped. That holder can be someone else, so many
addresses used together can push out other people's pending sign-ins; the person then starts again.

## Setup code

Once an administrator exists, the setup code is no longer an administrator credential under multi-user login. It
stays a confirmation for the changes that need it. These always ask for it, even for an administrator session: removing
the backup password, opening a backup, and the backup and restore jobs. SSO and LDAP administrators also confirm root
operations with it. Computers "trusted" by the setup page do not stand in for a sign-in under multi-user login.

To let the code stand in for a login again, run `sudo spoolwarden enterprise setup-code-fallback on` on the Hub (and
`off` to end it). The policy setting can only turn the fallback off. The switch file is writable by root only. Every
use of the setup code under multi-user login is recorded as a bad event and raises the Hub alert "Setup code used in
place of a sign-in", which is on by default. While there is no administrator at all, the code still works as before.

With an admin allow-list set, every change and every code-protected read from a computer that is not signed in must
come from an address on the list.

## Single sign-on

**SAML.** The IdP entity ID is required: the Hub refuses to switch SAML on without it, and every assertion's issuer
must match it. A response must carry exactly one assertion (plain or encrypted); anything else is refused. The assertion or the response must be
signed. A signed response that carries an unsigned assertion is accepted, so the IdP must sign what it sends. Accounts are identified by the issuer and the name ID together. If you switch to another IdP (another
entity ID), the same people become new accounts and need their roles again. The old accounts stay as they are and can be
disabled. SAML needs the signing libraries from "Enterprise packages".

**OIDC.** Set the issuer URL, client ID, redirect URI and the client secret. The Hub reads the provider's discovery
document when you apply, and signs in with PKCE. A discovery that fails is a warning in the apply output. Accounts are identified by issuer and subject. Endpoints at private addresses are
refused unless `allow_private_ip` is set.

**LDAP.** Use an `ldaps://` URL with the server's DNS name, or `ldap://` with StartTLS. An `ldaps://` URL with an IP
address fails the hostname check, so use the name. Certificates are verified by default. Referrals are never followed.
New directory users get the default role (`viewer`) unless a group rule says otherwise. When LDAP is on, the Hub checks
every directory user once an hour (the interval is fixed; `sync_interval_s` only switches the sync on, when above 0, or
off): a user removed from the directory or disabled
there is disabled here, and their sessions end. While the directory cannot be reached, nobody is disabled. Sign-in and sync never remove an administrator role that was given
on the Hub. To change it, change it on the Hub.

**SCIM.** The endpoint is `/scim/v2/` with a bearer token you create on the Hub. Users can be created, read, changed
and deleted. The only list filters are `userName eq "x"` and `externalId eq "x"`. Groups are listed read-only. SCIM
cannot re-enable an account disabled on the Hub. Deprovisioning always wins: deactivating or deleting a user, or
removing them from LDAP, is never refused, even when it removes the last administrator who could sign in. In that case
the Hub records the bad event `enterprise.admin_login_lost` and raises the Hub alert "No administrator can sign in any
more" (on by default). The way back is `sudo spoolwarden enterprise
enable-local-accounts` and a local administrator. Service accounts stop when the user who created them is disabled or
deleted.

## Network

**Trusted proxies and client addresses.** Put the addresses of your reverse proxies in the policy's trusted proxies.
Only a connection from one of them has its `X-Forwarded-For` read. Every `X-Forwarded-For` line counts, and the
rightmost address that is not a trusted proxy is the client. A trusted proxy that sends no `X-Forwarded-For` gives no
client address, and the Hub treats it as not on the home network. The home-network checks, the lockout counters, the
rate limits and the admin allow-list all use that address.

**Admin allow-list.** When set, administrators can use their role only from the listed addresses, and so can anyone who
is not signed in but brings the setup code. Do not list `127.0.0.1`: the web unit sends the browser's own address when it
forwards a request. Clear the list with `sudo spoolwarden enterprise clear-allowlist`.

**Spoolman on port 7912.** Spoolman listens on every address by default, and this is unchanged, because printers and
other machines reach it there. It has no sign-in. With Enterprise on, every status view shows "needs a look" with the
text "Spoolman answers on port 7912 from other machines, with no sign-in, while Enterprise is on." To close it, set
`"spoolman": {"host": "127.0.0.1"}` in `/etc/filament-kit/config.json`, then run `sudo spoolwarden features apply`.
Only `0.0.0.0` and `127.0.0.1` are accepted. Printers and other machines then cannot reach Spoolman directly, so check
what uses it first. The warning follows the unit that was applied: it clears only after the apply.

**Outbound firewall.** The Hub service may open connections only to the private address ranges and a short list of
fixed addresses. With Enterprise on, an added drop-in
(`/etc/systemd/system/filament-kit.service.d/20-enterprise-egress.conf`) allows the resolved addresses of your LDAP
server, OIDC provider (its endpoints), ACME directory, syslog host and webhook host, for the features that are switched
on. It never allows "any". A name that does not resolve gets nothing and a warning. The file is rewritten by
`features apply`, and when you save the policy from the page. **DNS changes are not noticed.** After an endpoint's
address changes, run `sudo spoolwarden enterprise egress`; it rewrites the file and restarts the Hub service only if it
changed.

To send OIDC, ACME and SIEM traffic through an HTTP CONNECT proxy: `sudo spoolwarden enterprise egress --proxy
host:port` (`--no-proxy` to stop). Then the drop-in allows only the proxy's address (plus the LDAP server's, since LDAP
cannot use the proxy). The Hub then needs no outside DNS: the proxy resolves the names, so the proxy's own rules decide
which hosts it reaches. The Hub still refuses literal private, loopback and link-local addresses itself.

**Enterprise packages.** `features apply` installs LDAP, SAML and the other libraries from a pinned list with checked
hashes. Only the hash list ships with the release; the packages are downloaded. A hash mismatch or no network gives a warning and nothing unpinned is installed. The
pinned `cryptography` replaces a different installed version.

## Audit

Security events are always recorded, whatever "User activity audit" says: sign-ins, failed sign-ins, users, roles,
policy, sessions, SSO, certificates, and the audit trail itself. The switch only governs the other event kinds.

**SIEM forwarding** reads the Hub's event store, so an outage or restart delays events and does not lose them. Delivery
is at least once: an event can arrive twice. A failed delivery is retried with a growing pause. Events the store deleted
before they were sent, or a backlog over 10,000 events, are reported to the SIEM as a `siem.gap` event. After 5 failed
attempts in a row the Checks row for SIEM forwarding needs a look. Syslog over TLS is the default and uses octet
counting. Plain syslog is allowed and warned about. A webhook on a private address is refused unless `allow_private_ip`
is set. A syslog collector may be on a private address; loopback and link-local syslog addresses are always refused. Switching forwarding off,
moving the target, changing the webhook secret or CA bundle, switching the Feature off and a restore that stops
forwarding are each announced to the SIEM that was set before the change.

**The hash chain.** Each security event stores a hash of itself and the one before it. The export carries the columns
`prev_hash`, `entry_hash` and `payload`, so an auditor can recompute the chain. Every hour, when the chain has moved,
the Hub sends a `siem.anchor` event with the head of the chain to the SIEM.

What this proves: an export that does not match the anchors the SIEM holds was edited, truncated or had events
deleted. What it does not prove: the hash is not keyed. Someone who can rewrite the whole store and who also controls
the SIEM, or who edits it before the first anchor is sent, can build a consistent chain. Tamper evidence therefore
relies on the anchors held by the SIEM. Keep them there.

**Retention.** The Hub deletes whole month files, and only after the month has ended more than `events.keep_days` ago
(default 400, from 30 to 3650), so an event can stay up to about 31 days longer. The
Enterprise setting "Audit retention" (days) can shorten it. `0` is the default and means follow `events.keep_days`;
turning the Feature on never shortens the history. When set, the shorter of the two applies, with a floor of 30 days.

## Backups

- Without a backup password, a backup (a page backup, a download, or the nightly) does not contain `master.key`. It does
  contain the encrypted secrets and the user list with the password hashes. Without the key, the secrets cannot be read.
- With a backup password set, the backups are encrypted (`.zip.enc`, and the nightly `.tar.gz.enc`) and contain
  `master.key` together with everything else.
  The backup password is then the only barrier: whoever has the file and its password can decrypt every IdP, LDAP, SCIM
  and second-factor secret on any machine. Choose a long password and keep it away from the backup.
- `backup_password` itself is never in a backup, and neither are the root helper's session seals.
- A restore of a backup without a key keeps this Hub's own master key. That only helps while it is the key that encrypted
  the backup. After a rotation, or on a rebuilt or new Hub, the secrets and second-factor seeds in a plain backup cannot be
  read, and every enrolled local account fails its second factor until you reset it. A backup that holds a key brings its
  own.
- Backups are kept for `backup.keep_days` (default 14). They hold the users, password hashes and events as they were.
- A restore ends every enterprise session and every root seal and every pending sign-in or second-factor step. Everyone signs in again.
- Page backups skip a file or folder that is a symbolic link or a hard link in the backed-up folders, and log "skipped",
  and leave out paths longer than 1024 characters. A restore skips them the same way, with a warning. The nightly backup
  stores a link as a link; it leaves hard-linked files out only where the kernel setting `fs.protected_hardlinks` is off.

## Break-glass commands

All run on the Hub with `sudo`, including `status` and the plain `devices` list, because they read the policy in
`/etc/filament-kit`. Every command that changes something
records an event.

| Command | What it does |
|---|---|
| `enterprise status` | Shows whether the Feature is on, the login policy, user and session counts |
| `enterprise create-admin <name>` | Creates an administrator (password typed twice) |
| `enterprise reset-password <user>` | Sets a local user's password |
| `enterprise reset-mfa <user>` | Clears a local user's second-factor enrolment |
| `enterprise mfa-enrol-code <user>` | Issues the single-use enrolment code (15 minutes) |
| `enterprise disable-login` | Turns multi-user login off |
| `enterprise emergency-unlock` | Turns multi-user login off, revokes all sessions, clears lockouts |
| `enterprise enable-local-accounts` | Turns local sign-in back on |
| `enterprise setup-code-fallback on\|off` | Lets the setup code stand in for a login again, or stops it |
| `enterprise revoke-all-sessions` | Ends every session and every root seal |
| `enterprise rotate-master-key` | Makes a new master key and re-encrypts every secret |
| `enterprise clear-allowlist` | Empties the admin allow-list |
| `enterprise devices [--legacy allow\|block] [--role KIND=ROLE]` | Shows or sets how paired devices sign in |
| `enterprise egress [--proxy host:port \| --no-proxy]` | Rewrites the outbound allow-list, sets or clears the egress proxy |

## Data handling

What the Feature stores about people:

- Local users (`/etc/filament-kit/enterprise/users.xml`): user name, display name, e-mail, role, password hash, status.
- Users from LDAP, SAML, OIDC or SCIM (state folder): the same fields and the external id. Disabled ones are kept until
  you delete them. The list of renamed external ids is kept too (`federated_ids.xml`).
- Service accounts: name, role and the account that created them.
- Pending SSO sign-ins (state folder): the client address and the sign-in's state, until they finish or expire.
- Known-network markers: which networks (an IPv4 /24 or IPv6 /64) signed in successfully for an account in the last 30 days.
- Second-factor state (state folder): the encrypted authenticator seed, recovery-code hashes, and the single-use
  enrolment codes as hashes.
- Active sessions: user, role, client address and browser user agent, until the session ends or expires.
- The event store: user names and client addresses. A failed sign-in records the name that was typed.
- Lockout counters hold hashed keys of names and networks.

Retention: events follow "Retention" above. Backups keep a copy of all of it for `backup.keep_days`. Sessions go when they end or expire. The Feature sends data only to what you
configure: the SIEM, the LDAP server, the identity provider and the ACME directory.

Deleting a user removes the user record and the second-factor entry and enrolment code. **Events keep the user name** until
the month file is pruned. There is no per-user data export yet.

## Known limits

- A compromised Hub service that captures an administrator's password while they sign in can get a sealed session
  without the second factor and then run the root helper's administrator operations, because it can read the master key
  and decrypt the authenticator seeds itself while the key is readable by the service account.
- A compromised Hub service can keep a seal's idle timer alive, by making root operations as that session, until the
  seal's absolute end.
- The hash chain is unkeyed (see Audit).
- LDAP sign-in has no second factor at the Hub.
- A process that writes a secret creates a new on-disk `master.key` when it finds no key and the service uses only the
  credential (see "The master key").
- The egress drop-in goes stale when an endpoint's address changes, until `enterprise egress` is run.
- With an egress proxy, the check that a resolved name is not private is the proxy's job.
- The Android app and PC sync receive the sign-in through a custom-scheme redirect (`spoolwarden://`) or a loopback
  port. The Hub relies on PKCE and on the "Allow this sign-in?" page. Another app on the phone that registers the same
  scheme can receive the code if you allow the sign-in.
- Many networks together can try more passwords against an administrator than one network can. Each network is
  delayed on its own, and the account-wide slow-down is small.
- During an attack on an administrator, a brand-new network can be refused (see Lockout).
- The marker that says an account is enrolled protects against loss or damage of the second-factor state. It does not
  protect against a process that can write that state.
- A Hub with many nested folders or the open-file limit reached makes a backup skip the folders it could not enter, and logs
  where it stopped.
