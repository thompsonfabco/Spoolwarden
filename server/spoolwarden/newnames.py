"""The new names of the rename to Spoolwarden that the server introduces, kept in one place: one edit here changes a name
everywhere it is set or read. The old names stay in the modules that own them (as `LEGACY_*` constants and the like).
The prefix of the new environment variables, `SPOOLWARDEN_`, is `envnames.NEW_PREFIX` and is not repeated here."""
from __future__ import annotations

# ---- cookies (browser) ----
SESSION_COOKIE = "__Host-sw_session"        # the Hub sign-in session; set under this name only
DEVICE_COOKIE = "__Host-sw_device"          # the device marker of a full sign-in; set beside the old name
SSO_NONCE_COOKIE = "__Host-sw_sso_nonce"    # binds a provider sign-in to the browser that started it
CONSENT_COOKIE = "__Host-sw_consent"        # binds an "allow this sign-in" page to the browser that signed in
TRUSTED_COOKIE = "sw_setup_trusted"         # the trusted-computer token of the setup page; set beside the old name
CAMERA_COOKIE = "sw_setup_camera"           # the camera view session; set under this name only
STATION_COOKIE = "sw_station_session"       # the station page session; set under this name only

# ---- Klipper macro family (the printer pack's new names; the bridge reads these beside the old ones) ----
MACRO_PREFIX_HIDDEN = "_SW_"                # new prefix of a macro whose old name starts with `_FK_`
MACRO_PREFIX = "SW_"                        # new prefix of a macro whose old name starts with `FK_`

# ---- Bambu calibration job ----
CALIB_PREFIX = "sw-calib-"                  # the file/job prefix of the calibration job under the new name
