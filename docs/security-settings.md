# Security settings

Configure Hub security under **Settings > Security**. Android also provides device-specific security controls. The interface explains the effect of disabling each configurable safeguard. Mandatory safeguards are listed under **Always on**.

For the Hub page itself (its address, the setup code and trusted computers) see
[The Hub page](user-guide.md#the-hub-page-v040).

## On the Hub page

**Settings**, **Security** comes right after **Network and addresses**. Saving a change asks for the setup code like
the other settings, unless the computer is trusted. The security fields that used to be under **Network and addresses**
and the **Web passphrase** group are now here; an old link to the Web passphrase opens **Security**.

### Changes on the Hub page

- **Trusted computers.** The same switch as on **Devices**. On, a browser where the setup code worked once can be
  trusted and then needs no code for 90 days after its last use. Off forgets every trusted computer, and every change
  needs the setup code. **See trusted computers** opens the list on **Devices**.
- **A new setup code.** Made at a Terminal on the Hub with `sudo spoolwarden setup-code --new`. Trusted computers stay
  trusted; add `--revoke-trusted` to forget them as well.

### Who can reach the Hub

- **Local network ranges.** The Hub page and the web app answer only these addresses. A change that would shut out the
  computer you are using is refused, and the list cannot be empty or allow everyone.
- **Names for this page.** Other names under which the Hub page may be opened. The Hub's own names and addresses always
  work.
- **API clients** (set under **Settings**, **Inventory**, not on this page). Port 7912 is the Klipper and Spoolman-compatible API port.
  It has no sign-in, so it answers only the Klipper printers you registered and the tools you list here, by address or private network inside your home network, each with a name. These tools send no
  credentials, so this address list is the access control. A tool's role is **Read only** (it reads the inventory and
  changes nothing) or **Read and write**. A new tool always starts as **Read only**; **Change role** (or
  `sudo spoolwarden inventory api-clients role ADDRESS read-write`) is a separate step. **Add**, **Remove** and
  **Change role** ask for the setup code; the apps show the names and roles only. What the tools may do:
  [the compatible inventory API](compatible-inventory-api.md).
- **Allow spool edits from printer web pages.** Printer edits through the compatible inventory API: a registered Klipper
  printer's web page may change a spool. On (the default), printers can read the inventory, report usage and edit a spool. Off,
  printers read and report usage but cannot edit a spool. Set it in the Hub console under **Settings**, **Inventory**,
  **Klipper compatibility** (`#inventory/klipper`), or with `sudo spoolwarden config set inventory_printer_edits off` (or `on`).

### Paired devices

- **See paired devices** opens the list on **Devices**, where you forget a phone, PC or Weigh Station so that its key
  stops working.

### Web app and remote access

Shown when **Web access** or **Remote access** is on in **Features**.

- **Allow printer changes from the public address.** Shown only when **Web access** itself is on. Off (the default):
  the web app at the public address shows printers but cannot add, change or forget them. At home it always can.
- **Web passphrase.** Approves Claude's connector on the web access sign-in page. The row says whether a passphrase is
  set. To set or replace it, type it in **New passphrase** and again in **New passphrase again** (at least 12
  characters), then **Save** the group. Left empty, the passphrase stays as it is. The row shows only while **Web
  access** or **Remote access** is on, so set the passphrase after you turn one of them on.

### Backups and updates

- **Backups.** Says whether backups are encrypted, with a link to **Backups and restore**, where you set the backup
  password. Without a password, backups are plain files that hold the setup code, the trusted computers and the Hub's
  certificate key, so keep them somewhere only you can open.
- **Automatic updates.** Says whether the Hub installs updates by itself, with a link to **Features**, where you
  switch it.

### When the Hub has Enterprise

With the Enterprise feature on, **Security** ends with one line: sign-in, roles, two-step sign-in, certificates and the
activity log are set in the **Enterprise** tab, with an **Open Enterprise** link to it.

## In the app (Android)

These rows are kept on that phone only and need no setup code.

- **Settings**, **Hub connection**, under **Security**, **This phone**: **Check the fingerprint when pairing by
  address** (on). Pairing by address then shows the Hub's certificate fingerprint for you to compare first. Turning it
  off asks first, and the row then shows that it needs a look.
