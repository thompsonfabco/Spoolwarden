"""MR-AT-W4L-X0375 (stalled half): while backups are refused because Enterprise is on and no backup password is set, the
Backups group says so above the password form (RTA-X0375). The flag is the backup list's `backups_stalled` (lane srv-a);
an older Hub that does not send it shows nothing new. Real Hub page. Transport control: the backup list answer (the test Hub
has no Enterprise to stall its backups)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

# transport control: the backup list, with `backups_stalled` set to %FLAG% (`null` leaves the key out, as an older Hub does)
ARM = """
const flag = %FLAG%;
window.__fake["POST /setup/api/backups/list"] = () => ({ status: 200, json: { backups: [], keep_days: 30, password_set: false,
  ...(flag === null ? {} : { backups_stalled: flag }) } });
"""

# the page script: opens Settings > Backups and reads back the group's text once the password form is there
DRIVE = """
location.hash = "#settings/backups";
await pageUp();
await unlockWithCode();
await until(() => $("#set-backups-password"), "the backup password form");
const group = $('.settings__group[data-id="backups"]');
return { text: group.innerText, stalled: !!group.querySelector(".backups__stalled:not([hidden])") };
"""


def _run(hub, tmp_path, name, flag):
    return drive(hub, tmp_path, name, DRIVE, ARM.replace("%FLAG%", flag))


def test_stalled_backups_are_said_in_the_backups_group(hub, tmp_path):
    out = _run(hub, tmp_path, "w4lx0375on", "true")
    assert out["stalled"] and T("settings_backups_stalled") in out["text"], "no stalled-backups warning: " + out["text"][:300]


def test_no_flag_or_a_false_flag_says_nothing(hub, tmp_path):
    for name, flag in (("w4lx0375off", "false"), ("w4lx0375old", "null")):
        out = _run(hub, tmp_path, name, flag)
        assert not out["stalled"], f"a stalled warning without the flag ({flag})"


# page script: reads the Backups group of a locked page, then unlocks it and reads the group again
LOCKED = """
location.hash = "#settings/backups";
await pageUp();
await until(() => $('.settings__group[data-id="backups"]'), "the Backups group");
await sleep(1000);
const group = () => $('.settings__group[data-id="backups"]');
const locked = group().innerText;
await unlockWithCode();
await until(() => $("#set-backups-password"), "the backup password form");
return { locked, unlocked: group().innerText };
"""


def test_a_locked_page_does_not_call_the_backups_unencrypted(hub, tmp_path):
    out = drive(hub, tmp_path, "w4lx0375locked", LOCKED, ARM.replace("%FLAG%", "null"))
    assert T("settings_backups_warning") not in out["locked"], out["locked"][:300]
    assert T("settings_backups_warning") in out["unlocked"], out["unlocked"][:300]    # no password set: now it is true
