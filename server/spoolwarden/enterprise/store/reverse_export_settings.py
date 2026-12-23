"""The settings files of the reverse export (`reverse_export`): which may go out, the settings as a Hub without
PostgreSQL takes them, and the owners and modes of the exported folders.

A settings file goes out only when it is listed in `GOES`, with why. `STAYS` names what never goes, with why. A name in
neither list stays and the report says so."""
from __future__ import annotations

import os
import re
from pathlib import Path

from ... import config, hostlayout, modules, perms
from ... import datastore_mode as dm
from ...backup import policy as backup_policy

# (pattern of a name below the settings folder, why it goes out)
GOES = tuple((re.compile(p), why) for p, why in (
    (r"config\.(xml|json)", "the Hub's settings, written from the database"),
    (r"web_passphrase", "the page's passphrase the owner set"),
    (r"(cert|key)\.pem(\.bak)?", "the certificate the phones and stations trust, and its key"),
    (r"(bambu|klipper)_hardware\.xml(\.previous)?", "the owner's hardware tables"),
    (r"reader-ota\.pub", "an operator's public key for reader updates"),
    (r"anthropic_key|local_intake_token|github_token", "a key or token the Hub works with, written from the database"),
    (r"inventory-api-clients\.xml", "the API client list, written from the database"),
    (r"enterprise/last-drill\.xml", "the last restore drill's result, written from the database"),
))
# (pattern, why it never goes out); a name that every backup leaves out stays too, whatever GOES says
STAYS = tuple((re.compile(p), why) for p, why in (
    (r"backup_password", "the backups' password: without it backup/ cannot be opened"),
    (r"root-mfa(/.*)?", "the root helper's second-factor key and store"),
    (r"setup_code(\.plain)?", "the setup code: the new Hub makes its own"),
    (r"setup_lockout(\..*)?", "wrong tries at this Hub's setup code"),
    (r"setup_trusted\.xml", "hashes of the trusted computers' tokens: unlock each computer again"),
    (r"\.settings-in-database|settings-last-known\.json(\..*)?|\.print-management-(enabled|admission-epoch)(\..*)?",
     "this machine's own marker"),
    (r"(.*/)?[^/]*\.lock|job_run|pending_port", "a lock or a job of this machine"),
    (r"config\.xml\.unreadable.*", "a damaged settings file kept aside: no Hub reads it"),
    (r"corrections-send\.xml|reader-setup\.(xml|json)(\.sha256)?|test-fault", "a pending job's file"),
    (r"enterprise(/.*)?", "Enterprise's own: it is off in the exported settings"),
    (r".*" + re.escape(dm.SEAL_SUFFIX) + r"(/.*)?", "the old copy of a store that moved to PostgreSQL"),
))
BACKED_ETC = backup_policy.HOST_SPOOLS[0][0]     # the settings folder's name in the backup's lists
# the owner and mode of each exported folder, as a Hub has it; perms.TABLE names what differs below it
FOLDERS = {
    "etc": perms.get("etc"),
    "state": perms.Perm(perms.KIT, perms.KIT, 0o750),
    "web": perms.Perm(config.WEB_USER, config.WEB_USER, 0o750),
    "inventory": perms.Perm(hostlayout.INVENTORY_USER, hostlayout.INVENTORY_USER, 0o700),
    "backups": perms.Perm(perms.ROOT, perms.ROOT, 0o700),
}


def classify(name: str) -> tuple[bool | None, str]:
    """(True, why it goes out), (False, why it stays) or (None, "") for a name in neither list."""
    listed = next((why for pattern, why in GOES if pattern.fullmatch(name)), None)
    stays = next((why for pattern, why in STAYS if pattern.fullmatch(name)), None)
    if backup_policy._excluded(BACKED_ETC, name):
        return False, stays or "every backup leaves it out"
    if listed is not None:
        return True, listed
    return (False, stays) if stays is not None else (None, "")


def home(cfg: dict) -> tuple[dict, list[str]]:
    """(`cfg` for a Hub without PostgreSQL, the modules switched off for it): Enterprise and what needs it."""
    on = modules.enabled(cfg)
    if "enterprise" not in on:
        return cfg, []
    off = ["enterprise", *modules.dependents_closure("enterprise", on)]
    return {**cfg, "modules": modules.module_map(on - set(off), cfg)}, off


def give(folder: Path) -> None:
    """Give the exported folders and files the owners and modes of a Hub, so that `cp -a` puts them as they belong. An
    account this machine lacks, or a process that is not root, leaves the owner as it is."""
    if not perms.supported():
        return
    for root, own in FOLDERS.items():
        base = folder / root
        for path in (base, *base.rglob("*")):
            key = root if path == base else f"{root}/{path.relative_to(base).as_posix()}"
            perm = own if path == base else perms.lookup(key)
            if perm is not None and path.is_dir() and not perm.mode & 0o100:
                perm = None             # a pattern for the files of a folder that also matched a folder
            if os.geteuid() == 0:
                os.chown(path, *perms.ids(perm or own))
            if perm is not None:
                os.chmod(path, perm.mode)
