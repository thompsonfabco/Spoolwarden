# Install the app

The Spoolwarden app is how you add spools, look them up, load them into printer slots and see your printers
from an Android phone. It talks only to your own Hub at home.

> **Beta.** The app is not in the Google Play Store or F-Droid. It comes as a file, `spoolwarden.apk`, on the
> project's GitHub Releases page. See [Known gaps](known-gaps.md).

## What you need

- An **Android phone or tablet with Android 10 or newer**.
- The **Hub installed and running** on your home network: [Install the Hub](install-server.md).
- The phone on the **same Wi-Fi network** as the Hub.
- Access to the Hub's Terminal, to show the pairing code (`sudo spoolwarden pair`).
- Optional: a phone with **NFC**, to read spool tags. Turn NFC on in the phone's settings; the app asks for no
  permission for it. The app works without NFC, and without a camera (pair by typing the code instead).

## 1. Download the app

Use either way:

- **From GitHub:** on the phone, open the project's GitHub **Releases** page in Chrome and tap
  `spoolwarden.apk` under **Assets** of the newest release.
- **From your Hub:** a Hub installed from a release also has the app. On the phone, open
  `https://<computer name>.local/app.apk` (for example `https://my-server.local/app.apk`; on a Hub that kept port 8710,
  `https://my-server.local:8710/app.apk`). Chrome warns
  that the connection is not private, because the Hub uses its own certificate. Tap **Advanced**, then
  **Proceed**. The download itself is the same file as on GitHub.

Chrome may say the file can be harmful. Tap **Download anyway**.

## 2. Install it

1. Open the downloaded file: tap the notification, or open **Files** → **Downloads** → `spoolwarden.apk`
   (`filament-kit.apk` when it came from your Hub).
2. Android asks to allow apps from this source. Tap **Settings**, turn on **Allow from this source** for Chrome
   (or Files), and go back.
3. Tap **Install**.
4. **Google Play Protect** may say it doesn't recognise the app, or offer to scan it. That happens to any app
   not from the Play Store. Choose to scan it or **Install anyway**.
5. Tap **Open**.

The words differ a little between phone brands and Android versions.

## 3. Pair the phone with your Hub

Pairing lets the app trust your Hub and lets the Hub know your phone. You do it once per phone.

1. **On the Hub**, in Terminal:

   ```bash
   sudo spoolwarden pair
   ```

   It shows a QR code, the Hub's certificate fingerprint and a 6-digit pairing code. They are good for about
   10 minutes. (The installer showed the same at the end of the install; if that code is still fresh, use it. The Hub page,
   `https://<computer name>.local/setup`, or with `:8710` after the name on a Hub that kept that port, can show a pairing code too.)

2. **On the phone**, the app opens on **Pair with your Hub**. It asks for each permission only when it first
   needs it, not at the start:
   - On **Android 17 or newer**, the first time the app looks for your Hub it asks for **local network
     access**. Tap **Allow**. Without it, the app can't find or reach your Hub. If you said no, the app shows
     **Allow** again; if Android no longer asks, tap **Open app settings** and allow it there.
3. Tap **Scan QR code** and allow the camera when asked. Point it at the QR code in the Terminal. That's it: the
   app opens its home screen. **Keep the white border around the QR code:** scan it from the whole Terminal
   window, and don't crop it or zoom in so far that the border is cut off. (`sudo spoolwarden pair` draws the code
   with its own white background, so a dark Terminal is fine.)

**If the camera can't read the QR code** (a small or blurry Terminal window helps neither):

1. Under **Hubs found on this network**, tap your Hub: it goes straight to the fingerprint check. If it's not
   listed, tap **Enter the address instead** and type the computer's name with `.local` (for example `my-server.local`) or its IP
   address. Leave **Port** empty: the app then tries 443 and then 8710.
2. The app shows **Check the Hub's fingerprint** with the Hub's address and its full fingerprint. Compare it
   with the fingerprint shown with the pairing code (in the Terminal, or on the Hub page). If they are the
   same, tap **It matches**. If they differ, tap **It does not match** and stop: something else is answering at that
   address.
3. Under **Enter the pairing code**, type the 6-digit code.

To pair another phone, run `sudo spoolwarden pair` again: each code works once.

## What you see after pairing

The home screen shows the buttons **Add spools**, **Search**, **Printers** and **Settings**.
**Add from label photos** requires an enabled Label Reader engine (`local_intake` or `ai_intake`). Cloud recognition requires an Anthropic API key; local recognition does not.
**Settings** shows the Hub and its fingerprint and has **Open the Hub page** (the Hub's own page in your
browser, for what the app doesn't do: Features, keys, devices, backups; it asks for the setup code), **Pair again** and
**Forget this Hub**. Its switch **Check the fingerprint when pairing by address** controls whether the fingerprint step is left out when you pick a Hub from the list or type its address.
**Settings** also has **Alerts**: the switch **Alerts on this phone** turns on notifications for print and Hub alerts,
which arrive only while the phone can reach the Hub ([Alerts](android-app.md#4-alerts)).

## Updates

The app updates itself from your Hub. When the Hub has a newer app (after `sudo spoolwarden update`),
the home screen shows **Update ready: Spoolwarden <version>.** Tap **Install update**. The first time,
Android asks to let Spoolwarden install apps: allow it, go back and tap **Install update** again. If Android's
install window was closed after the download, the app shows **Tap to install** to open it again.

### Update refused

If the app's own update says **Android refused this update** and you did not build the app yourself, don't uninstall
the app. A release update is always signed like the app you already have, so a refusal means this file is not from
the same maker: check who runs the Hub and where its app came from. (This is different from **App not installed**
below, which happens when you install a downloaded file over an older copy signed by someone else.)

## Common problems

- **"App not installed"** (when you install a downloaded file yourself, from outside the app): the phone has an older
  copy signed by someone else, for example a test build. Uninstall the old app first (your spools are on the Hub, not the phone), then install again.
- **The download from your Hub fails** ("no app package is installed on this server"): the Hub's copy
  is only there when it was installed from a release. Use the GitHub download instead.
- **No Hubs found, or "Connecting..." never finishes**:
  - Check that the phone is on the home Wi-Fi, not mobile data or a guest network.
  - On Android 17 or newer, check that **local network access** is allowed (app settings → permissions).
    - Check that the Hub is running: `sudo spoolwarden status` on the Hub.
  - If the Hub's firewall is on, see [Install the Hub, Common problems](install-server.md#common-problems).
  - Use **Enter the address instead** with the Hub's IP address instead of its name.
- **The code has expired or was already used**: run `sudo spoolwarden pair` again and use the new code.
- **The Hub's certificate has changed**: the app shows the new fingerprint. This is expected after you
  reinstalled the Hub or moved it to another computer. **Trust the new certificate** keeps this pairing;
  **Pair again** pairs as above with a new code, and after a reinstall with `--purge` that is what you need, because
  the Hub no longer knows this phone. If you did not expect the change, another device may be answering at that
  address, and trusting it gives that device this phone's access.
- **To remove a phone from the Hub**: `sudo spoolwarden devices` lists paired phones;
  `sudo spoolwarden devices forget <device>` removes one.

Next: [Using the app](android-app.md) (set up a printer, map its slots, add spools). More on everything else: [user guide](user-guide.md).
