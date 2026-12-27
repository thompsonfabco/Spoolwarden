# Security settings

Configure Hub security under **Settings > Security**. Android also provides device-specific security controls. The interface explains the effect of disabling each configurable safeguard. Mandatory safeguards are listed under **Always on**.

For the Hub page itself (its address, the setup code and trusted computers) see
[The Hub page](user-guide.md#the-hub-page-v040).

## On the Hub page

**Settings**, **Security** comes right after **Network and addresses**. Saving a change asks for the setup code like
the other settings, unless the computer is trusted or the setup code is turned off. The security fields that used to be under **Network and addresses**
and the **Web passphrase** group are now here; an old link to the Web passphrase opens **Security**.

### Changes on the Hub page

- **Ask for the setup code.** On unless you turn it off. Off, the Hub page asks no code and has no lock: anyone who
  reaches it from your home network (and from outside it, if a local network range is not private) can change settings,
  printers and backups and see printer addresses. A computer or app given access meanwhile keeps it after the code is on
  again.
  Turning it off takes the typed code, also on a trusted computer; turning it on needs none. Trusting a computer still
  needs the code, and a restore still asks for its confirmation word. Whoever used the Hub while it was off may know the
  code, so make a new one with `sudo spoolwarden setup-code --new`. With Enterprise on there is no switch: the Enterprise
  policy decides. On the Hub: `sudo spoolwarden config set security.require_code off` (or `on`).
- **Wrong setup codes before a wait.** How many wrong codes one address may try in 10 minutes: 3 to 20, 5 unless you
  change it, or 0 for no limit per address (the page asks first). After 30 wrong codes from all addresses together
  everybody still waits, longer each time. On the Hub: `sudo spoolwarden config set security.code_tries 3`.
- **Trusted computers.** The same switch as on **Devices**. On, a browser where the setup code worked once can be
  trusted and then needs no code until some days after its last use. Off forgets every trusted computer, and every change
  needs the setup code. **See trusted computers** opens the list on **Devices**.
- **Days a computer stays trusted.** 1 to 365, 90 unless you change it. Fewer days count at once, also for computers
  already trusted; more count from a computer's next use. On the Hub: `sudo spoolwarden config set trusted.days 30`.
- **Make a new setup code.** Asks for the current code (a trusted computer cannot do this without it), then shows a
  new one once. Write it down: the old code works until you press **Use this code**, and the offer ends after 10 minutes.
  If the Hub's answer is lost, try the new code first, then the old one. Trusted computers stay trusted.
  If you have forgotten the code, use a Terminal on the Hub: `sudo spoolwarden setup-code --new`; add
  `--revoke-trusted` to forget the trusted computers as well.

### Who can reach the Hub

- **Local network ranges.** The Hub page and the web app answer only these addresses. A change that would shut out the
  computer you are using is refused, and the list cannot be empty or allow everyone.
- **Names for this page.** Other names under which the Hub page may be opened. The Hub's own names and addresses always
  work.
- **Private addresses only.** On (the default), the Hub exchanges data only with your home network and the AI service.
  Off, the Hub may send to and receive from any address: any address your router lets through can reach the Hub's
  sign-in and pairing. The Hub page and the web app stay limited to the home network ranges. While Enterprise is on this
  stays on. Going back to an older version closes the Hub first and keeps your choice for the next update. Set it on the
  Hub page, or with `sudo spoolwarden config set security.private_only off` (or `on`) and then
  `sudo spoolwarden features apply`.
- **Announce the Hub on the home network.** On (the default), the apps find the Hub by themselves. Off, they no longer
  do: scan the QR code or type the Hub's address. The Hub's `.local` name goes on working. Set it on the Hub page, or
  with `sudo spoolwarden config set security.mdns off` (or `on`) and then `sudo spoolwarden features apply`.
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
- **Tag readers only look up tags.** Only on a Hub that admits a tag reader by its address (set up by a 0.7.x move). On
  (the default), that address can look up tags and read, and changes nothing. A registered Klipper printer proven to be at
  the same address keeps its rights, and so does an exact **Read and write** entry of the client list for it. Set it on the
  same screen, or with `sudo spoolwarden config set inventory_reader_only off` (or `on`).

### Paired devices

- **See paired devices** opens the list on **Devices**, where you forget a phone, PC or Weigh Station so that its key
  stops working.
- **Remove devices not used for (days).** A paired phone, PC or Weigh Station that is not used on this many days of the
  Hub running is removed and must be paired again; the alerts list says why. 0 (the default) is off, otherwise 7 to 730.
  The days are counted from the moment it is turned on, and days the Hub is off do not count. The Hub's own pairings are
  never removed. Turning it on or making it shorter asks first. With a command:
  `sudo spoolwarden config set security.device_idle_days 90`.

### Web app and remote access

Shown when **Web access** or **Remote access** is on in **Features**.

- **Allow changes from the public address** (`web.public_changes`). Shown only when **Web access** itself is on. Off (the
  default): the web app at the public address shows printers, alerts and voice but changes none of them. On: it may add,
  change and forget printers, change the alert settings the web app offers at home, and send voice requests as at home.
  At home it always can. Nothing else opens: sign-in, roles, the address list and feature switches stay as they are.
  With Enterprise roles on, a voice change or test at the public address needs a signed-in person who may change stations.
  The web app shows no voice group to a signed-in person who may not, such as a viewer or an operator, at home or away,
  and to nobody at the public address when roles are on without a sign-in.
  A Hub that had the earlier **Allow printer changes** turned on reads **On for printers only**: alerts and voice stay
  off until you choose **Allow alerts and voice too**, and **Turn off** switches off all three. The earlier name
  `web.printer_changes` is still taken by `config set` for one release: `on` means printers only, `off` means both off.
- **Web passphrase.** Approves Claude's connector on the web access sign-in page. The row says whether a passphrase is
  set. To set or replace it, type it in **New passphrase** and again in **New passphrase again** (at least 12
  characters), then **Save** the group. Left empty, the passphrase stays as it is. The row shows only while **Web
  access** or **Remote access** is on, so set the passphrase after you turn one of them on.

### Connector sign-in

Shown when **Web access** is on in **Features**. A change counts at the next sign-in or renewal, without a restart.

- **Ask for the passphrase to allow a connector.** On (the default): allowing a connector on the sign-in page takes the
  web passphrase. Off: the **Allow** button is enough, so anyone on your home network can allow a connector, also by
  opening a link someone sent (the page asks first). The page still answers only your home network, and with multi-user
  sign-in on an administrator still signs in. On the Hub: `sudo spoolwarden config set security.passphrase_required off`.
- **Wrong passphrases before a wait.** How many wrong passphrases the sign-in page takes in 10 minutes, from all
  addresses together: 1 to 20, 5 unless you change it, or 0 for no limit (the page asks first). Refused administrator
  sign-ins on that page are counted with them, so 0 lifts that limit there too; the Hub's own account lockout still
  applies to administrators. On the Hub: `sudo spoolwarden config set security.login_tries 3`.
- **Days a connector stays allowed without use.** 1 to 365, 60 unless you change it. After that many days without a
  renewal the connector has to be allowed again. Fewer days count at once; more count from the connector's next
  renewal. On the Hub: `sudo spoolwarden config set security.connector_days 30`.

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

These rows are kept on that phone only and need no setup code. **Settings**, **Security**, under **This phone**, has all
three; it opens with or without a paired Hub. **Hub connection** and **App updates** have an **Open Security** button.

- **Check the fingerprint when pairing by address** (on). Pairing by address then shows the Hub's certificate
  fingerprint for you to compare first. Turning it off asks first, and the row then shows that it needs a look.
- **Look for app updates by itself** (on). The app looks when it starts, when it reaches the Hub again and once a day.
  Off: it looks only when you tap **Check for updates**.
- **Use GitHub when the Hub can't answer** (on). Off: the app gets updates only from your Hub and never contacts GitHub.

Under **On the Hub** the same page shows the paired Hub's settings as they are now, read-only; nothing of it is stored on
the phone. The rows go while the Hub cannot be reached or refuses, and an older Hub or one that does not tell this phone
gets one line instead. They are changed on the Hub page: **Open the Hub page** opens it at **Security**.

## In the web app and at the Terminal

At home, the web app's **Settings** has a **Security** group. It shows what each of the Hub's settings above is now: on
or off, set or not set, a number (for a list, how many entries), **Not known** when the Hub cannot read it, or **Set by
Enterprise policy**. It never shows an address, a name or a passphrase, and nothing can be changed there: **Open the Hub
page** at its end leads to **Settings**, **Security**. The group is not shown at the public address. With Enterprise roles
on, it needs a role that may see the system settings.

At a Terminal on the Hub, `sudo spoolwarden config` has a **Security** group: **Trusted computers**, **Home network
ranges**, **Names for this page**, **Allow changes from the public address** (with web access), **Web
passphrase**, **Alerts to phones while the web app is closed** (with web access) and **How often to check for updates**
(with automatic updates). It asks before a change that lowers protection, and before trusted computers are turned off.
`spoolwarden config show` lists the same; without `sudo`, **Trusted computers** reads **Not known**. The same keys work
with `sudo spoolwarden config set`, for example `web.lan`; trusted computers has no key. `sudo spoolwarden setup-code`,
`sudo spoolwarden backup password`, `sudo spoolwarden inventory api-clients` and `sudo spoolwarden features` cover the
setup code, the backup password, the API clients and the Features.
`sudo spoolwarden config set security.mdns off` (or `on`), followed by `sudo spoolwarden features apply`, switches the
network announcement; `security.private_only` is set the same way.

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