- **Settings**, **App updates**:
  - **Look for app updates by itself** (on). The app looks when it starts, when it reaches the Hub again and once a
    day. Off: it looks only when you tap **Check for updates**.
  - **Use GitHub when the Hub can't answer** (on). Off: the app gets updates only from your Hub and never contacts
    GitHub.

## In the web app and at the Terminal

At home, the web app's **Settings** has a **Security** group. It shows what each of the Hub's settings above is now: on
or off, set or not set, a number (for a list, how many entries), **Not known** when the Hub cannot read it, or **Set by
Enterprise policy**. It never shows an address, a name or a passphrase, and nothing can be changed there: **Open the Hub
page** at its end leads to **Settings**, **Security**. The group is not shown at the public address. With Enterprise roles
on, it needs a role that may see the system settings.

At a Terminal on the Hub, `sudo spoolwarden config` has a **Security** group: **Trusted computers**, **Home network
ranges**, **Names for this page**, **Allow printer changes from the public address** (with web access), **Web
passphrase**, **Alerts to phones while the web app is closed** (with web access) and **How often to check for updates**
(with automatic updates). It asks before a change that lowers protection, and before trusted computers are turned off.
`spoolwarden config show` lists the same; without `sudo`, **Trusted computers** reads **Not known**. The same keys work
with `sudo spoolwarden config set`, for example `web.lan`; trusted computers has no key. `sudo spoolwarden setup-code`,
`sudo spoolwarden backup password`, `sudo spoolwarden inventory api-clients` and `sudo spoolwarden features` cover the
setup code, the backup password, the API clients and the Features.

## Always on

These safeguards cannot be disabled through the Security settings.

- **Only requests from the Hub's own pages are accepted.** Without this check any web site you visit could make changes
  on your Hub through your browser.
- **Only the Hub's own names are answered.** It stops a web site from reaching the Hub page under a name of its own; add
  your own names under **Names for this page** instead.
- **Pages cannot be shown inside other sites.** The Hub's pages tell the browser not to frame them or keep them.
- **Size limits on requests.** Ordinary use never comes near them; the Hub page refuses oversized requests.
- **Three seconds between network tests.** It keeps the Hub page from being used to flood your printers or other
  computers.
- **Signed releases.** Updates, rollbacks and the installer use only releases signed with the Spoolwarden key. Signature checks reject releases that fail verification.
- **Each app checks the Hub's certificate.** Phones, Slicer Sync, the Weigh Station and Tag Readers keep the Hub's
  certificate from pairing and never trust a new one by themselves. Certificate pinning prevents a different host from inheriting an existing pairing.
- **Every device has its own key, with only the rights it needs.** Pairing, alerts and every app are built on these
  keys; a Weigh Station key, for example, reaches only the Weigh Station's part of the Hub. Forget a device on
  **Devices** to take its key away.
- **Pairing codes are short-lived.** A pairing code works for 10 minutes and a pairing QR code once; both exist only
  while you pair.
- **A restore uses only the file you confirmed.** The Hub checks that the backup is still the one whose checksum it
  showed you.
- **Secrets are kept where only the system can read them.** The setup code, the trusted computers, keys and
  passwords are readable by the Hub's own system account at most, and every setting in **Security** is written by the
  Hub's protected helper, not by the Hub page itself.
- **The Hub's services run with limited rights.** Each runs as its own account, with read-only system folders.
- **Secrets are kept out of logs.** Codes, keys and passwords are never written to a log or put in an address.
- **Changes are recorded.** Each change on the Hub page leaves a line in the system log with the address it came from.
- **Only Claude can sign in to the connector.** The sign-in accepts only Claude's own addresses.
- **The app keeps its key encrypted.** On the phone the Hub key is encrypted with the phone's own key store and left
  out of phone backups.
- **Uninstalling keeps your data.** Removing the data as well asks you to type `purge`.

## Current Enterprise authentication controls

For configurable passkeys, multi-factor authentication, sign-in policy and recovery, see [Enterprise](enterprise.md#passkeys-webauthn).
