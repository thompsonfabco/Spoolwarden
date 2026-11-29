"""The root side of the kit server's /setup page (setup_page.py): the few writes the server, running as
filament-kit, cannot make itself, because they land in root's /etc/filament-kit or start a `modules apply`.

How it runs: `filament-kit-setup.socket` listens on /run/filament-kit-setup/setup.sock (root:filament-kit 660, so only
the service user and root can connect) with Accept=yes; each connection starts one `filament-kit-setup@.service`
(root, ProtectSystem=strict, writes only /etc/filament-kit) running `python -I -m filament_kit.setup_helper`, which
reads ONE request line (JSON, at most MAX_REQUEST bytes) from the socket, answers ONE line and exits.

What it accepts is a closed list (`OPS`), never a command, a path or a file name:

    check                                      only the code check: the page's own writes (printers, pairings,
                                               readers) ask this first; the server never checks a code itself
    key_set {key}  key_remove                  the Anthropic key (cli.write_key / cli.remove_key)
    passphrase_set {passphrase}                the web passphrase (cli.write_passphrase: scrypt, root:filament-kit 640)
    local_intake_token_set {token}  local_intake_token_remove   /etc/filament-kit/local_intake_token (the local label
                                               reader's bearer token, local_reader.write_token)
    module {name, on[, settings]}              one module on/off with the checklist's rules (modules.toggle,
                                               cli._apply_selection, cli._plan_error), saved, then an apply
    setting {key, value}                       web.public_url or station.url, checked, saved, then an apply
    general {key, value}                       one key of GENERAL, the only other list of what the page may write into
                                               config.json, each with its own check
    general_group {values}                     several keys of GENERAL: all checked first, then all saved or none; one
                                               restart / apply for the group; a refusal names each bad key in `errors`
    spoolman_url {url}                         an external Spoolman's address (the server has reached it), saved, then an apply
    mode {mode[, settings]}                    a mode preset (modules.set_mode, as `modules set`), saved, then an apply;
                                               never a mode without the server, which this page is part of
    apply                                      start the job `apply`
    job {name}                                 start one of the closed list of jobs (JOBS), one at a time; `restore`
                                               also takes {confirm: "restore", sha256}: the pinned upload must still
                                               have the hash the owner was shown (backup.confirm_pending)
    restore_pin                                the zip the page just received, copied at once into the root-only
                                               backups folder, hashed and checked: its summary and sha256 (the job
                                               restores only that copy, so the server cannot swap it afterwards)
    restore_forget                             drop the pinned upload
    backup_keep {days}                         how many days of backups the nightly backup keeps (1-365)
    backup_list                                the backups in the root-only folder: names, sizes, dates
    backup_last                                the time of the newest backup, no code and nothing else about it
    backup_open {name}                       one of them, handed to the server as an open file (SCM_RIGHTS) beside the
                                               reply, for one download: the folder and the files stay root only
    journal {unit, lines}                      the last lines (at most 200) of a service of a module that is on, by an
                                               argument list; read only, at most JOURNAL_MAX bytes back
    station_pairing                            server_api.pairing_state(): the station's pairing folder is closed to the
                                               service user, so a whole Overview asks here
    trust_status {token}                       is this cookie's computer trusted (no code: it says nothing else)
    trust_add {name}                           trust a computer, only with the typed code; the one reply holding a secret,
                                               which goes to the browser's cookie and nowhere else
    trust_list  trust_rename {id, name}  trust_revoke {id}  trust_revoke_all  trust_enabled {enabled}
    reader_usb {ssid, pass, buzzer[, port][, name][, printer]}   the Printer Station plugged into this server: the answers checked,
                                               left root-only in /etc/filament-kit/reader-setup.xml (and .json) for the job
                                               `reader_setup` (`reader setup --pending`), which deletes the file as it
                                               reads it; a job that does not start deletes it here
    port_change {port}                         change the Hub's web port: validated, written root-only to
                                               /etc/filament-kit/pending_port for the job `port_change` (`port <n> --yes`)

Every request carries the setup code and the page's client address, and this process is the only place a code is
checked (setup_code.check on the root-only hash, against the per-client and global lockout in
/etc/filament-kit/setup_lockout), before it reads anything else: a local process that reaches the socket without
the code can change nothing. A trusted computer's token stands in for the code here and nowhere else (trusted.py). Only root and the filament-kit user may connect (SO_PEERCRED; the socket is 660 and
the web unit cannot see it). The request must arrive within READ_TIMEOUT seconds. Values are never logged, never echoed in a reply, never put in a
command line. What the CLI functions print goes to the journal (stderr), not into the reply.

Jobs: long work runs in its own unit, `filament-kit-setup-job@<name>.service` (`python -I -m filament_kit.setup_helper
job-run <name>`), so it goes on when it restarts the kit server (and the page with it). The name passes the closed list
here, is the unit's instance, and is checked against the list again by the job; no argument is ever a secret, since
instance names show in systemctl and the journal. The job runs the same command the CLI has, with its output in
/run/filament-kit-setup/job.log (root:filament-kit 640), which the page reads. Without a terminal those
commands print neither the setup code nor a pairing link."""
from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:  # Windows dev PCs: tests only
    fcntl = None

from . import config, demo, lan, logging_cfg, modules, setup_code, trusted

log = logging.getLogger(__name__)

MAX_REQUEST = 16 * 1024
READ_TIMEOUT = 5.0
JOB_PREFIX = "filament-kit-setup-job@"              # one instance per job: filament-kit-setup-job@update.service
UPDATE_UNIT = "filament-kit-update.service"         # the timer's update; `sudo spoolwarden update` at a terminal has no unit
ACTIVE = ("activating", "active", "deactivating", "reloading")      # a oneshot is "activating" while it runs
# The closed list of jobs: the `spoolwarden` arguments each one runs.
# The page asked the owner first, so the jobs that ask at a terminal say yes: there is no terminal here.
JOBS = {"apply": ("modules", "apply", "--no-pair"), "update": ("update", "--yes"),
        "rollback": ("update", "--rollback", "--yes"),
        "check": ("update", "--check"), "station_pair": ("station", "pair", "--local"),
        "library_update": ("library", "update"), "library_rollback": ("library", "rollback", "--yes"),
        "remote_issue": ("remote", "issue", "--yes"),
        "backup": ("backup", "create"), "restore": ("restore", "--uploaded", "--yes"),
        # the local label reader: the page showed the release's sizes and the owner confirmed (tier: local_intake.tier)
        "local_intake_plan": ("local-intake", "plan"),         # the server cannot reach GitHub: a job, as `check`
        "local_intake_install": ("local-intake", "install", "--yes", "--planned"),
        "local_intake_remove": ("local-intake", "remove", "--yes"),
        # Share corrections (label_reader.share_corrections): the module's own config command, then its restart
        "local_intake_share": ("local-intake", "share-corrections"),
        # Send now on the corrections waiting: the reader does the upload, the job only asks it (and may wait long)
        "corrections_send": ("label-reader", "corrections", "send"),
        # the "Flash a device" tab, Printer Station plugged into the server: the answers wait in reader_flash.PENDING
        "reader_setup": ("reader", "setup", "--pending"),
        # the port number itself waits root-only in /etc/filament-kit/pending_port
        "port_change": ("port", "--yes"),
        "report": ("report",)}
WRAPPER = "/usr/local/bin/spoolwarden"
FINISHED = "==> finished (exit"
SETTINGS = ("web.public_url", "station.url")
JOURNAL_MAX = 64 * 1024
JOURNAL_LINES = 200
WRONG = "wrong setup code"
TRUST_GONE = "this computer is no longer trusted: type the setup code"
TRUST_OFF = "trusted computers are turned off (Devices)"
LOCKED = ("too many wrong setup codes: wait 10 minutes (longer after many from everywhere), or make a new code "
          "at the Hub, which also lifts the lock: sudo spoolwarden setup-code --new")
NO_CODE = "no setup code is set on this Hub yet; make one at the Hub: sudo spoolwarden setup-code"
APPLYING = "the last change is still being applied; wait until it has finished"
BUSY = {"apply": APPLYING, "update": "an update is running; wait until it has finished",
        "rollback": "a rollback is running; wait until it has finished",
        "check": "the check for updates is running; try again in a moment",
        "station_pair": "the Weigh Station is being paired; wait until it has finished",
        "library_update": "the Filament Catalog is being updated; wait until it has finished",
        "library_rollback": "the Filament Catalog is going back; wait until it has finished",
        "remote_issue": "the certificate is being issued; wait until it has finished",
        "backup": "a backup is being written; wait until it has finished",
        "restore": "a restore is running; wait until it has finished",
        "local_intake_plan": "the reader's release is being checked; try again in a moment",
        "local_intake_install": "the local label reader is being installed; wait until it has finished",
        "local_intake_remove": "the local label reader is being removed; wait until it has finished",
        "local_intake_share": "the Label Reader is being set for sharing corrections; wait until it has finished",
        "corrections_send": "the corrections are being sent; wait until it has finished",
        "reader_setup": "a Tag Reader is being set up; wait until it has finished",
        "port_change": "the Hub's port is being changed; wait until it has finished",
        "report": "a Hub report is being collected; wait until it has finished"}
# the checklist's setting prompts, back to their keys (cli._apply_selection asks by prompt)
_PROMPT_KEYS = {v: k for k, v in modules._SETTING_PROMPTS.items()}


class Refused(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def run_dir() -> Path:
    return Path(os.environ.get("FK_SETUP_RUN", "/run/filament-kit-setup"))


def job_log() -> Path:
    return run_dir() / "job.log"


def job_unit(name: str) -> str:
    return f"{JOB_PREFIX}{name}.service"


HEADER_WORDS = ("spoolwarden", "filament-kit")      # the first is written; a log from before the rename starts with the second


def header(name: str) -> str:
    return f"==> {HEADER_WORDS[0]} " + " ".join(JOBS[name])


def job_name_of(first_line: str) -> str | None:
    """Which job a log's first line names."""
    line = first_line.strip()
    return next((n for n in JOBS if any(line == f"==> {w} " + " ".join(JOBS[n]) for w in HEADER_WORDS)), None)


def _no_systemd() -> bool:
    return os.environ.get("FK_NO_SYSTEMD") == "1"


# ---------- the request ----------

def _text(req: dict, key: str, limit: int, *, word: bool = False, blank: bool = False) -> str:
    """A text field: at most `limit` characters, printable; `word`: no spaces inside; `blank`: may be empty."""
    v = req.get(key)
    if not isinstance(v, str):
        raise Refused(400, f"{key} must be text", field=key)
    v = v.strip()
    if (not v and not blank) or len(v) > limit or not v.isprintable() or (word and any(c.isspace() for c in v)):
        raise Refused(400, f"{key} is not usable" + (": one word of printable characters" if word else ""), field=key)
    return v


# Every request is normalised ONCE, here, before anything reads it (F-063, F-089, F-088, P3): each op has a schema of
# the fields it takes (field -> normaliser); a field outside it is refused, a field set to null stays null (as the
# handlers always saw it), and the access check and the handler see only the normalised dict, never the raw request.
# A value that is compared (an action, a secret's name) is stripped and case-folded and must then be one of the allowed values; a role id
# must be a real role; a yes/no is a real true or false. Text that is kept as it is (passwords, PEM, secrets) is only
# checked for its type and length.
MAX_DEPTH = 12          # nesting of objects and lists in a request (F-121): deeper is refused before it is read


def _bad(key: str, why: str) -> Refused:
    return Refused(400, f"{key} {why}", field=key)


def _n_raw(limit: int = MAX_REQUEST):
    """Text kept exactly as sent (a password, a PEM block, a secret)."""
    def norm(key, v):
        if not isinstance(v, str) or len(v) > limit:
            raise _bad(key, "must be text")
        return v
    return norm


def _n_text(limit: int = 1024):
    """Text, stripped of surrounding white space (Unicode spaces too)."""
    def norm(key, v):
        if not isinstance(v, str):
            raise _bad(key, "must be text")
        v = v.strip()
        if len(v) > limit:
            raise _bad(key, "is too long")
        return v
    return norm


def _n_choice(*allowed: str):
    """One of a closed list: stripped, case-folded, then compared exactly."""
    def norm(key, v):
        if not isinstance(v, str) or v.strip().casefold() not in allowed:
            raise _bad(key, "must be one of: " + ", ".join(allowed))
        return v.strip().casefold()
    return norm


def _n_flag(key, v):
    """A real true or false: no strings, no numbers (F-089, F-088)."""
    if not isinstance(v, bool):
        raise _bad(key, "must be true or false")
    return v


def _n_int(key, v):
    if not isinstance(v, int) or isinstance(v, bool):
        raise _bad(key, "must be a whole number")
    return v


def _n_port(key, v):
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise _bad(key, "must be a port number")
    return v


def _depth(value) -> int:
    """How deep `value` nests (iterative, so a deep value cannot overflow the stack)."""
    deepest, todo = 0, [(value, 1)]
    while todo:
        v, d = todo.pop()
        if isinstance(v, (dict, list)):
            deepest = max(deepest, d)
            if d > MAX_DEPTH:
                return d
            todo.extend((x, d + 1) for x in (v.values() if isinstance(v, dict) else v))
    return deepest


def _n_obj(key, v):
    """An object, checked further by the handler (sections, settings, a SCIM payload)."""
    if not isinstance(v, dict) or _depth(v) > MAX_DEPTH - 1:
        raise _bad(key, "must be an object")
    return v


def _n_value(key, v):
    """Any JSON value the handler checks by its own key (GENERAL's value)."""
    if _depth(v) > MAX_DEPTH - 1:
        raise _bad(key, "is nested too deeply")
    return v


def _n_list(item, limit: int):
    def norm(key, v):
        if not isinstance(v, list) or len(v) > limit:
            raise _bad(key, f"must be a list of at most {limit}")
        return [item(key, x) for x in v]
    return norm


def _n_role(key, v):
    """A role id that exists, as it is stored (role ids are lower case: "Administrator" is no role, F-089)."""
    from .enterprise import rbac
    if not isinstance(v, str):
        raise _bad(key, "must be a role id")
    v = v.strip()
    if not v:
        return None                     # the handler's default
    if rbac.get_role(v) is None:
        raise _bad(key, f"is not a role: {v[:64]!r}")
    return v


_IGNORED = object()


def _n_ignored(key, v):
    """Accepted for older pages and dropped: the helper takes it from the session it resolved itself (F-090)."""
    return _IGNORED


# certificate material goes through the certificate ops (PEM checks, mTLS sync, cert.changed), never here (F-088)
_CERT_SECRETS = frozenset({"ca_bundle", "saml_sp_key", "saml_sp_cert", "acme_account_key"})


def _n_secret_name(key, v):
    if not isinstance(v, str):
        raise _bad(key, "must be a secret's name")
    name = v.strip().casefold()
    if name in _CERT_SECRETS:
        raise Refused(400, f"{name} is certificate material: set it on the Certificates page", field=key)
    if name not in _ENTERPRISE_SECRETS:
        raise Refused(400, f"unknown enterprise secret {name[:64]!r}", field=key)
    return name


_ENVELOPE = {"op": _n_text(64), "code": _n_raw(256), "client": _n_raw(256), "enterprise_session": _n_raw(512)}
_USER_REF = {"user_id": _n_text(128), "username": _n_text(128)}
_SEALS = {"all": _n_flag, "session_ids": _n_list(_n_text(128), 10000)}
_SCHEMAS: dict[str, dict] = {
    "check": {},
    "key_set": {"key": _n_raw(400)},
    "key_remove": {},
    "passphrase_set": {"passphrase": _n_raw(1024)},
    "local_intake_token_set": {"token": _n_raw(400)},
    "local_intake_token_remove": {},
    "module": {"name": _n_text(64), "on": _n_flag, "settings": _n_obj},
    "setting": {"key": _n_text(64), "value": _n_raw(300)},
    "general": {"key": _n_text(100), "value": _n_value, "dry_run": _n_flag},
    "general_group": {"values": _n_obj, "dry_run": _n_flag},
    "backup_last": {},
    "spoolman_url": {"url": _n_raw(300)},
    "apply": {},
    "mode": {"mode": _n_text(64), "settings": _n_obj},
    "job": {"name": _n_text(64), "confirm": _n_text(32), "sha256": _n_text(128)},
    "journal": {"unit": _n_text(200), "lines": _n_int},
    "backup_keep": {"days": _n_int},
    "backup_list": {},
    "backup_open": {"name": _n_raw(255), "password": _n_raw(1024)},
    "report_open": {},
    "backup_password_set": {"password": _n_raw(1024)},
    "backup_password_remove": {},
    "restore_pin": {},
    "restore_password": {"password": _n_raw(1024)},
    "restore_forget": {},
    "station_pairing": {},
    "trust_status": {"token": _n_raw(512)},
    "trust_add": {"name": _n_raw(400)},
    "trust_list": {},
    "trust_rename": {"id": _n_text(64), "name": _n_raw(400)},
    "trust_revoke": {"id": _n_text(64)},
    "trust_revoke_all": {},
    "trust_enabled": {"enabled": _n_flag},
    "reader_usb": {"ssid": _n_raw(64), "pass": _n_raw(128), "buzzer": _n_text(8), "port": _n_raw(256),
                   "name": _n_raw(64), "printer": _n_raw(200)},
    "port_change": {"port": _n_port},
    "enterprise_get": {},
    "enterprise_policy_set": {"policy": _n_obj, **{k: _n_obj for k in (
        "toggles", "sessions", "password", "ldap", "saml", "oidc", "siem", "acme", "network", "devices")},
                              "ldap_bind_password": _n_raw(1024)},
    "enterprise_user_op": {"action": _n_choice("list", "create", "update", "delete", "set_password"), **_USER_REF,
                           "password": _n_raw(1024), "role": _n_role, "display_name": _n_text(200),
                           "email": _n_text(320), "source": _n_choice("local", "ldap", "saml", "oidc", "scim"),
                           "external_id": _n_text(512), "active": _n_flag, "enabled": _n_flag,
                           "must_change_password": _n_flag, "keep_session_id": _n_text(128)},
    "enterprise_role_op": {"action": _n_choice("list", "create", "update", "delete"), "id": _n_text(64),
                           "role_id": _n_text(64), "name": _n_text(100), "sections": _n_obj, "functions": _n_obj,
                           "overrides": _n_obj},
    "enterprise_secret_set": {"name": _n_secret_name, "value": _n_raw(), "delete": _n_flag},
    "enterprise_auth_local": {"username": _n_text(128), "password": _n_raw(1024)},
    "enterprise_auth_mfa": {"user_id": _n_text(128), "mfa_code": _n_raw(64)},
    "enterprise_saml_sp_key": {},
    "enterprise_change_password": {**_USER_REF, "current_password": _n_raw(1024), "new_password": _n_raw(1024),
                                   "password": _n_raw(1024), "keep_session_id": _n_text(128)},
    "enterprise_mfa_set": {**_USER_REF, "enabled": _n_flag, "secret_enc": _n_raw(4096),
                           "recovery_hashes": _n_list(_n_raw(256), 64), "last_step": _n_int,
                           "current_code": _n_raw(64), "password": _n_raw(1024)},
    "enterprise_mfa_reset": dict(_USER_REF),
    "enterprise_mfa_enrol_begin": {"user_id": _n_text(128), "enrol_code": _n_raw(64), "current_code": _n_raw(64)},
    "enterprise_mfa_enrol_confirm": {"user_id": _n_text(128), "code": _n_raw(32)},
    "enterprise_mfa_enrol_code": dict(_USER_REF),
    "enterprise_service_account_op": {"action": _n_choice("list", "create", "revoke"), "name": _n_text(128),
                                      "role": _n_role, "expires_in_days": _n_int, "expires_days": _n_int,
                                      "allowed_cidrs": _n_list(_n_text(64), 64),
                                      "cidr_allowlist": _n_list(_n_text(64), 64),
                                      "created_by": _n_ignored, "owner_id": _n_ignored, "sa_id": _n_text(128)},
    "enterprise_scim_op": {"auth": _n_raw(1024), "action": _n_choice("create", "delete", "patch"),
                           "payload": _n_obj, "user_id": _n_text(128)},
    "cert_info": {},
    "cert_renew_self": {"extra_dns": _n_list(_n_text(253), 100), "hosts": _n_list(_n_text(253), 100),
                        "days": _n_int},
    "cert_csr": {"cn": _n_text(253), "sans": _n_list(_n_text(253), 100), "key_type": _n_text(16)},
    "cert_upload": {"cert": _n_raw(), "key": _n_raw(), "chain": _n_raw()},
    "cert_ca_bundle": {"delete": _n_flag, "bundle": _n_raw(), "ldap_bind_password": _n_raw(1024)},
    "cert_acme_renew": {"directory_url": _n_text(2048), "domains": _n_list(_n_text(253), 100),
                        "email": _n_text(320), "ca_pem": _n_raw()},
    "session_seal": {"token": _n_raw(256)},
    "session_unseal": {"token": _n_raw(256)},
    "session_seals_drop": dict(_SEALS),
    "session_seals_forget": dict(_SEALS),
    "acme_csr": {},
    "acme_install": {"cert": _n_raw(), "chain": _n_raw()},
}


def normalise(req) -> dict:
    """The request as its op's schema takes it (see _SCHEMAS); Refused 400 for a field it does not take or a value
    it cannot use."""
    if not isinstance(req, dict) or not isinstance(req.get("op"), str) or req["op"] not in _SCHEMAS:
        raise Refused(400, "unknown request")
    schema = {**_ENVELOPE, **_SCHEMAS[req["op"]]}
    out: dict = {}
    for key, value in req.items():
        if not isinstance(key, str) or key not in schema:
            raise Refused(400, f"unknown field {str(key)[:40]!r} for {req['op']}", field=str(key)[:40])
        if value is None:
            out[key] = None             # as the handler always saw it: "not given" where it has a default
            continue
        got = schema[key](key, value)
        if got is not None and got is not _IGNORED:
            out[key] = got
    return out


def _check_code(text, client) -> None:
    client = client if isinstance(client, str) else "?"
    lock = setup_code.Lockout(setup_code.lockout_file())
    ticket = lock.attempt(client)
    if ticket is None:
        _, again = lock.standing(client)
        raise Refused(429, LOCKED, field="code", **({"retry_at": setup_code.local_minute(again)} if again else {}))
    ok = setup_code.check(text)
    if ok is None:
        lock.release(ticket)
        raise Refused(503, NO_CODE)
    if not ok:
        left, again = lock.standing(client)
        # a try that set off the global backoff leaves this client with nothing to count: it waits for that
        raise Refused(403, WRONG, tries_left=left, field="code", **({"retry_at": setup_code.local_minute(again)} if again else {}))
    lock.release(ticket, ok=True)


_HOSTNAME = re.compile(r"(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}"
                       r"[A-Za-z0-9])?)*\.?")


def _no_dns(host: str) -> list[str]:
    """apply.plan's `resolve` here: the helper has no network (PrivateNetwork), so a station.allow name is only
    checked for its form; the apply unit resolves it."""
    import ipaddress
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    if not _HOSTNAME.fullmatch(str(host)):
        raise OSError(f"{host!r} is not a host name")
    return [host]


def _plan_error(cfg: dict) -> str | None:
    """cli._plan_error without name lookups (see _no_dns)."""
    from . import apply
    try:
        apply.plan(cfg, resolve=_no_dns)
    except modules.ModuleError as e:
        return str(e)
    return None


class CannotTell(subprocess.SubprocessError):
    """systemctl gave no answer (it can fail during a daemon-reload): not the same as "nothing is running"."""


def _asked(*args: str) -> str:
    """What systemctl says. No match, or a unit that doesn't exist, is still exit 0 with nothing or "inactive"."""
    r = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=30, check=False)
    if r.returncode != 0:
        raise CannotTell(f"systemctl {args[0]} exited {r.returncode}")
    return r.stdout


def _running_jobs() -> list[str]:
    """The jobs whose unit is running or queued. list-units takes a pattern, `show` does not; --all because a oneshot
    is "activating" while it runs and a queued one still "inactive", which list-jobs shows."""
    names: list[str] = []
    pattern = JOB_PREFIX + "*"
    units = _asked("list-units", "--all", "--plain", "--no-legend", pattern)
    queued = _asked("list-jobs", "--plain", "--no-legend", pattern)
    for line in units.splitlines():
        f = line.split()
        if len(f) >= 3 and f[0].startswith(JOB_PREFIX) and f[2] in ACTIVE:
            names.append(f[0][len(JOB_PREFIX):].removesuffix(".service"))
    for line in queued.splitlines():
        unit = next((w for w in line.split() if w.startswith(JOB_PREFIX)), None)
        if unit:
            names.append(unit[len(JOB_PREFIX):].removesuffix(".service"))
    return names


def _applying() -> bool:
    """True while a job's unit runs or is queued (one job at a time). Raises CannotTell: the
    guards then refuse, and the log's reader keeps calling the job running."""
    if _no_systemd():
        return False
    return bool(_running_jobs()) or bool(_other_units())


def _other_units() -> list[str]:
    """The timer's update, when it runs."""
    if _asked("show", "--property=ActiveState", "--value", UPDATE_UNIT).strip() in ACTIVE:
        return [UPDATE_UNIT]
    return []


def _busy_text() -> str:
    if not _no_systemd():
        try:
            names = _running_jobs()
            if names:
                return BUSY.get(names[0], APPLYING)
            if UPDATE_UNIT in _other_units():
                return BUSY["update"]
        except CannotTell:      # it answered a moment ago that something runs: the log's first line can still name it
            pass
    try:
        with open(job_log(), encoding="utf-8", errors="replace") as fh:
            return BUSY.get(job_name_of(fh.readline()), APPLYING)
    except OSError:
        return APPLYING


@contextmanager
def _job_lock():
    """Held from the check through any save to the start: the socket starts one helper per connection (Accept=yes), and two
    could both see nothing running, or both save and one then be told it's busy. In /etc/filament-kit, the one place this
    helper may write."""
    if _no_systemd():
        yield
        return
    fd = os.open(config.paths().etc / "job.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _start_job(name: str, why: str = "", checked: bool = False) -> None:
    """`checked`: the caller ran _not_applying() under this same lock, so it is not asked again (each ask is several systemctl runs)."""
    if name not in JOBS:
        raise Refused(400, "no such job")
    if _no_systemd():
        return
    if not checked:
        _not_applying()
    unit = job_unit(name)
    try:
        r = subprocess.run(["systemctl", "start", "--no-block", unit], capture_output=True, text=True,
                           timeout=60, check=False)
        failed, err = r.returncode != 0, r.stderr.strip()
    except (subprocess.TimeoutExpired, OSError) as e:      # F-121: said as a refusal, never an uncaught error
        failed, err = True, type(e).__name__
    if failed:
        log.error("setup helper: cannot start %s: %s", unit, err)
        text = why or f"the job did not start; at the Hub: sudo spoolwarden {' '.join(JOBS[name])}"
        _incomplete(f"{name}: {text}")
        raise Refused(500, text)


def _start_apply(checked: bool = False) -> None:
    _start_job("apply", "saved, but the apply did not start; run at the Hub: sudo spoolwarden features apply", checked)


def _not_applying() -> None:
    try:
        busy = _applying()
    except CannotTell:
        log.warning("setup helper: systemctl gave no answer on what is running")
        raise Refused(503, "The Hub can't tell whether a job is running just now. Try again in a moment.") from None
    if busy:
        raise Refused(409, _busy_text())


def _sweep_stale_reader_pending() -> None:
    """Drop any leftover reader-setup files when no reader_setup job is running."""
    from . import reader_flash
    etc = reader_flash.pending_path().parent
    if not (reader_flash.pending_path().exists() or (etc / reader_flash.OLD_PENDING).exists()
            or any(etc.glob(reader_flash.pending_path().stem + ".*"))):
        return
    with _job_lock():
        if not _no_systemd():
            try:
                if "reader_setup" in _running_jobs():
                    return
            except CannotTell:
                return
        try:
            reader_flash.drop_pending()
        except OSError:
            pass


def _emit_settings_changed(**data: str) -> None:
    """settings.changed by whoever made the change (D8): the command line calls these functions inside its own
    `acting(cli)`; a request over the helper socket has no actor set, and it comes from the Hub page."""
    from . import event_sink
    actor = event_sink.current_actor_or("page")
    event_sink.emit_stored("settings.changed", "hub", {k: v for k, v in data.items() if v is not None}, actor=actor)


# ---------- the operations ----------

def _key_set(req: dict) -> dict:
    from . import cli
    cli.write_key(_text(req, "key", 400, word=True))
    _emit_settings_changed(group="ai", names="anthropic_key")
    return {}


def _key_remove(req: dict) -> dict:
    from . import cli
    removed = cli.remove_key()
    if removed:
        _emit_settings_changed(group="ai", names="anthropic_key")
    return {"removed": removed}


def _passphrase_set(req: dict) -> dict:
    from . import cli
    v = req.get("passphrase")
    if not isinstance(v, str) or len(v) > 1024:
        raise Refused(400, "passphrase must be text", field="passphrase")
    try:
        cli.write_passphrase(v)
    except cli.GroupMissing as e:
        raise Refused(500, f"{e}; nothing was changed") from None
    except ValueError as e:
        raise Refused(400, str(e), field="passphrase") from None
    _emit_settings_changed(group="web", names="web_passphrase")
    return {}


def _local_intake_token_set(req: dict) -> dict:
    from . import local_reader
    try:
        local_reader.write_token(_text(req, "token", 400, word=True))
    except ValueError as e:
        raise Refused(400, str(e)) from None
    _emit_settings_changed(group="label_reader", names="local_intake_token")
    return {}


def _local_intake_token_remove(req: dict) -> dict:
    from . import local_reader
    removed = local_reader.remove_token()
    if removed:
        _emit_settings_changed(group="label_reader", names="local_intake_token")
    return {"removed": removed}


def _answers(raw) -> dict[str, str]:
    """The settings a module needs (web.public_url, orders.file), as the checklist would ask for them."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise Refused(400, "settings must be an object")
    out = {}
    for key, value in raw.items():
        if key not in _PROMPT_KEYS.values() or not isinstance(value, str) or len(value) > 300:
            raise Refused(400, f"unknown or unusable setting {str(key)[:40]!r}")
        err = modules.check_setting(key, value)
        if err:
            raise Refused(400, f"{key}: {err}")
        if key == "orders.file":
            _orders_file(value.strip())
        out[key] = value.strip()
    return out


def _orders_file(value: str) -> None:
    """The order history file must be a regular .json file in the kit's state folder (the server reads it as the
    service user; the page may not point it anywhere else)."""
    state = config.paths().state.resolve()
    p = Path(value)
    try:
        real = p.resolve(strict=True)
    except (OSError, RuntimeError):
        real = None
    if (not p.is_absolute() or p.suffix.lower() != ".json" or real is None or not real.is_file()
            or state not in real.parents):
        raise Refused(400, f"orders.file must be an existing .json file in {state}")


def _module(req: dict) -> dict:
    from . import cli
    name, want = req.get("name"), req.get("on")
    if name not in modules.MODULES or not isinstance(want, bool):
        raise Refused(400, "name must be a Feature and on true or false")
    if name == "server" and not want:
        raise Refused(409, "this page is the Hub's: switch it off at the Hub: "
                           "sudo spoolwarden features off server")
    answers = _answers(req.get("settings"))
    _not_applying()
    cfg = config.load()
    on = modules.enabled(cfg)
    if (name in on) == want:
        return {"changed": False, "notes": []}
    chosen, notes = modules.toggle(on, name)
    need = [k for k in modules.missing_settings(chosen, cfg) if k not in answers and k != "station.allow"]
    if need:
        raise Refused(400, f"{name} needs {', '.join(need)} first", needs=need)
    err = cli._apply_selection(cfg, chosen, ask=lambda prompt: answers.get(_PROMPT_KEYS.get(prompt, "")))
    if err is None:
        err = _plan_error(cfg)
    if err:
        raise Refused(400, err)
    config.save(cfg)
    _emit_settings_changed(
        group="modules",
        feature=name,
        on="true" if want else "false",
        names=",".join(sorted(answers)) if answers else None,
    )
    _start_apply(checked=True)
    return {"changed": True, "notes": notes, "modules": sorted(modules.enabled(cfg))}


def station_url_error(value: str) -> str | None:
    """Why `value` is not a station address (http(s)://<host>[:port], nothing else), or None."""
    try:
        u = urlparse(value)
        u.port
    except ValueError:
        return "give the Weigh Station's address, e.g. http://station.local:5003"
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment \
            or u.path not in ("", "/"):
        return "give the Weigh Station's address, e.g. http://station.local:5003"
    return None


def _setting(req: dict) -> dict:
    key = req.get("key")
    if key not in SETTINGS:
        raise Refused(400, "key must be one of: " + ", ".join(SETTINGS), field="key")
    value = _text(req, "value", 300, word=True, blank=True)
    if value:
        err = modules.check_setting(key, value) if key == "web.public_url" else station_url_error(value)
        if err:
            raise Refused(400, err, field="value")
    _not_applying()
    cfg = config.load()
    modules.set_setting(cfg, key, value.rstrip("/") if key == "station.url" and value else (value or None))
    try:
        modules.validate(cfg)
    except modules.ModuleError as e:
        raise Refused(400, str(e)) from None
    err = _plan_error(cfg)
    if err:
        raise Refused(400, err)
    config.save(cfg)
    _emit_settings_changed(group=key.split(".")[0], names=key)
    _start_apply(checked=True)
    return {}


def _one_line(value, limit: int, *, keep_spaces: bool = False):
    if not isinstance(value, str):
        raise ValueError("must be text")
    text = value if keep_spaces else value.strip()
    if not text.strip() or len(text) > limit or not text.isprintable():
        raise ValueError(f"must be one line of at most {limit} characters")
    return text


def _whole(value, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ValueError(f"must be a whole number from {low} to {high}")
    return value


def _model(value) -> str:
    text = _one_line(value, 100)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", text):
        raise ValueError("must be a model name, with no spaces")
    return text


def _hosts(value) -> list[str]:
    """setup.hosts: more names the setup page answers to (DNS names only, never an address: those always work)."""
    if isinstance(value, str):
        value = [v for v in re.split(r"[\s,]+", value) if v]
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("must be at most 20 names")
    out = []
    for v in value:
        name = v.strip().lower().rstrip(".") if isinstance(v, str) else ""
        if not _HOSTNAME.fullmatch(name) or name.replace(".", "").isdigit():
            raise ValueError(f"{v!r} is not a DNS name")
        if name not in out:
            out.append(name)
    return out


def _cidrs(value, *, allow_empty: bool) -> list[str] | None:
    """Validate IPv4/IPv6 CIDR ranges (1..32 entries, rejecting prefixlen 0)."""
    if value is None:
        if allow_empty:
            return None
        raise ValueError("must have at least one CIDR range")
    if isinstance(value, str):
        value = [v for v in re.split(r"[\s,]+", value) if v]
    if not isinstance(value, list):
        raise ValueError("must be a list of CIDR ranges")
    if not value:
        if allow_empty:
            return None
        raise ValueError("must have at least one CIDR range")
    if len(value) > 32:
        raise ValueError("must be at most 32 CIDR ranges")
    out: list[str] = []
    for v in value:
        raw = v.strip() if isinstance(v, str) else ""
        if not raw:
            raise ValueError(f"{v!r} is not a CIDR range")
        try:
            net = ipaddress.ip_network(raw, strict=False)
        except ValueError:
            raise ValueError(f"{v!r} is not a CIDR range") from None
        if net.prefixlen == 0:
            raise ValueError(f"{v!r} is too broad (prefix length 0 is not allowed)")
        text = str(net)
        if text not in out:
            out.append(text)
    return out


def _bool(value) -> bool:
    if not isinstance(value, bool):
        raise ValueError("must be true or false")
    return value


def _reader(value) -> str:
    from . import intake
    if value not in intake.READER_CHOICES:
        raise ValueError("must be one of: " + ", ".join(intake.READER_CHOICES))
    return value


def _reader_url(value) -> str:
    from . import local_reader
    text = _one_line(value, 200)
    err = local_reader.check_url(text)
    if err:
        raise ValueError(f"is not usable: {err}")
    return text.rstrip("/")


def _reader_tier(value) -> str:
    from . import local_reader
    if value not in local_reader.TIERS:
        raise ValueError("must be one of: " + ", ".join(local_reader.TIERS))
    return value


def _look(value) -> str:
    if value not in config.LOOKS:
        raise ValueError("must be one of: " + ", ".join(config.LOOKS))
    return value


def _tts(value) -> str:
    if value not in ("auto", "espeak"):
        raise ValueError("must be auto or espeak")
    return value


def _log_level(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid log level")
    level = logging_cfg.normalize(value)
    if level is None:
        raise ValueError("invalid log level")
    return level


# What the page may write into config.json besides the two addresses in SETTINGS: key -> (check, then). Never in here:
# port, station.allow, modules, or anything with a path. "restart": the server reads it once, when it starts.
# "apply": `modules apply` acts on it.
GENERAL = {
    "server_name": (lambda v: _one_line(v, 100), None),
    "model": (_model, "restart"),
    "reads_per_day": (lambda v: _whole(v, 1, 100000), "restart"),
    "intake.history_keep": (lambda v: _whole(v, 0, 500), None),     # read per record (intake_history.keep)
    "station.tts": (_tts, "apply"),
    "appearance.theme": (_look, None),      # read on every page and api/info: no restart
    "setup.hosts": (_hosts, None),          # read on every request (setup_page.extra_hosts): no restart
    "web.printer_changes": (_bool, None),   # read on every request (printers_app.changes_allowed): no restart
    "web.lan": (lambda v: _cidrs(v, allow_empty=False), "apply"),
    "spoolman.allow": (lambda v: _cidrs(v, allow_empty=True), "apply"),
    # read on every label read (intake._call): no restart
    "intake.reader": (_reader, None),
    "local_intake.url": (_reader_url, None),
    "local_intake.tier": (_reader_tier, None),
    # read on every correction (V1.3); the job local_intake_share sets the reader the same way
    "label_reader.share_corrections": (_bool, None),
    "log_level": (_log_level, None),
}


def general_value(cfg: dict, key: str):
    cur = cfg
    for part in key.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def _restart_kit() -> None:
    """--no-block: this helper answers first; the page comes back when the server has restarted. A restart that
    does not go through is a journal line of this root unit (the change itself is saved by then, F-121)."""
    if not _no_systemd():
        try:
            subprocess.run(["systemctl", "restart", "--no-block", "filament-kit.service"], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=30, check=False)
        except (subprocess.TimeoutExpired, OSError) as e:
            _incomplete(f"the change is saved, but the Hub did not restart ({type(e).__name__}); at the Hub: "
                        "sudo systemctl restart filament-kit")


def _incomplete(text: str) -> None:
    """A saved change whose next step (the apply, a job, the restart) did not go through (F-121): a stored event (the
    helper's reply carries it to the Hub's store, check.failed raises the Hub's alert) and a journal line."""
    _reply_event("check.failed", {"type": "hub", "id": "setup_helper"}, {"text": text[:300]}, {"type": "page"})


SHARE_KEY = "label_reader.share_corrections"


def _share_refusal(cfg: dict, value) -> str | None:
    """Turning Share corrections on needs the reader this Hub installed (the job configures that one)."""
    from . import share_corrections
    return share_corrections.refusal(cfg) if value is True else None


def _lan_lockout_refusal(req: dict, new_lan: list[str]) -> str | None:
    """Refuse a web.lan change that would lock out the caller's own non-loopback address."""
    client = req.get("client")
    if not isinstance(client, str) or not client.strip():
        return None
    if not lan.is_lan(client.strip(), lan.parse_lan(new_lan)):
        return "would lock out your current address"
    return None


def _general(req: dict) -> dict:
    key = req.get("key")
    if not isinstance(key, str) or key not in GENERAL:
        raise Refused(400, "key must be one of: " + ", ".join(GENERAL), field="key")
    check, then = GENERAL[key]
    try:
        value = check(req.get("value"))
    except ValueError as e:
        raise Refused(400, f"{key} {e}", field="value") from None
    _not_applying()
    cfg = config.load()
    if key == SHARE_KEY:
        why = _share_refusal(cfg, value)
        if why:
            raise Refused(400, f"{key} {why}", field="value")
    if key == "web.lan":
        why = _lan_lockout_refusal(req, value)
        if why:
            raise Refused(400, f"{key} {why}", field="value")
    before = general_value(cfg, key)
    parts = key.split(".")
    cur = cfg
    for part in parts[:-1]:
        if not isinstance(cur.get(part), dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value
    if then == "apply":
        err = _plan_error(cfg)
        if err:
            raise Refused(400, err)
    if req.get("dry_run") is True:      # everything that can refuse has run: the caller may now do what must come first
        return {"key": key, "dry_run": True}
    config.save(cfg)
    _emit_settings_changed(group="general", names=key)
    if then == "apply":
        _start_apply(checked=True)
    elif then == "restart":
        _restart_kit()
    out = {"key": key, "restarts": then == "restart", "applies": then == "apply"}
    if key == SHARE_KEY and (before is True) != value:
        _start_job("local_intake_share", checked=True)
        out["jobs"] = ["local_intake_share"]
    return out


def _general_group(req: dict) -> dict:
    """Several keys of GENERAL at once: every key is checked first, then all are saved or none, with one restart and one
    apply for the whole group. A refusal names each bad key in `errors` (key -> text)."""
    values = req.get("values")
    if not isinstance(values, dict) or not values:
        raise Refused(400, "values must hold at least one setting", field="values")
    errors, checked = {}, {}
    for key, raw in values.items():
        if not isinstance(key, str) or key not in GENERAL:
            errors[str(key)[:100]] = "not a setting this page may change"
            continue
        try:
            checked[key] = GENERAL[key][0](raw)
        except ValueError as e:
            errors[key] = f"{key} {e}"
    if errors:
        raise Refused(400, "nothing was changed: " + "; ".join(errors.values()), errors=errors)
    _not_applying()
    cfg = config.load()
    share = SHARE_KEY in checked and (general_value(cfg, SHARE_KEY) is True) != checked[SHARE_KEY]
    why = _share_refusal(cfg, checked.get(SHARE_KEY))
    if why:
        errors = {SHARE_KEY: f"{SHARE_KEY} {why}"}
        raise Refused(400, f"nothing was changed: {errors[SHARE_KEY]}", errors=errors)
    if "web.lan" in checked:
        why = _lan_lockout_refusal(req, checked["web.lan"])
        if why:
            errors = {"web.lan": f"web.lan {why}"}
            raise Refused(400, f"nothing was changed: {errors['web.lan']}", errors=errors)
    for key, value in checked.items():
        parts = key.split(".")
        cur = cfg
        for part in parts[:-1]:
            if not isinstance(cur.get(part), dict):
                cur[part] = {}
            cur = cur[part]
        cur[parts[-1]] = value
    applies = any(GENERAL[k][1] == "apply" for k in checked)
    restarts = any(GENERAL[k][1] == "restart" for k in checked)
    if applies:
        err = _plan_error(cfg)
        if err:
            raise Refused(400, f"nothing was changed: {err}")
    if req.get("dry_run") is True:      # see _general: checked, nothing saved
        return {"keys": list(checked), "dry_run": True}
    config.save(cfg)
    _emit_settings_changed(group="general", names=",".join(sorted(checked)))
    if applies:
        _start_apply(checked=True)
    if restarts:
        _restart_kit()
    out = {"keys": list(checked), "restarts": restarts, "applies": applies}
    if share:
        _start_job("local_intake_share", checked=True)
        out["jobs"] = ["local_intake_share"]
    return out


def _spoolman_url(req: dict) -> dict:
    url = _text(req, "url", 300, word=True).rstrip("/")
    cfg = config.load()
    on = modules.enabled(cfg)
    if "server" not in on or "spoolman" in on:
        raise Refused(409, "this machine runs its own Spoolman: turn the Spoolman Feature off first")
    err = modules.check_setting("spoolman_url", url)
    if err:
        raise Refused(400, err, field="url")
    _not_applying()
    cfg["spoolman_url"] = url
    try:
        modules.validate(cfg)
    except modules.ModuleError as e:
        raise Refused(400, str(e)) from None
    err = _plan_error(cfg)
    if err:
        raise Refused(400, err)
    config.save(cfg)
    _emit_settings_changed(group="spoolman", names="spoolman_url")
    _start_apply(checked=True)
    return {}


_SETUP_NAME = {old: new for new, old in modules.MODE_ALIASES.items()}      # the setup names the page and the command show


def _mode(req: dict) -> dict:
    """A mode preset, as `modules set` does it (a module switched on by hand stays on, see modules.set_mode)."""
    mode = modules.canonical_mode(req.get("mode"))
    if mode not in modules.MODES:
        raise Refused(400, "setup must be one of: " + ", ".join(modules.MODE_ALIASES))
    if "server" not in modules.MODES[mode]:
        raise Refused(409, "this page is the Hub's, and that setup has none: at the Hub: "
                           f"sudo spoolwarden features setup {_SETUP_NAME[mode]} --hub ADDRESS")
    answers = _answers(req.get("settings"))
    _not_applying()
    cfg = config.load()
    notes: list[str] = []
    try:
        out = modules.set_mode(cfg, mode, say=notes.append)
        for key, value in answers.items():
            modules.set_setting(out, key, value)
        need = [k for k in modules.missing_settings(modules.enabled(out), out)
                if k not in answers and k != "station.allow"]
        if need:
            raise Refused(400, f"{mode} needs {', '.join(need)} first", needs=need)
        modules.validate(out)
    except modules.ModuleError as e:
        raise Refused(400, str(e)) from None
    if out == cfg:
        return {"changed": False, "notes": notes}
    err = _plan_error(out)
    if err:
        raise Refused(400, err)
    config.save(out)
    _emit_settings_changed(group="modules", names="mode")
    _start_apply(checked=True)
    return {"changed": True, "notes": notes, "modules": sorted(modules.enabled(out))}


def journal_units(cfg: dict) -> list[str]:
    """The services of the modules that are on: the only units `journal` reads."""
    from . import apply
    on = modules.enabled(cfg)
    units = [f for n, m in modules.MODULES.items() if n in on for u in m.units for f in apply._unit_files(u)]
    return sorted({u for u in units if u.endswith(".service") and "@" not in u})


def _journal(req: dict) -> dict:
    unit, lines = req.get("unit"), req.get("lines", 100)
    if not isinstance(unit, str) or unit not in journal_units(config.load()):
        raise Refused(400, "unit must be a service of a Feature that is on")
    if not isinstance(lines, int) or isinstance(lines, bool) or not 1 <= lines <= JOURNAL_LINES:
        raise Refused(400, f"lines must be a whole number from 1 to {JOURNAL_LINES}")
    if _no_systemd():
        return {"unit": unit, "text": "", "truncated": False}
    r = subprocess.run(["journalctl", "-u", unit, "-n", str(lines), "-o", "short-iso", "--no-pager"],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False)
    if r.returncode != 0:
        log.error("setup helper: journalctl for %s exited %s", unit, r.returncode)
        raise Refused(500, f"could not read the log; at the Hub: sudo journalctl -u {unit}")
    out = r.stdout
    cut = len(out) > JOURNAL_MAX
    if cut:
        out = out[-JOURNAL_MAX:]
        out = out[out.find(b"\n") + 1:]        # from a whole line
    return {"unit": unit, "text": out.decode("utf-8", "replace"), "truncated": cut}


def _backup_keep(req: dict) -> dict:
    days = req.get("days")
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
        raise Refused(400, "days must be a whole number from 1 to 365", field="days")
    _not_applying()
    cfg = config.load()
    cfg.setdefault("backup", {})["keep_days"] = days
    config.save(cfg)
    _emit_settings_changed(group="backup", names="keep_days")
    return {"days": days}


def _backup_password_set(req: dict) -> dict:
    from . import backup
    pw = req.get("password")
    if not isinstance(pw, str):
        raise Refused(400, f"Backup password must be at least {backup.MIN_PASSWORD_LEN} characters.",
                      field="password", code="too_short")
    try:
        backup.write_password(pw)
    except ValueError as e:
        raise Refused(400, str(e), field="password", code="too_short") from None
    _emit_settings_changed(group="backup", names="backup_password")
    return {"set": True}


def _backup_password_remove(req: dict) -> dict:
    from . import backup
    removed = backup.remove_password()
    if removed:
        _emit_settings_changed(group="backup", names="backup_password")
    return {"set": False}


def _backup_list(req: dict) -> dict:
    from . import backup
    rows = [{"name": e.name, "download": e.download, "size": e.size, "kind": e.kind, "encrypted": e.encrypted,
             "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(e.at))} for e in backup.listing()]
    return {"backups": rows, "keep_days": backup.keep_days(config.load()),
            "folder": str(backup.backups_dir()), "password_set": backup.password_set()}


def _backup_last() -> dict:
    """When the newest backup was made, and nothing else about it: no code (the folder is root only, and a backup
    holds the secrets, but a time is not one)."""
    from . import backup
    found = backup.listing()
    return {"last": time.strftime("%Y-%m-%d %H:%M", time.localtime(found[0].at)) if found else None}


def _restore_pin(req: dict) -> dict:
    from . import backup
    try:
        m, sha = backup.pin_upload()
    except backup.NeedsPassword as e:
        return {"needs_password": True, "sha256": e.sha256}
    except backup.Unfit as e:
        raise Refused(409, str(e)) from None
    except backup.BackupError as e:
        raise Refused(400, str(e)) from None
    except OSError as e:
        raise Refused(500, f"the uploaded backup cannot be kept ({type(e).__name__})") from None
    return m.summary() | {"sha256": sha, "other_host": bool(m.host) and m.host != backup.host(),
                          "replaces_data": (config.paths().etc / "config.json").exists()}


def _restore_password(req: dict) -> dict:
    from . import backup, backup_crypt
    pw = req.get("password")
    if not isinstance(pw, str) or not pw:
        raise Refused(400, backup_crypt.WRONG_MESSAGE, field="password", code="wrong_password")
    try:
        m, sha = backup.unlock_pending(pw)
    except backup_crypt.WrongPasswordOrDamaged as e:
        raise Refused(400, str(e), field="password", code="wrong_password") from None
    except backup.Unfit as e:
        raise Refused(409, str(e)) from None
    except backup.BackupError as e:
        raise Refused(400, str(e), code="bad_backup") from None
    except OSError as e:
        raise Refused(500, f"the uploaded backup cannot be read ({type(e).__name__})") from None
    return m.summary() | {"sha256": sha, "other_host": bool(m.host) and m.host != backup.host(),
                          "replaces_data": (config.paths().etc / "config.json").exists()}


def _restore_forget(req: dict) -> dict:
    from . import backup
    backup.forget_pending()
    return {}


def _backup_open(req: dict) -> dict:
    from . import backup
    name = req.get("name")
    if not isinstance(name, str):
        raise Refused(404, "no such backup")
    password = req.get("password")
    if password is not None and not isinstance(password, str):
        raise Refused(400, "password must be text")
    try:
        fd, download = backup.open_for_download(name, password)
    except backup.BackupError as e:
        raise Refused(404, str(e)) from None
    except (OSError, tarfile.TarError, zlib.error, EOFError) as e:
        raise Refused(500, f"the backup cannot be read ({type(e).__name__})") from None
    return {"download": download, "size": os.fstat(fd).st_size, "fd": fd}


def _report_open(req: dict) -> dict:
    """Open the newest report in the root-only folder for one authorized download."""
    from . import report
    fd = None
    try:
        path = report.latest()
        if path is None:
            raise Refused(404, "no Hub report has been collected yet")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("report is not a regular file")
    except OSError:
        if fd is not None:
            os.close(fd)
        raise Refused(500, "could not read the Hub report") from None
    return {"download": path.name, "size": info.st_size, "fd": fd}


def _job(req: dict) -> dict:
    name = req.get("name")
    if not isinstance(name, str) or name not in JOBS:
        raise Refused(400, "job must be one of: " + ", ".join(JOBS))
    if name == "reader_setup":
        raise Refused(400, "the Tag Reader is set up from the Flash a device tab (op reader_usb)")
    if name == "port_change":
        raise Refused(400, "change the Hub port using the port_change operation")
    _not_applying()
    if name in ("update", "rollback"):
        from . import updates
        why = updates.job_refusal(name)
        if why:
            raise Refused(409, why)
    if name == "restore":
        from . import backup
        if req.get("confirm") != "restore":
            raise Refused(400, "type restore to confirm: it replaces what is on this machine")
        try:
            backup.confirm_pending(req.get("sha256"))
        except (backup.BackupError, OSError) as e:
            raise Refused(409, str(e)) from None
    if name == "apply":
        _start_apply(checked=True)
    else:
        _start_job(name, checked=True)
    return {"name": name}


def _reader_usb(req: dict) -> dict:
    from . import reader_flash, reader_setup
    ssid, password = req.get("ssid"), req.get("pass")
    if not isinstance(ssid, str) or not isinstance(password, str):
        raise Refused(400, "the Wi-Fi name and password are needed")
    buzzer = req.get("buzzer", "high")
    if buzzer not in ("high", "low"):
        raise Refused(400, "buzzer must be high or low")
    name = req.get("name") or "printer-station"
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9 _.-]{1,64}", name):
        raise Refused(400, "the name may hold letters, digits, space . _ - (at most 64)")
    printer = req.get("printer") or ""
    try:
        if not isinstance(printer, str):
            raise reader_setup.SetupError(reader_setup.UNKNOWN_PRINTER)
        reader_setup.check_printer(printer)
    except reader_setup.SetupError as e:
        raise Refused(400, str(e), field="printer") from None
    try:
        reader_setup.secrets_h(ssid, password, "https://x/reader", "x" * 43, reader_setup.PLACEHOLDER_KEY)
    except reader_setup.SetupError as e:
        raise Refused(400, str(e)) from None
    if reader_flash.bundled_image() is None:
        raise Refused(409, "this Hub has no Tag Reader firmware bundled; update Spoolwarden")
    try:
        reader_setup.reader_base(config.load())
    except reader_setup.SetupError as e:
        raise Refused(409, str(e)) from None
    ports = [r.port for r in reader_setup.find_readers()]
    port = req.get("port")
    if port is not None and port not in ports:
        raise Refused(409, "that board is no longer plugged in; look again")
    if port is None and not ports:
        raise Refused(409, "no ESP32 board on this Hub's USB: plug the Tag Reader in with a data cable")
    if port is None and len(ports) > 1:
        raise Refused(409, "there are several ESP32 boards on this Hub's USB: pick one")
    _not_applying()
    try:
        reader_flash.write_pending({"ssid": ssid, "pass": password, "buzzer": buzzer, "port": port or ports[0],
                                    "name": name, "printer": printer})
        _start_job("reader_setup", checked=True)
    except BaseException:
        reader_flash.drop_pending()         # the Wi-Fi password is in the files: whatever failed, none stays
        raise
    return {"name": "reader_setup"}


def _pending_port_path() -> Path:
    return config.paths().etc / "pending_port"


def _write_pending_port(port: int) -> Path:
    path = _pending_port_path()
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    if path.is_symlink():
        raise Refused(400, "pending port file is a symbolic link")
    tmp = path.parent / f".pending_port.{os.getpid()}.{time.monotonic_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        os.write(fd, f"{port}\n".encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _consume_pending_port() -> int:
    path = _pending_port_path()
    if path.is_symlink():
        raise ValueError("pending port is a symbolic link")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        raw = os.read(fd, 32).decode("ascii", errors="strict").strip()
    finally:
        os.close(fd)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if not raw.isdigit():
        raise ValueError("pending port is not a number")
    port = int(raw)
    if port != 443 and not (1024 <= port <= 65535):
        raise ValueError(f"pending port out of range: {port}")
    return port


def _port_change(req: dict) -> dict:
    from . import hubport
    raw = req.get("port")
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise Refused(400, "give the port number", field="port")
    text = str(raw).strip()
    cfg = config.load()
    cur = hubport.parse_port(cfg.get("port")) or hubport.FALLBACK_PORT
    num, why = hubport.check_port(text, current=cur, allow_443=("remote" not in modules.enabled(cfg)),
                                  state=lambda _p: False)
    if num is None or (num != 443 and not (1024 <= num <= 65535)):
        raise Refused(400, why or "invalid port", field="port")
    _not_applying()
    path = _write_pending_port(num)
    try:
        _start_job("port_change", checked=True)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    _emit_settings_changed(group="general", names="port")
    return {"name": "port_change"}


def _station_pairing(req: dict) -> dict:
    from .station import server_api
    return {"state": server_api.pairing_state()}


def _check(req: dict) -> dict:
    return {}


_RO, _RW = 1, 2
_BREAK_GLASS_OPS = frozenset({
    "trust_add", "trust_enabled", "trust_revoke", "trust_revoke_all",
    "key_set", "key_remove", "passphrase_set",
    "restore_pin", "restore_password", "restore_forget",
})
# I5 (F-002 part) and I16 (F-074): setting, replacing or removing the backup password, opening a backup and the
# backup job need the setup code (or the root command line) even with an administrator's session. This list is the
# one place that choice lives.
_CODE_ALWAYS_OPS = frozenset({"backup_password_set", "backup_password_remove", "backup_open"})
_CODE_ALWAYS_JOBS = frozenset({"backup", "restore"})
# ops outside the permission map and the break-glass list that take the code (or, under multi-user login with the
# fallback off, an administrator's sealed session with it), like the break-glass ops
_CODE_OUTSIDE_MAP_OPS = frozenset({"check", "trust_list", "trust_rename"})
# ops whose own credential _access checks: the session itself (its seal, its MFA) or, for seals, the code
_SELF_OPS = frozenset({"session_unseal", "session_seals_forget", "enterprise_mfa_set", "enterprise_mfa_enrol_begin",
                       "enterprise_mfa_enrol_confirm"})
# jobs that need system.features (the map's "job" entry) rather than a permission of their own
_FEATURE_JOBS = frozenset({"apply", "check", "library_rollback", "local_intake_plan", "local_intake_remove",
                           "local_intake_share", "corrections_send", "reader_setup", "port_change"})
CONFIRM_CODE = "this change also needs the setup code (at the Hub: sudo spoolwarden setup-code)"
_SECURITY_CRITICAL_TOGGLES = frozenset({
    "multiuser_login", "setup_code_fallback", "rbac", "local_accounts",
    "ldap_sso", "saml_sso", "oidc_sso", "scim_enabled",
    "mfa_enabled", "mfa_require_admins", "mfa_require_all_local",
    "siem_forwarding", "activity_audit", "allow_legacy_device_tokens",
    "mtls_enabled", "cert_management", "acme_enabled",
})
_SECURITY_CRITICAL_SECTIONS = frozenset({
    "sessions", "password", "ldap", "saml", "oidc", "siem", "acme", "network", "devices",
})
_ENTERPRISE_OP_PERMS: dict[str, tuple[str, int]] = {
    "enterprise_get": ("enterprise.toggles", _RO),
    "enterprise_policy_set": ("enterprise.toggles", _RW),
    "enterprise_user_op": ("enterprise.users", _RW),
    "enterprise_role_op": ("enterprise.roles", _RW),
    "enterprise_secret_set": ("enterprise.sso", _RW),
    "enterprise_saml_sp_key": ("enterprise.sso", _RW),
    "enterprise_mfa_reset": ("enterprise.users", _RW),
    "enterprise_service_account_op": ("enterprise.users", _RW),
    "cert_info": ("enterprise.certs", _RO),
    "cert_renew_self": ("enterprise.certs", _RW),
    "cert_csr": ("enterprise.certs", _RW),
    "cert_upload": ("enterprise.certs", _RW),
    "cert_ca_bundle": ("enterprise.certs", _RW),
    "cert_acme_renew": ("enterprise.certs", _RW),
    "module": ("system.features", _RW),
    "apply": ("system.features", _RW),
    "mode": ("system.features", _RW),
    "job": ("system.features", _RW),
    "setting": ("system.settings", _RW),
    "general": ("system.settings", _RW),
    "general_group": ("system.settings", _RW),
    "spoolman_url": ("system.settings", _RW),
    "port_change": ("system.settings", _RW),
    "backup_keep": ("system.backups", _RW),
    "backup_list": ("system.backups", _RW),
    "backup_open": ("system.backups", _RW),
    "backup_password_set": ("system.backups", _RW),
    "backup_password_remove": ("system.backups", _RW),
    "journal": ("system.logs", _RO),
    "report_open": ("system.logs", _RO),
    "station_pairing": ("devices.stations", _RW),
    "reader_usb": ("devices.stations", _RW),
    "local_intake_token_set": ("devices.paired", _RW),
    "local_intake_token_remove": ("devices.paired", _RW),
    "session_seals_drop": ("enterprise.users", _RW),
    "enterprise_mfa_enrol_code": ("enterprise.users", _RW),
}
_JOB_PERMISSIONS: dict[str, tuple[str, int]] = {
    "backup": ("system.backups", _RW),
    "restore": ("system.backups", _RW),
    "update": ("system.updates", _RW),
    "rollback": ("system.updates", _RW),
    "report": ("system.logs", _RW),
    "remote_issue": ("system.logs", _RW),
    "station_pair": ("devices.stations", _RW),
    "local_intake_install": ("devices.paired", _RW),
    "library_update": ("spools.inventory", _RW),
}


def _resolve_target_user_optional(users_mod, req: dict) -> dict | None:
    uid = req.get("user_id")
    if isinstance(uid, str) and uid.strip():
        return users_mod.get_user(uid.strip())
    uname = req.get("username")
    if isinstance(uname, str) and uname.strip():
        return users_mod.get_by_username(uname.strip())
    return None


def _enterprise_subset_violation(op: str, req: dict, caller_role: str, rbac, users) -> str | None:
    action = req.get("action")
    if op == "enterprise_user_op":
        if action == "create":
            target_role = req.get("role") or "viewer"
            if not isinstance(target_role, str) or not rbac.is_subset_of(target_role, caller_role):
                return "cannot create user with role exceeding caller permissions"
            if rbac.is_admin_role(target_role) and caller_role != "administrator":
                return "only an administrator may assign an administrator-class role"
        elif action in ("update", "delete", "set_password"):
            target = _resolve_target_user_optional(users, req)
            if target is not None and not rbac.is_subset_of(target.get("role") or "", caller_role):
                return "cannot manage user whose role exceeds caller permissions"
            if target is not None and caller_role != "administrator" and rbac.is_admin_role(target.get("role") or ""):
                return "only an administrator may manage an administrator-class account"
            if action == "update" and req.get("role") is not None:
                new_role = req.get("role")
                if not isinstance(new_role, str) or not rbac.is_subset_of(new_role, caller_role):
                    return "cannot assign role exceeding caller permissions"
                if rbac.is_admin_role(new_role) and caller_role != "administrator":
                    return "only an administrator may assign an administrator-class role"
    elif op in ("enterprise_mfa_reset", "enterprise_mfa_enrol_code"):
        target = _resolve_target_user_optional(users, req)
        if target is not None and not rbac.is_subset_of(target.get("role") or "", caller_role):
            return "cannot reset MFA for user whose role exceeds caller permissions"
        if target is not None and caller_role != "administrator" and rbac.is_admin_role(target.get("role") or ""):
            return "only an administrator may manage an administrator-class account"
    elif op == "enterprise_service_account_op":
        if action == "create":
            target_role = req.get("role") or "viewer"
            if not isinstance(target_role, str) or not target_role.strip() or not rbac.is_subset_of(target_role.strip(), caller_role):
                return "cannot create service account with role exceeding caller permissions"
            if caller_role != "administrator" and rbac.is_admin_role(target_role.strip()):
                return "only an administrator may give a service account an administrator-class role"
        elif action == "revoke":
            sa_id = req.get("sa_id")
            if isinstance(sa_id, str) and sa_id.strip():
                from .enterprise import service_accounts
                sa = next(
                    (item for item in service_accounts.list_service_accounts() if item.get("id") == sa_id.strip()),
                    None,
                )
                if sa is not None and not rbac.is_subset_of(sa.get("role") or "", caller_role):
                    return "cannot revoke service account whose role exceeds caller permissions"
    elif op == "enterprise_role_op":
        raw_id = req.get("id") if req.get("id") is not None else req.get("role_id")
        role_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if action == "delete" and role_id:
            if rbac.get_role(role_id) is not None and not rbac.is_subset_of(role_id, caller_role):
                return "cannot delete role exceeding caller permissions"
            if rbac.get_role(role_id) is not None and caller_role != "administrator" and rbac.is_admin_role(role_id):
                return "only an administrator may delete an administrator-class role"
        elif action == "create":
            sections = req.get("sections")
            functions = req.get("functions") if req.get("functions") is not None else req.get("overrides")
            if (sections is None or isinstance(sections, dict)) and (functions is None or isinstance(functions, dict)):
                try:
                    sec_levels = rbac._normalize_sections(sections)
                    fn_overrides = rbac._normalize_functions(functions)
                except rbac.RoleError as e:
                    raise Refused(400, str(e)) from e
                cand_perms = {
                    fn: fn_overrides.get(fn, sec_levels.get(sec, rbac.NA))
                    for sec, fns in rbac.SECTIONS.items()
                    for fn in fns
                }
                if not rbac.is_subset_of(cand_perms, caller_role):
                    return "cannot create role with permissions exceeding caller permissions"
                if caller_role != "administrator" and rbac.is_admin_permissions(cand_perms):
                    return "only an administrator may create an administrator-class role"
        elif action == "update" and role_id:
            existing = rbac.get_role(role_id)
            if existing is not None:
                if not rbac.is_subset_of(role_id, caller_role):
                    return "cannot modify role exceeding caller permissions"
                if caller_role != "administrator" and rbac.is_admin_role(role_id):
                    return "only an administrator may change an administrator-class role"
                sections = req.get("sections")
                functions = req.get("functions") if "functions" in req else req.get("overrides")
                if (sections is None or isinstance(sections, dict)) and (functions is None or isinstance(functions, dict)):
                    try:
                        merged_sec = dict(existing.get("sections", {}))
                        if sections is not None:
                            for sec, lvl in sections.items():
                                if sec not in rbac.SECTIONS:
                                    raise rbac.RoleError(f"Unknown section: {sec!r}")
                                merged_sec[sec] = rbac._coerce_level(lvl)
                        merged_fn = (
                            rbac._normalize_functions(functions)
                            if functions is not None
                            else dict(existing.get("functions", {}))
                        )
                    except rbac.RoleError as e:
                        raise Refused(400, str(e)) from e
                    cand_perms = {
                        fn: merged_fn.get(fn, merged_sec.get(sec, rbac.NA))
                        for sec, fns in rbac.SECTIONS.items()
                        for fn in fns
                    }
                    if not rbac.is_subset_of(cand_perms, caller_role):
                        return "cannot update role with permissions exceeding caller permissions"
                    if caller_role != "administrator" and rbac.is_admin_permissions(cand_perms):
                        return "only an administrator may make a role administrator-class"
    return None


def _enterprise_requires_admin(op: str, req: dict, policy_mod) -> bool:
    if op in (
        "enterprise_secret_set",
        "enterprise_saml_sp_key",
        "cert_upload",
        "cert_ca_bundle",
        "cert_renew_self",
        "cert_csr",
        "cert_acme_renew",
    ):
        return True
    if op != "enterprise_policy_set":
        return False
    pol_arg = req.get("policy") if isinstance(req.get("policy"), dict) else {}
    if any(
        (k in req and req[k] is not None) or (k in pol_arg and pol_arg[k] is not None)
        for k in _SECURITY_CRITICAL_SECTIONS
    ):
        return True
    toggles_upd: dict = {}
    if isinstance(pol_arg.get("toggles"), dict):
        toggles_upd.update(pol_arg["toggles"])
    if isinstance(req.get("toggles"), dict):
        toggles_upd.update(req["toggles"])
    if not toggles_upd:
        return False
    cur_toggles = policy_mod.load_policy().get("toggles") or {}
    return any(
        k in _SECURITY_CRITICAL_TOGGLES
        and (
            v != bool(cur_toggles.get(k))
            or (k == "rbac" and v is False)
            or (k == "setup_code_fallback" and v is True)
        )
        for k, v in toggles_upd.items()
    )


def _root_user(user_id) -> dict | None:
    """A local account as root wrote it (etc/enterprise/users.xml), never the kit server's own users file."""
    from .enterprise import users
    if not isinstance(user_id, str) or not user_id:
        return None
    return next((u for u in users._read_users_file(users._users_path()) if u.get("id") == user_id), None)


def _pw_stamp(root_u: dict | None) -> str:
    """What a seal remembers of the account's password: any new password (a new salt) changes it."""
    import hashlib
    if not root_u:
        return ""
    raw = f"{root_u.get('password_hash') or ''}|{root_u.get('password_changed_at') or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sealed_root_user(tok: str, sess: dict) -> dict | None:
    """The root-written account behind `tok` when this helper sealed it for that account and the account's password
    has not changed since (F-002); None otherwise."""
    from .enterprise import sessions
    seal = sessions.use_seal(tok)          # the helper's own idle and absolute time, renewed by this use
    if seal is None or seal.get("user_id") != sess.get("user_id"):
        return None
    if not seal.get("session_id") or seal.get("session_id") != sess.get("id"):
        return None             # the record the seal was made for is gone (revoked), whatever stands in its place
    root_u = _root_user(sess["user_id"])
    if root_u is None or not hmac.compare_digest(_pw_stamp(root_u), str(seal.get("pw_stamp") or "")):
        return None
    return root_u


def _admin_session(tok) -> bool:
    """A live enterprise session of an active administrator that this helper sealed: what the code must come with
    when the fallback is off. An unsealed record proves nothing here: the service user can write it, and the account
    behind it (F-084)."""
    from .enterprise import rbac, sessions
    if not isinstance(tok, str) or not tok.strip():
        return False
    sess = sessions.validate_session(tok.strip(), touch=False)
    if sess is None or sess.get("must_change_password") or sess.get("mfa_enroll_required"):
        return False
    u = _sealed_root_user(tok.strip(), sess)
    if u is None or u.get("active") is not True or u.get("must_change_password"):
        return False
    role = str(u.get("role") or "")
    if not (role == "administrator" or rbac.is_admin_role(role)):
        return False
    _CALLER.update(user_id=str(u.get("id") or ""), username=str(u.get("username") or ""), role=role,
                   session_id=str(sess.get("id") or ""), sealed=True)
    return True


# The caller as _access resolved it from root-held state (the seal, root's account record), for the handlers:
# caller-bound fields (an owner, the session a password change keeps) come from here, never from the request (F-090).
_CALLER: dict = {}


# The helper unit may not write the service user's state folder (ProtectSystem=strict), so the security events it
# raises go back in its reply ("events") for the kit server to store and forward (store_reply_events), and each is
# also a journal line of this root unit, which the kit server cannot remove (F-006, I4). Every event raised while it
# answers a request takes that way (`handle` gives this process an event_sink.ReplySink, F-072); the kit server takes
# the security kinds (event_kinds.SECURITY_KINDS: settings changes too), and logs any other.
REPLY_EVENT_KINDS = frozenset({"auth.setup_code_used", "cert.changed", "check.failed"})
_REPLY_EVENTS: list[dict] = []


def _reply_kinds() -> frozenset:
    from . import event_kinds
    return REPLY_EVENT_KINDS | event_kinds.SECURITY_KINDS


# its own level, so no log_level setting filters these lines out of the journal (the Hub's handler has none)
_SECURITY_LOG = logging.getLogger("filament_kit.setup_helper.security")
_SECURITY_LOG.setLevel(logging.INFO)


def _reply_event(kind: str, subject: dict, data: dict, actor: dict) -> None:
    clean = {k: str(v) for k, v in data.items() if v is not None}
    _SECURITY_LOG.warning("setup helper: event %s %s", kind, " ".join(f"{k}={v}" for k, v in sorted(clean.items())))
    _REPLY_EVENTS.append({"kind": kind, "subject": subject, "data": clean, "actor": actor})


def store_reply_events(reply) -> int:
    """Kit server side: store (and so forward) the security events a helper reply carries (_reply_kinds), once: they
    are taken out of the reply. Anything else is logged, never stored."""
    from . import event_sink
    n = 0
    kinds = _reply_kinds()
    for ev in (reply.pop("events", None) if isinstance(reply, dict) else None) or ():
        if not isinstance(ev, dict) or ev.get("kind") not in kinds:
            log.warning("setup helper reply: event %r not taken (not a security kind)",
                        str(ev.get("kind"))[:64] if isinstance(ev, dict) else type(ev).__name__)
            continue
        subject = ev.get("subject") if isinstance(ev.get("subject"), dict) else {"type": "hub", "id": ""}
        data = {str(k): str(v) for k, v in (ev.get("data") or {}).items()} if isinstance(ev.get("data"), dict) else {}
        actor = ev.get("actor") if isinstance(ev.get("actor"), dict) else {"type": "page"}
        event_sink.emit(ev["kind"], subject, data, actor=actor)
        n += 1
    return n


def _emit_code_used(op, req: dict, reason: str) -> None:
    """Every time the setup code stands in for (or confirms) an enterprise login: an audit event, severity bad (I4)."""
    _reply_event("auth.setup_code_used", {"type": "hub", "id": "setup_code"},
                 {"op": str(op), "ip": req["client"] if isinstance(req.get("client"), str) else "?", "reason": reason},
                 {"type": "page"})


def _code_only_limits(op, req: dict) -> None:
    """The setup code alone never gets around a local account's second factor (the owner's MFA rule, limit 2): it
    sets no authenticator, and it neither resets the second factor nor sets the password of an account that has one."""
    from .enterprise import users
    if op == "enterprise_mfa_set":
        raise Refused(401, "enterprise session required")
    if op in ("enterprise_mfa_enrol_begin", "enterprise_mfa_enrol_confirm", "enterprise_mfa_enrol_code"):
        raise Refused(401, "enterprise session required")
    if op == "enterprise_mfa_reset" or (op == "enterprise_user_op" and req.get("action") == "set_password"):
        target = _resolve_target_user_optional(users, req)
        # "has a second factor" from root-held state only (A4): root's account marker or root's own factor store,
        # never the kit's merged view
        if target is not None and _root_has_factor(target.get("id")):
            raise Refused(403, "the setup code cannot reset the second factor or the password of an account that "
                               "has one; sign in as an administrator, or at the Hub: sudo spoolwarden enterprise "
                               "reset-mfa / reset-password")


def _access(req: dict) -> None:
    """Enterprise session, or the code, or a trusted computer's token in its place. A token that doesn't work counts
    against no lockout: 256 random bits are out of a guesser's reach, and a revoked browser's owner shouldn't be
    locked out for it.

    Under multi-user login a session counts here only when this helper sealed it (sessions.sealed_session_user: the
    helper checked that local account's password, and its second factor when it has one, I15). Any other valid
    session (SSO, the kit API) is no login here once the fallback is off, code or not (F-084); while the fallback is
    effective it needs the code as well. The code alone stands in for a login only while
    policy.setup_code_fallback_effective allows it (I4). `req` is the normalised request (normalise); the caller it
    resolves is left in _CALLER for the handlers."""
    op = req.get("op")
    code = req.get("code")
    ent_tok = req.get("enterprise_session")
    if op not in _BREAK_GLASS_OPS | _CODE_OUTSIDE_MAP_OPS | _SELF_OPS | set(_ENTERPRISE_OP_PERMS):
        raise Refused(500, "this operation has no access rule")      # a new op must be classified first (P6)
    if op == "job" and req.get("name") not in _FEATURE_JOBS | set(_JOB_PERMISSIONS):
        raise Refused(400, "no such job")
    ent_on = "enterprise" in modules.enabled(config.load())
    multiuser = False
    toggles: dict = {}
    if ent_on:
        from .enterprise import policy
        toggles = policy.get_toggles()
        multiuser = bool(toggles.get("multiuser_login"))
        if multiuser and isinstance(code, str) and code.startswith(trusted.PREFIX):
            raise Refused(401, "a trusted computer does not stand in for a login under multi-user login: sign in",
                          trust_gone=True)
    confirmed = False
    if op == "session_unseal":
        # the kit server's sign-out: only the holder of the token drops its seal, and dropping one gives nothing
        tok = req.get("token")
        if isinstance(tok, str) and tok.strip() and isinstance(ent_tok, str) and hmac.compare_digest(tok, ent_tok):
            return
        raise Refused(403, "only the session itself may drop its seal")
    if op == "session_seals_forget":
        # F-113: a seal goes with its own session's token; any other seal, or every seal, with the code (or at the
        # root command line)
        from .enterprise import sessions
        ids = req.get("session_ids") or []
        if req.get("all") is not True and isinstance(ent_tok, str) and ent_tok.strip() and ids:
            seal = sessions.sealed_session(ent_tok.strip())
            if seal is not None and seal.get("session_id") and set(ids) == {seal.get("session_id")}:
                return
        if not isinstance(code, str) or not code.strip() or code.startswith(trusted.PREFIX):
            raise Refused(403, "dropping another session's seal needs the setup code", field="code")
        _check_code(code, req.get("client"))
        if multiuser:
            _emit_code_used(op, req, "code_only")
        return
    if op in ("enterprise_mfa_set", "enterprise_mfa_enrol_begin", "enterprise_mfa_enrol_confirm"):
        from .enterprise import sessions, users
        # self-service: the account's own live session (the handler checks it is the account's); enrolment through
        # the helper takes it with or without multi-user login, and never the code alone
        if multiuser or op != "enterprise_mfa_set":
            if isinstance(ent_tok, str) and ent_tok.strip():
                sess = sessions.validate_session(ent_tok.strip(), touch=False)
                if sess is not None:
                    u = users.get_user(sess["user_id"])
                    if u is not None and u.get("active") is True:
                        return
            raise Refused(401, "enterprise session required")
    elif op not in _BREAK_GLASS_OPS and op in _ENTERPRISE_OP_PERMS and multiuser:
        from .enterprise import policy, rbac, sessions, users
        rbac_on = bool(toggles.get("rbac"))
        fallback_allowed = policy.setup_code_fallback_effective(toggles)
        # F-113: dropping every seal needs the code (or the root command line), whatever session comes with it
        code_always = (op in _CODE_ALWAYS_OPS or (op == "job" and req.get("name") in _CODE_ALWAYS_JOBS)
                       or (op == "session_seals_drop" and req.get("all") is True))
        if isinstance(ent_tok, str) and ent_tok.strip():
            tok = ent_tok.strip()
            sess = sessions.validate_session(tok, touch=False)
            if sess is not None:
                root_u = _sealed_root_user(tok, sess)
                u = root_u if root_u is not None else users.get_user(sess["user_id"])
                if (
                    u is not None
                    and u.get("active") is True
                    and not u.get("must_change_password")
                    and not sess.get("must_change_password")
                    and not sess.get("mfa_enroll_required")
                ):
                    denied = None
                    if not rbac_on:
                        if not (
                            (sess.get("role") or "").strip().lower() == "administrator"
                            and (u.get("role") or "").strip().lower() == "administrator"
                        ):
                            denied = "administrator role required"
                    else:
                        fn_key, need_level = (
                            _JOB_PERMISSIONS.get(req.get("name"), _ENTERPRISE_OP_PERMS["job"])
                            if op == "job"
                            else _ENTERPRISE_OP_PERMS[op]
                        )
                        if not rbac.allows(u["role"], fn_key, need_level):
                            denied = f"role {u['role']!r} is not permitted to perform {op}"
                        elif _enterprise_requires_admin(op, req, policy) and (u.get("role") or "").strip().lower() != "administrator":
                            denied = "administrator role required for security-critical policy or secret changes"
                        elif op in (
                            "enterprise_user_op",
                            "enterprise_mfa_reset",
                            "enterprise_role_op",
                            "enterprise_service_account_op",
                        ):
                            denied = _enterprise_subset_violation(op, req, u["role"], rbac, users)
                    if denied is None:
                        # the session id only from the seal (root-held), never from the kit's record (F-090)
                        _CALLER.update(user_id=str(u.get("id") or sess.get("user_id") or ""),
                                       username=str(u.get("username") or ""), role=str(u.get("role") or ""),
                                       session_id=str(sess.get("id") or "") if root_u is not None else "",
                                       sealed=root_u is not None)
                        if root_u is not None and not code_always:
                            return
                        if root_u is None and not fallback_allowed:
                            # F-084: with the fallback off the code does not make an unsealed record a login
                            _CALLER.clear()
                            raise Refused(401, "this sign-in was not confirmed by the Hub: sign in again on this page")
                        # a sealed session with an op that always needs it, or (fallback on) an unsealed one: the code
                        if not isinstance(code, str) or not code.strip():
                            raise Refused(403, CONFIRM_CODE, field="code")
                        _check_code(code, req.get("client"))
                        _emit_code_used(op, req, "confirm" if root_u is not None else "unsealed_session")
                        return
                    if not code or not fallback_allowed:
                        raise Refused(403, denied)
        if not fallback_allowed:
            raise Refused(401, "enterprise session required")
    elif multiuser:
        # break-glass ops and the ones outside the map: with the fallback off the code alone is no login; it must
        # come with an administrator's session (or the root command line does it)
        from .enterprise import policy
        if not policy.setup_code_fallback_effective(toggles):
            if not _admin_session(ent_tok):
                raise Refused(401, "enterprise session required")
            confirmed = True
    if isinstance(code, str) and code.startswith(trusted.PREFIX):
        if op == "enterprise_mfa_set":
            raise Refused(403, "trusted browser token cannot be used to update MFA")
        d = trusted.use(code[len(trusted.PREFIX):], req["client"] if isinstance(req.get("client"), str) else "?")
        if d is None:
            raise Refused(403, TRUST_GONE, trust_gone=True)
        req["device"] = d["id"]
    else:
        _check_code(code, req.get("client"))
    if ent_on:
        if not confirmed:
            _code_only_limits(op, req)
        if multiuser:
            _emit_code_used(op, req, "confirm" if confirmed else "code_only")


def _trust_status(req: dict) -> dict:
    return trusted.status(req.get("token"))


def _trust_add(req: dict) -> dict:
    if str(req.get("code")).startswith(trusted.PREFIX):
        raise Refused(403, "type the setup code to trust another browser")
    got = trusted.add(_text(req, "name", trusted.MAX_NAME * 4), req["client"] if isinstance(req.get("client"), str) else "?")
    if got is None:
        raise Refused(409, TRUST_OFF)
    return {"id": got[0], "token": got[1]}


def _trust_list(req: dict) -> dict:
    return {"enabled": trusted.enabled(), "devices": trusted.listing(), "this": req.get("device")}


def _trust_id(req: dict) -> str:
    did = req.get("id")
    if not isinstance(did, str) or not trusted.ID.fullmatch(did):
        raise Refused(404, "no such trusted computer")
    return did


def _trust_rename(req: dict) -> dict:
    if not trusted.rename(_trust_id(req), _text(req, "name", trusted.MAX_NAME * 4)):
        raise Refused(404, "no such trusted computer")
    return {}


def _trust_revoke(req: dict) -> dict:
    did = _trust_id(req)
    if not trusted.revoke(did):
        raise Refused(404, "no such trusted computer")
    return {"self": did == req.get("device")}


def _trust_revoke_all(req: dict) -> dict:
    return {"count": trusted.revoke_all()}


def _trust_enabled(req: dict) -> dict:
    if not isinstance(req.get("enabled"), bool):
        raise Refused(400, "enabled must be true or false")
    forgotten = trusted.set_enabled(req["enabled"])
    _emit_settings_changed(group="trusted", names="enabled")
    return {"forgotten": forgotten}


def _apply(req: dict) -> dict:
    _not_applying()
    _start_apply(checked=True)
    return {}


def _strip_hash(user: dict) -> dict:
    return {k: v for k, v in user.items() if k != "password_hash"} if isinstance(user, dict) else user


def _emit_enterprise_event(kind: str, **data: str) -> None:
    """Through the event sink (the store when this process has no sink), so the audit rules apply and the Hub forwards
    it to the SIEM."""
    from . import event_sink
    actor = event_sink.current_actor_or("page")
    event_sink.emit_stored(kind, "hub", {k: v for k, v in data.items() if v is not None}, actor=actor)


def _enterprise_get(req: dict) -> dict:
    """Users and sessions only for a caller whose role reads them (enterprise.users, which also covers the sessions
    page), not for every role that reads the toggles (F-092)."""
    from .enterprise import certs, policy, rbac, sessions, users
    try:
        cert = certs.cert_info()
    except certs.CertError:
        cert = None
    pol = policy.load_policy()
    role = _CALLER.get("role")
    people = not (role and (pol.get("toggles") or {}).get("rbac")) or rbac.allows(role, "enterprise.users", _RO)
    return {
        "policy": pol,
        "users": [_strip_hash(u) for u in users.list_users()] if people else [],
        "roles": rbac.list_roles(),
        "sessions": sessions.list_sessions() if people else [],
        "cert_info": cert,
    }


def _egress_inputs(pol: dict) -> tuple:
    """What the kit service's egress drop-in is made from (apply.enterprise_egress_text): the toggles, the endpoint
    hosts and the egress proxy. No name lookups: this helper has no network."""
    from . import apply
    from .enterprise import egress
    toggles = pol.get("toggles") or {}
    return (tuple(bool(toggles.get(k)) for k in apply._ENTERPRISE_EGRESS_TOGGLES), tuple(egress.endpoints(pol)),
            str((pol.get("network") or {}).get("egress_proxy") or ""))


def _apply_for_egress(before: dict, after: dict) -> None:
    """A saved change to what the egress drop-in is made from starts the apply job, which rewrites the drop-in and
    restarts the kit service (this helper cannot write unit files). An apply already running is logged, not refused:
    the policy is saved, and the next apply writes the drop-in."""
    if _egress_inputs(before) == _egress_inputs(after):
        return
    try:
        with _job_lock():
            _start_apply()
    except Refused as e:
        log.warning("setup: enterprise egress changed; the apply did not start (%s)", e.message)


def _enterprise_policy_set(req: dict) -> dict:
    from .enterprise import policy, siem, users
    try:                                # the one merge the page also uses to see what the change turns off
        updates = siem.policy_updates(req)
    except siem.SectionError as e:
        raise Refused(400, str(e), field=e.section) from None
    if not updates:
        raise Refused(400, "at least one policy section is required", field="policy")
    demo.stop()
    cur = policy.load_policy()
    mtls_before = bool((cur.get("toggles") or {}).get("mtls_enabled"))
    new_pol = siem.merged_policy(cur, updates)
    fresh_bind_pw = _ldap_fresh_bind_password(req, cur, new_pol)
    try:
        siem.check_target(new_pol.get("siem") or {})
        policy.validate_policy_change(new_pol, users.list_users())
        saved = policy.save_policy(new_pol)
    except (policy.PolicyError, ValueError) as e:
        _emit_enterprise_event("enterprise.policy_changed", setting=",".join(sorted(updates)), state="refused",
                               changes=str(e)[:300])            # an attempted change is recorded too
        raise Refused(400, str(e)) from e
    if fresh_bind_pw:
        users.set_secret("ldap_bind_pw", fresh_bind_pw)
    if bool((saved.get("toggles") or {}).get("mtls_enabled")) != mtls_before:
        _restart_kit()
    _apply_for_egress(cur, saved)
    _emit_enterprise_event("enterprise.policy_changed", setting=",".join(sorted(updates)), state="saved",
                           changes=siem.policy_changes(cur, saved) or None)
    return {"policy": saved}


def _ldap_fresh_bind_password(req: dict, cur: dict, new_pol: dict) -> str:
    """F-071 at the root boundary: a change that re-targets LDAP (url, TLS settings, StartTLS, bind DN; read from the
    merged policy, `ldap_auth.retargets`) while a bind password is stored needs a fresh one in `ldap_bind_password`,
    whoever sends it. Returns the fresh password to store with the change ("" when none is given)."""
    from .enterprise import ldap_auth, users
    fresh = req.get("ldap_bind_password")
    if fresh is not None and (not isinstance(fresh, str) or not fresh or len(fresh) > 512):
        raise Refused(400, "ldap_bind_password must be a non-empty string", field="ldap_bind_password")
    new_ldap = new_pol.get("ldap") or {}
    changes = {k: new_ldap.get(k) for k in ldap_auth.TARGET_FIELDS}
    if not fresh and ldap_auth.retargets(cur.get("ldap") or {}, changes) and users.get_secret("ldap_bind_pw"):
        _emit_enterprise_event("enterprise.policy_changed", setting="ldap", state="refused",
                               changes="LDAP re-target without a fresh bind password")
        raise Refused(400, "ldap_bind_password is required when changing the LDAP server URL, TLS settings or bind DN",
                      field="ldap_bind_password")
    return fresh or ""


def _resolve_enterprise_user_id(users_mod, req: dict) -> str:
    uid = req.get("user_id")
    if isinstance(uid, str) and uid.strip():
        return uid.strip()
    uname = req.get("username")
    if isinstance(uname, str) and uname.strip():
        found = users_mod.get_by_username(uname.strip())
        if found is None:
            raise Refused(404, f"user {uname.strip()!r} not found", field="username")
        return found["id"]
    raise Refused(400, "user_id or username is required", field="user_id")


def _enterprise_user_op(req: dict) -> dict:
    from .enterprise import policy, users
    action = _text(req, "action", 32, word=True)
    if action not in ("list", "create", "update", "delete", "set_password"):
        raise Refused(400, f"unknown user action {action!r}", field="action")
    if action == "list":
        return {"users": [_strip_hash(u) for u in users.list_users()]}
    demo.stop()
    try:
        if action == "create":
            username = _text(req, "username", 128, word=True)
            pw = req.get("password")
            if pw is not None and not isinstance(pw, str):
                raise Refused(400, "password must be a string", field="password")
            source = req.get("source") or "local"
            external_id = req.get("external_id") or ""
            if external_id and source in ("saml", "oidc"):
                # X-e-R1: a federated id is stored only as the one qualifying function makes it (issuer|subject);
                # only a bare id is qualified (users' own bare-id check), so an id already qualified stays as it is
                issuer = users.configured_issuer(source)
                if not issuer:
                    raise Refused(400, f"no {source} issuer is configured for external_id", field="external_id")
                if users._has_bare_federated([{"source": source, "external_id": external_id}], {source: issuer}):
                    external_id = users.federated_external_id(issuer, external_id)
            active = req.get("active") if "active" in req else req.get("enabled")
            # F-121: an account asked for as disabled is made disabled, in the same one write
            res = users.create_user(
                username,
                req.get("role") or "viewer",
                password=pw,
                display_name=req.get("display_name") or "",
                email=req.get("email") or "",
                source=source,
                external_id=external_id,
                must_change_password=req.get("must_change_password") is True,
                active=active is not False,
            )
            return {"user": _strip_hash(res)}
        uid = _resolve_enterprise_user_id(users, req)
        if action == "update":
            active = req.get("active") if "active" in req else req.get("enabled")
            res = users.update_user(
                uid,
                role=req.get("role"),
                display_name=req.get("display_name"),
                email=req.get("email"),
                active=active,
                must_change_password=req.get("must_change_password"),
            )
            if active is False:
                _clear_user_seals(uid)
            return {"user": _strip_hash(res)}
        if action == "delete":
            users.delete_user(uid)
            _clear_user_seals(uid)
            return {}
        pw = req.get("password")
        if not isinstance(pw, str) or not pw:
            raise Refused(400, "password is required", field="password")
        # F-090: only the caller's own session (as _access resolved it) may be kept
        keep_session_id = _caller_session_or_none(req.get("keep_session_id"))
        min_len = int(policy.load_policy()["password"].get("min_length", 12))
        users.set_password(uid, pw, min_length=min_len, keep_session_id=keep_session_id)
        _clear_user_seals(uid)
        return {}
    except (users.UserError, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e


def _enterprise_role_op(req: dict) -> dict:
    from .enterprise import rbac, users
    action = _text(req, "action", 32, word=True)
    if action not in ("list", "create", "update", "delete"):
        raise Refused(400, f"unknown role action {action!r}", field="action")
    if action == "list":
        return {"roles": rbac.list_roles()}
    raw_id = req.get("id") if req.get("id") is not None else req.get("role_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise Refused(400, "role id is required", field="id")
    role_id = raw_id.strip()
    demo.stop()
    try:
        if action == "create":
            name = req.get("name")
            if name is not None and not isinstance(name, str):
                raise Refused(400, "name must be a string", field="name")
            sections = req.get("sections")
            if sections is not None and not isinstance(sections, dict):
                raise Refused(400, "sections must be an object", field="sections")
            functions = req.get("functions") if req.get("functions") is not None else req.get("overrides")
            if functions is not None and not isinstance(functions, dict):
                raise Refused(400, "functions must be an object", field="functions")
            res = rbac.create_role(role_id, name or role_id, sections=sections, functions=functions)
            return {"role": res}
        if action == "update":
            sections = req.get("sections")
            if sections is not None and not isinstance(sections, dict):
                raise Refused(400, "sections must be an object", field="sections")
            functions = req.get("functions") if "functions" in req else req.get("overrides")
            if functions is not None and not isinstance(functions, dict):
                raise Refused(400, "functions must be an object", field="functions")
            res = rbac.update_role(role_id, name=req.get("name"), sections=sections, functions=functions)
            return {"role": res}
        rbac.delete_role(role_id, in_use_roles=_roles_in_use(users))
        return {}
    except (rbac.RoleError, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e


def _caller_session_or_none(asked) -> str | None:
    """The session id a password change may keep: the caller's own, as _access resolved it, or none (F-090)."""
    own = _CALLER.get("session_id")
    return asked if isinstance(asked, str) and asked and own and hmac.compare_digest(asked, own) else None


def _roles_in_use(users) -> set[str]:
    """Every place a role id is given out (F-091): users, service accounts, the device roles of the policy and the
    SSO group maps, group rules and default roles. A role made later with a deleted id would hand them its rights."""
    from .enterprise import policy, service_accounts
    used = {str(u["role"]) for u in users.list_users() if u.get("role")}
    used |= {str(a["role"]) for a in service_accounts.list_service_accounts() if a.get("role")}
    pol = policy.load_policy()
    used |= {str(v) for v in (pol.get("devices") or {}).values() if v}
    for section in ("ldap", "saml", "oidc"):
        cfg = pol.get(section) or {}
        used |= {str(v) for v in (cfg.get("group_map") or {}).values() if v}
        used |= {str(r.get("role")) for r in (cfg.get("group_rules") or []) if isinstance(r, dict) and r.get("role")}
        if cfg.get("default_role"):
            used.add(str(cfg["default_role"]))
    return used


_ENTERPRISE_SECRETS = frozenset({
    "ldap_bind_pw",
    "saml_sp_key",
    "saml_sp_cert",
    "ca_bundle",
    "siem_webhook_secret",
    "oidc_client_secret",
    "scim_token",
    "acme_account_key",
})


def _enterprise_mfa_reset(req: dict) -> dict:
    from .enterprise import sessions, users
    uid = _resolve_enterprise_user_id(users, req)
    demo.stop()
    try:
        user = users.set_user_mfa(uid, False, "", [], 0)
    except (users.UserError, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e
    _root_mfa_clear(uid)
    try:
        sessions.revoke_user_sessions(uid)
    except OSError:
        pass
    _clear_user_seals(uid)
    return {"user": _strip_hash(user)}


def _root_mfa_clear(uid: str) -> None:
    from .enterprise import root_mfa
    try:
        root_mfa.clear(uid)
    except (OSError, root_mfa.RootMfaError):
        log.warning("setup helper: could not clear root's copy of a reset second factor")
        raise


def _enterprise_service_account_op(req: dict) -> dict:
    from .enterprise import service_accounts
    action = _text(req, "action", 32, word=True)
    if action not in ("list", "create", "revoke"):
        raise Refused(400, f"unknown service account action {action!r}", field="action")
    if action == "list":
        return {"service_accounts": service_accounts.list_service_accounts()}
    demo.stop()
    try:
        if action == "create":
            name = _text(req, "name", 128)
            role = req.get("role") or "viewer"
            if not isinstance(role, str) or not role.strip():
                raise Refused(400, "role must be a string", field="role")
            raw_exp = req.get("expires_in_days") if req.get("expires_in_days") is not None else req.get("expires_days")
            if raw_exp is None:
                expires_in_days = 90
            elif isinstance(raw_exp, bool) or not isinstance(raw_exp, int) or raw_exp < 1:
                raise Refused(400, "expires_in_days must be a positive integer", field="expires_in_days")
            else:
                expires_in_days = raw_exp
            raw_cidrs = req.get("allowed_cidrs") if req.get("allowed_cidrs") is not None else req.get("cidr_allowlist")
            if raw_cidrs is not None and not isinstance(raw_cidrs, (list, tuple)):
                raise Refused(400, "allowed_cidrs must be a list", field="allowed_cidrs")
            # F-090: the owner is the caller _access resolved, never a name in the request; under multi-user login
            # an account nobody owns (made with the code alone) is refused, as it would outlive every leaver
            owner_id, created_by = _CALLER.get("user_id") or "", _CALLER.get("username") or ""
            if not owner_id and _multiuser_on():
                raise Refused(400, "a service account needs an owner: sign in to make one", field="owner_id")
            raw_token, pub = service_accounts.create_service_account(
                name,
                role.strip(),
                expires_in_days=expires_in_days,
                allowed_cidrs=list(raw_cidrs) if raw_cidrs is not None else None,
                created_by=created_by,
                owner_id=owner_id,
            )
            return {"token": raw_token, "service_account": pub}
        sa_id = _text(req, "sa_id", 128, word=True)
        revoked = service_accounts.revoke_service_account(sa_id)
        if not revoked:
            raise Refused(404, f"service account {sa_id!r} not found", field="sa_id")
        return {"revoked": True}
    except Refused:
        raise
    except (service_accounts.ServiceAccountError, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e


def _multiuser_on() -> bool:
    if "enterprise" not in modules.enabled(config.load()):
        return False
    from .enterprise import policy
    return bool(policy.get_toggles().get("multiuser_login"))


# Secrets that have their own op, with the rules of that op (the CA bundle clears a stored LDAP bind password, F-071;
# the SAML SP pair and the ACME account key are made by the helper itself): the generic op never writes them.
_DEDICATED_SECRET_OPS = {"ca_bundle": "cert_ca_bundle", "saml_sp_key": "enterprise_saml_sp_key",
                         "saml_sp_cert": "enterprise_saml_sp_key", "acme_account_key": "cert_acme_renew"}


def _enterprise_secret_set(req: dict) -> dict:
    """Secrets that are not certificate material (the schema refuses those, F-088); deleted only on delete: true."""
    from .enterprise import users
    name = _text(req, "name", 64, word=True)
    if name not in _ENTERPRISE_SECRETS or name in _CERT_SECRETS:
        raise Refused(400, f"unknown enterprise secret {name!r}", field="name")
    if name in _DEDICATED_SECRET_OPS:
        raise Refused(400, f"{name} is set only through the {_DEDICATED_SECRET_OPS[name]} op", field="name")
    demo.stop()
    try:
        if req.get("delete") is True:
            users.delete_secret(name)
        elif req.get("value") is None:
            raise Refused(400, "value is required (or delete: true)", field="value")
        else:
            val = req.get("value")
            if not isinstance(val, str) or not val:
                raise Refused(400, "value must be a non-empty string", field="value")
            users.set_secret(name, val)
    except (users.UserError, ValueError) as e:
        raise Refused(400, str(e)) from e
    return {}


# I15 (F-066, E11 f): no seal without a second factor this helper checked itself (enterprise_auth_mfa), against its
# own store (root_mfa). True would seal an account with no factor, and none required, on its password alone. The one
# place of the choice.
SEAL_ON_PASSWORD_WHEN_NO_FACTOR = False
_WRONG_LOGIN = "Invalid username or password"


def _root_user_by_name(username: str) -> dict | None:
    from .enterprise import users
    clean = (username or "").strip().lower()
    return next((u for u in users._read_users_file(users._users_path())
                 if str(u.get("username") or "").lower() == clean), None) if clean else None


def _root_has_factor(uid) -> bool:
    """Has this account a second factor, from root-held state only (E11 d): the marker in root's account record or
    root's own factor store. A store that cannot be read counts as yes (fail closed)."""
    from .enterprise import root_mfa
    root_u = _root_user(uid)
    if root_u is not None and root_u.get("mfa_enabled"):
        return True
    try:
        return bool(uid) and root_mfa.has_entry(uid)
    except (OSError, root_mfa.RootMfaError):
        _SECURITY_LOG.warning("setup helper: root's second-factor store cannot be read; it counts as enrolled")
        return True


def _needs_second_factor(root_u: dict) -> bool:
    """From root-held state only: root's factor store, the marker in root's account record, root's policy."""
    from .enterprise import policy, sessions
    if not SEAL_ON_PASSWORD_WHEN_NO_FACTOR or _root_has_factor(root_u["id"]):
        return True
    return sessions.local_mfa_required(policy.get_toggles(), root_u)


def _root_store_broken(e: Exception) -> None:
    """Root's second-factor files cannot be read or written (damaged, oversized): a stored event and a journal line.
    Only the operations on factors root holds fail closed; other accounts' sign-in goes on (F-066 round 3)."""
    _reply_event("check.failed", {"type": "hub", "id": "root_mfa"},
                 {"text": f"the root helper's second-factor files cannot be used ({str(e)[:160]}); at the Hub: "
                          "sudo spoolwarden enterprise reset-mfa for the accounts concerned"}, {"type": "page"})


def _helper_gate(uid: str, *, password_step: bool = False) -> float | None:
    """The helper's own failure delay for this account (root_mfa.FREE_FAILS): one try, reserved as a failure before
    it is checked (refund it when right); refused like a wrong try while the delay runs. Only accounts root knows
    (a local, active account in root's own users file) are counted, so the service user cannot make entries for
    accounts it invents. Unreadable counts: the password step goes on uncounted (the kit's own lockout still runs),
    a factor operation is refused (fail closed)."""
    from .enterprise import root_mfa
    root_u = _root_user(uid)
    if root_u is None or root_u.get("active") is not True or (root_u.get("source") or "local") != "local":
        raise Refused(401, _WRONG_LOGIN)
    try:
        stamp = root_mfa.reserve(uid)
    except (OSError, root_mfa.RootMfaError) as e:
        _root_store_broken(e)
        if password_step:
            return None
        raise Refused(409, _NO_ROOT_FACTOR) from None
    if stamp is None:
        _SECURITY_LOG.warning("setup helper: sign-in try for account %s refused while its delay runs", uid)
        raise Refused(401, _WRONG_LOGIN)
    return stamp


def _refund(uid: str, stamp: float | None, **kw) -> None:
    from .enterprise import root_mfa
    if stamp is None:
        return
    try:
        root_mfa.refund(uid, stamp, **kw)
    except (OSError, root_mfa.RootMfaError) as e:
        _root_store_broken(e)


def _enterprise_auth_local(req: dict) -> dict:
    from .enterprise import policy, root_mfa, users
    pol = policy.load_policy()
    if not (pol.get("toggles") or {}).get("local_accounts", True):
        raise Refused(403, "Local account authentication is disabled")
    username = _text(req, "username", 128, word=True)
    pw = req.get("password")
    if not isinstance(pw, str) or not pw:
        raise Refused(400, "password is required", field="password")
    root_u = _root_user_by_name(username)
    stamp = None
    if root_u is not None and root_u.get("active") is True and (root_u.get("source") or "local") == "local":
        try:
            stamp = _helper_gate(root_u["id"], password_step=True)
        except Refused:
            users.dummy_verify(pw)
            raise
    try:
        # the kit service reserved this try under the account's lockout before calling (enterprise_tab.login_post);
        # the helper keeps its own count as well (I15), which a caller that skips the kit's cannot get around
        user = users.authenticate_local(username, pw, record_lockout=False, check_lockout=False)
    except users.AuthError as e:
        if root_u is not None and stamp is not None and getattr(e, "reason", "") != "bad_password":
            _refund(root_u["id"], stamp)                # only a wrong password counts
        raise Refused(401, str(e)) from e
    except users.UserError as e:
        if root_u is not None:
            _refund(root_u["id"], stamp)
        raise Refused(400, str(e)) from e
    root_u = _root_user(user.get("id"))
    if root_u is not None:
        # the password of an account root wrote was checked here: one session may be sealed for it (F-002), once
        # the helper has also checked its second factor (I15)
        from .enterprise import sessions
        pending = _needs_second_factor(root_u)
        _refund(root_u["id"], stamp, clear_all=not pending)
        try:
            sessions.grant_root_seal(user["id"], factor_pending=pending)
        except (OSError, sessions.SessionError):
            log.warning("setup helper: could not record a session grant; that sign-in cannot reach root operations")
    return {"user": _strip_hash(user)}


_NO_ROOT_FACTOR = ("the Hub holds no second factor for this account: enrol the authenticator again to reach root "
                   "operations")


def _enterprise_auth_mfa(req: dict) -> dict:
    """Every check of a second factor the helper holds (E11 b): the kit's sign-in step, the console's, and the code
    a re-enrolment or a disable asks for. Checked against root's own store, with the helper's failure delay and
    replay refusal. Right, it also completes a grant the password check left ("sealable"); wrong, it counts against
    the account like a wrong password. An account root holds no factor for (enrolled before root kept one) is
    refused: its sessions stay unsealed until it enrols again through the helper."""
    from .enterprise import root_mfa, sessions
    uid = _text(req, "user_id", 128, word=True)
    code = req.get("mfa_code")
    if not isinstance(code, str) or not code.strip():
        raise Refused(400, "mfa_code is required", field="mfa_code")
    if _root_user(uid) is None:
        raise Refused(401, "invalid MFA code")
    try:
        if not root_mfa.enrolled(uid):
            raise Refused(409, _NO_ROOT_FACTOR)
    except root_mfa.RootMfaError as e:
        _root_store_broken(e)
        raise Refused(409, _NO_ROOT_FACTOR) from None
    if not _root_factor_ok(uid, code):
        raise Refused(401, "invalid MFA code")
    return {"sealable": sessions.complete_root_grant(uid)}


def _root_factor_ok(uid: str, code: str) -> bool:
    """One gated check of `code` against root's factor of the account; a refused or failed check is False."""
    from .enterprise import root_mfa
    try:
        stamp = _helper_gate(uid)
    except Refused:
        return False
    try:
        ok = root_mfa.verify(uid, code)
    except (OSError, root_mfa.RootMfaError) as e:
        _root_store_broken(e)
        _refund(uid, stamp)
        raise Refused(409, _NO_ROOT_FACTOR) from None
    if ok:
        _refund(uid, stamp, clear_all=True)
    return ok


def _self_session(req: dict, uid: str) -> dict:
    """The caller's own live session of the account `uid` (the self-service MFA ops), or Refused."""
    from .enterprise import sessions
    tok = req.get("enterprise_session")
    sess = sessions.validate_session(tok.strip(), touch=False) if isinstance(tok, str) and tok.strip() else None
    if sess is None or sess.get("user_id") != uid:
        raise Refused(403, "valid enterprise session required for MFA update")
    return sess


def _enterprise_mfa_enrol_begin(req: dict) -> dict:
    """An authenticator enrolled through the helper (E11 b, c): the helper makes the seed and the recovery codes,
    keeps them root-only, and hands them out this once (the kit shows the QR code and keeps no copy). A first
    enrolment needs the administrator's single-use enrolment code (I11), checked here; replacing a factor root holds
    needs a valid code from it, checked here too."""
    from .enterprise import mfa, root_mfa, users
    uid = _text(req, "user_id", 128, word=True)
    _self_session(req, uid)
    root_u = _root_user(uid)
    if root_u is None or root_u.get("active") is not True or (root_u.get("source") or "local") != "local":
        raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
    try:
        held = root_mfa.enrolled(uid)
    except root_mfa.RootMfaError:
        held = False                    # an unreadable store (another host's key): enrol again, with a code
    if held:
        if not _root_factor_ok(uid, str(req.get("current_code") or "")):
            raise Refused(403, "current MFA code is required to re-enroll", field="current_code")
    elif mfa.FIRST_ENROL_NEEDS_CODE:
        try:
            stamp = _helper_gate(uid)
        except Refused:
            raise Refused(429, "account is temporarily locked due to failed attempts") from None
        try:
            spent = root_mfa.consume_enrol_code(uid, str(req.get("enrol_code") or ""))
        except root_mfa.RootMfaError as e:
            _root_store_broken(e)
            raise Refused(409, "the Hub's second-factor files cannot be used just now") from None
        if not spent:
            raise Refused(403, "invalid or expired enrolment code", field="enrol_code")
        _refund(uid, stamp)
    demo.stop()
    try:
        secret, recovery = root_mfa.begin(uid)
    except root_mfa.RootMfaError as e:
        _root_store_broken(e)
        raise Refused(429, str(e)) from None
    return {"secret": secret, "uri": mfa.provisioning_uri(secret, str(root_u.get("username") or "")),
            "recovery_codes": recovery}


def _enterprise_mfa_enrol_confirm(req: dict) -> dict:
    """The code from the new authenticator: root's pending seed becomes the account's factor, and root's account
    record carries the marker."""
    from .enterprise import root_mfa, users
    uid = _text(req, "user_id", 128, word=True)
    _self_session(req, uid)
    root_u = _root_user(uid)
    if root_u is None or root_u.get("active") is not True or (root_u.get("source") or "local") != "local":
        raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
    code = req.get("code")
    if not isinstance(code, str) or not code.strip():
        raise Refused(400, "code is required", field="code")
    try:
        stamp = _helper_gate(uid)
    except Refused:
        raise Refused(429, "account is temporarily locked due to failed attempts") from None
    demo.stop()
    try:
        done = root_mfa.confirm(uid, code)
    except root_mfa.RootMfaError as e:
        _root_store_broken(e)
        raise Refused(409, "the Hub's second-factor files cannot be used just now") from None
    if not done:
        raise Refused(400, "invalid TOTP verification code", field="code")
    _refund(uid, stamp)
    if not users.set_mfa_marker(uid, True):
        log.warning("setup helper: the MFA marker of account %s was not written", uid)
    _clear_user_seals(uid)              # sessions sealed under the earlier factor end with it
    return {"enrolled": True}


def _enterprise_mfa_enrol_code(req: dict) -> dict:
    """An administrator's single-use enrolment code for a local account (I11), kept as a hash in root's store."""
    from .enterprise import root_mfa, users
    uid = _resolve_enterprise_user_id(users, req)
    root_u = _root_user(uid)
    if root_u is None or (root_u.get("source") or "local") != "local":
        raise Refused(400, "MFA of an SSO account is handled by its identity provider", field="user_id")
    try:
        code, until = root_mfa.issue_enrol_code(uid)
    except root_mfa.RootMfaError as e:
        _root_store_broken(e)
        raise Refused(409, "the Hub's second-factor files cannot be used just now") from None
    return {"enrol_code": code, "expires_at": int(until), "ttl_s": root_mfa.ENROL_CODE_TTL_S}


def _session_seal(req: dict) -> dict:
    """The kit server's create_session, for a local browser session: seal it with a grant this helper left when it
    checked the account's password (enterprise_auth_local). No grant, no seal."""
    from .enterprise import policy, sessions
    tok = req.get("token")
    if not isinstance(tok, str) or not tok.strip() or len(tok) > 256:
        raise Refused(400, "token is required", field="token")
    if "enterprise" not in modules.enabled(config.load()):
        raise Refused(409, "the Enterprise Feature is off")
    sess = sessions.validate_session(tok.strip(), touch=False)
    if sess is None or sess.get("kind") != "browser" or sess.get("auth_method") != "local":
        raise Refused(403, "no session to seal")
    root_u = _root_user(sess.get("user_id"))
    if root_u is None:
        raise Refused(403, "no session to seal")
    pol = policy.load_policy()
    scfg = pol.get("sessions") or {}
    ttl = float(scfg.get("browser_abs_s") or policy.DEFAULTS["sessions"]["browser_abs_s"])
    idle = float(scfg.get("browser_idle_s") or policy.DEFAULTS["sessions"]["browser_idle_s"])
    abs_at = float(sess.get("abs_expires_at") or 0.0)
    if abs_at > 0:
        ttl = min(ttl, max(0.0, abs_at - time.time()))
    if not sessions.seal_session(tok.strip(), sess["user_id"], ttl_s=ttl, session_id=str(sess.get("id") or ""),
                                 pw_stamp=_pw_stamp(root_u), idle_s=idle):
        raise Refused(403, "no sign-in to seal")
    return {}


def _session_seals_drop(req: dict) -> dict:
    """The Hub page's session revocations: the seals of those sessions (or all) go too (F-002)."""
    from .enterprise import sessions
    if req.get("all") is True:
        return {"dropped": sessions.clear_seals()}
    ids = req.get("session_ids")
    if not isinstance(ids, list) or not ids or len(ids) > 10000 or not all(isinstance(i, str) and i for i in ids):
        raise Refused(400, "session_ids must be a list of session ids, or all: true", field="session_ids")
    return {"dropped": sessions.clear_seals(session_ids=ids)}


def _session_seals_forget(req: dict) -> dict:
    """The kit server's own removals (sessions.py: revoke, cap, expiry): their seals go. Takes nothing but ids."""
    return _session_seals_drop(req)


def _session_unseal(req: dict) -> dict:
    """The kit server's sign-out (`_access` checked the token is the caller's own)."""
    from .enterprise import sessions
    sessions.clear_seals(token=req["token"])
    return {}


def _clear_user_seals(uid: str) -> None:
    """A root revocation of an account (disable, delete, new password, second factor reset) ends its seals too."""
    from .enterprise import sessions
    try:
        sessions.clear_seals(uid)
    except (OSError, sessions.SessionError):
        log.warning("setup helper: could not clear the session seals of a revoked account")
        raise


def _enterprise_change_password(req: dict) -> dict:
    from .enterprise import policy, sessions, users
    uid = _resolve_enterprise_user_id(users, req)
    ent_tok = req.get("enterprise_session")
    sess = None
    if isinstance(ent_tok, str) and ent_tok.strip():
        sess = sessions.validate_session(ent_tok.strip(), touch=False)
        if sess is None or sess.get("user_id") != uid:
            raise Refused(403, "valid enterprise session required for password change")
    else:
        if not policy.setup_code_fallback_effective():
            raise Refused(401, "enterprise session required")
        _check_code(req.get("code"), req.get("client"))
    current_pw = req.get("current_password")
    if not isinstance(current_pw, str) or not current_pw:
        raise Refused(400, "current_password is required", field="current_password")
    new_pw = req.get("new_password") if req.get("new_password") is not None else req.get("password")
    if not isinstance(new_pw, str) or not new_pw:
        raise Refused(400, "new_password is required", field="new_password")
    # F-090: only the session that asks may be kept, and its id comes from the helper's own seal of that token
    # (root-held), never from the kit's record or the request
    asked = req.get("keep_session_id")
    own = sessions.sealed_session(ent_tok.strip()) if sess is not None else None
    own_id = str((own or {}).get("session_id") or "")
    keep_session_id = asked if own_id and isinstance(asked, str) and hmac.compare_digest(asked, own_id) else None
    demo.stop()
    if not users.verify_local_password(uid, current_pw):
        raise Refused(401, "current password is incorrect", field="current_password")
    min_len = int(policy.load_policy()["password"].get("min_length", 12))
    try:
        users.set_password(uid, new_pw, min_length=min_len, keep_session_id=keep_session_id)
    except (users.UserError, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e
    # the new password ends every seal of the account but the session that changed it, which carries the new stamp
    root_u = _root_user(uid)
    sessions.clear_seals(uid, keep_session_id=keep_session_id or None, pw_stamp=_pw_stamp(root_u))
    return {}


def _cert_info(req: dict) -> dict:
    from .enterprise import certs
    try:
        return {"cert": certs.cert_info()}
    except certs.CertError as e:
        raise Refused(400, str(e)) from e


def _cert_renew_self(req: dict) -> dict:
    from .enterprise import certs
    extra_dns = req.get("extra_dns") if req.get("extra_dns") is not None else req.get("hosts")
    if extra_dns is None:
        extra_dns = ()
    elif not isinstance(extra_dns, (list, tuple)):
        raise Refused(400, "extra_dns must be a list", field="extra_dns")
    days = req.get("days")
    if days is None:
        days_val = 398
    elif isinstance(days, int) and not isinstance(days, bool) and days >= 1:
        days_val = days
    else:
        raise Refused(400, "days must be a positive integer", field="days")
    demo.stop()
    try:
        info = certs.cert_renew_self(extra_dns=extra_dns, days=days_val)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    _restart_kit()
    return {"cert": info}


def _cert_csr(req: dict) -> dict:
    from .enterprise import certs
    sans = req.get("sans")
    if sans is None:
        sans = ()
    elif not isinstance(sans, (list, tuple)):
        raise Refused(400, "sans must be a list", field="sans")
    key_type = req.get("key_type") or "ec256"
    if not isinstance(key_type, str):
        raise Refused(400, "key_type must be a string", field="key_type")
    demo.stop()
    try:
        csr = certs.cert_csr(req.get("cn") or "", sans=sans, key_type=key_type)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    return {"csr": csr}


def _cert_upload(req: dict) -> dict:
    from .enterprise import certs
    cert_pem = req.get("cert")
    key_pem = req.get("key")
    chain_pem = req.get("chain")
    if not isinstance(cert_pem, str) or not cert_pem.strip():
        raise Refused(400, "cert must be PEM text", field="cert")
    if key_pem is not None:
        if not isinstance(key_pem, str):
            raise Refused(400, "key must be PEM text", field="key")
        if not key_pem.strip():
            key_pem = None
    if chain_pem is not None and not isinstance(chain_pem, str):
        raise Refused(400, "chain must be PEM text", field="chain")
    demo.stop()
    try:
        info = certs.cert_upload(cert_pem, key_pem=key_pem, chain_pem=chain_pem)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    _restart_kit()
    return {"cert": info}


def _cert_ca_bundle(req: dict) -> dict:
    from .enterprise import certs, users
    if req.get("delete") is not True and req.get("bundle") is None:
        raise Refused(400, "bundle must be PEM text (or delete: true)", field="bundle")
    demo.stop()
    fresh = req.get("ldap_bind_password")
    if fresh is not None and (not isinstance(fresh, str) or not fresh or len(fresh) > 512):
        raise Refused(400, "ldap_bind_password must be a non-empty string", field="ldap_bind_password")
    before = users.get_secret("ca_bundle") or ""
    try:
        if req.get("delete") is True:
            certs.cert_ca_bundle(None)
        else:
            bundle = req.get("bundle")
            if not isinstance(bundle, str) or not bundle.strip():
                raise Refused(400, "bundle must be PEM text", field="bundle")
            certs.cert_ca_bundle(bundle)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    out: dict = {}
    if (users.get_secret("ca_bundle") or "") != before and users.get_secret("ldap_bind_pw"):
        # F-071: the trust the LDAP server is checked against changed, a re-target: the stored bind password is not
        # sent under the new trust. A fresh one given with the change replaces it, else it is removed (type it again).
        if fresh:
            users.set_secret("ldap_bind_pw", fresh)
        else:
            users.delete_secret("ldap_bind_pw")
            out["ldap_bind_password_cleared"] = True
            _emit_enterprise_event("enterprise.policy_changed", setting="ldap", state="bind_password_cleared",
                                   changes="the CA bundle changed")
    _restart_kit()
    return out


def _cert_acme_renew(req: dict) -> dict:
    from .enterprise import acme_client, policy
    pol = policy.load_policy()
    cfg = dict(pol.get("acme") or {})
    directory_url = str(req.get("directory_url") or cfg.get("directory_url") or "").strip()
    domains = req.get("domains") if req.get("domains") is not None else cfg.get("domains") or []
    if not isinstance(domains, (list, tuple)) or not all(isinstance(d, str) for d in domains):
        raise Refused(400, "domains must be a list of hostnames", field="domains")
    email = str(req.get("email") if req.get("email") is not None else cfg.get("email") or "").strip()
    ca_pem = str(req.get("ca_pem") or "")
    demo.stop()
    try:
        info = acme_client.obtain_certificate(directory_url, list(domains), email=email, ca_pem=ca_pem)
    except (acme_client.AcmeError, ValueError) as e:
        raise Refused(400, str(e)) from e
    _restart_kit()
    return {"cert": info}


# Scheduled ACME renewal (F-035). The kit server answers the HTTP-01 challenges, so it runs the ACME order, but the
# certificate's key never leaves root: acme_csr makes a fresh key here (root only, single use, ACME_CSR_TTL_S) and
# hands out only its CSR; acme_install takes a certificate only for that pending key and only for the policy's own
# ACME domains, then forgets the key. Nothing the service user holds lets it install a key of its choosing.
ACME_CSR_TTL_S = 3600


def _acme_key_path() -> Path:
    return config.paths().etc / "enterprise" / "acme_csr_key.pem"


def _acme_domains() -> list[str]:
    from .enterprise import policy
    if "enterprise" not in modules.enabled(config.load()):
        raise Refused(409, "the Enterprise Feature is off")
    pol = policy.load_policy()
    if not (pol.get("toggles") or {}).get("acme_enabled"):
        raise Refused(403, "ACME certificates are turned off")
    domains = [str(d).strip() for d in ((pol.get("acme") or {}).get("domains") or []) if str(d).strip()]
    if not domains:
        raise Refused(409, "no ACME domains are set")
    return domains


def _pending_acme_key() -> bytes | None:
    """Root's pending ACME key while it is still live (ACME_CSR_TTL_S), else None."""
    from .enterprise import policy
    path = _acme_key_path()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or time.time() - st.st_mtime > ACME_CSR_TTL_S:
        return None
    return policy._read_nofollow(path) or None


def _acme_csr(req: dict) -> dict:
    """A CSR for root's pending key. While one is live it is never replaced (F-111): the service user asking again
    gets a CSR for the same key, so it can neither swap the key nor throw away a renewal in progress."""
    import ipaddress as _ip
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID
    from .enterprise import acme_client, policy
    domains = _acme_domains()
    demo.stop()
    live = _pending_acme_key()
    if live is None:
        csr_der, key_pem = acme_client._build_csr(domains)
        policy._write_atomic(_acme_key_path(), key_pem, 0o600)
        return {"csr": x509.load_der_x509_csr(csr_der).public_bytes(serialization.Encoding.PEM).decode("ascii")}
    key = serialization.load_pem_private_key(live, password=None)
    sans: list[x509.GeneralName] = []
    for raw in dict.fromkeys(domains):
        try:
            sans.append(x509.IPAddress(_ip.ip_address(raw)))
        except ValueError:
            sans.append(x509.DNSName(raw))
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domains[0])]))
           .add_extension(x509.SubjectAlternativeName(sans), critical=False).sign(key, hashes.SHA256()))
    return {"csr": csr.public_bytes(serialization.Encoding.PEM).decode("ascii")}


def _acme_roots() -> list:
    """The CAs an ACME certificate must chain to (F-111): the configured CA bundle (cert_ca_bundle, which a private
    ACME CA goes into), the public roots the kit ships (certifi) and the system's."""
    import ssl
    from cryptography import x509
    from .enterprise import users
    pems: list[bytes] = []
    try:
        bundle = users.get_secret("ca_bundle") or ""
    except (users.UserError, OSError):
        bundle = ""
    if bundle.strip():
        pems.append(bundle.encode("utf-8"))
    files = []
    try:
        import certifi
        files.append(certifi.where())
    except ImportError:
        pass
    files.append(ssl.get_default_verify_paths().cafile or "")
    for f in files:
        try:
            if f and os.path.isfile(f):
                pems.append(Path(f).read_bytes())
        except OSError:
            continue
    import warnings
    roots = []
    end = b"-----END CERTIFICATE-----"
    for pem in pems:
        for block in pem.split(end)[:-1]:           # one by one: a bad certificate in a bundle drops only itself
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    roots.append(x509.load_pem_x509_certificate(block + end + b"\n"))
            except ValueError:
                continue
    return roots


def _acme_chain_error(leaf, cert_pem: str, chain_pem: str | None, names: set[str]) -> str | None:
    """None when `leaf`, with the intermediates sent beside it, verifies to one of _acme_roots for one of its names."""
    import ipaddress as _ip
    from cryptography import x509
    from cryptography.x509 import verification as xv
    roots = _acme_roots()
    if not roots:
        return "there is no CA to check the certificate against"
    try:
        sent = x509.load_pem_x509_certificates((cert_pem + "\n" + (chain_pem or "")).encode("utf-8"))
    except ValueError:
        return "the certificate chain is not PEM"
    name = sorted(names)[0]
    try:
        subject = x509.IPAddress(_ip.ip_address(name)) if _is_ip(name) else x509.DNSName(name)
        verifier = xv.PolicyBuilder().store(xv.Store(roots)).build_server_verifier(subject)
        verifier.verify(leaf, [c for c in sent if c != leaf])
    except (xv.VerificationError, ValueError, TypeError) as e:
        return f"the certificate does not chain to a trusted ACME CA ({str(e)[:120]})"
    return None


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def _acme_install(req: dict) -> dict:
    from cryptography import x509
    from . import event_sink
    from .enterprise import certs, policy
    domains = {d.lower().rstrip(".") for d in _acme_domains()}
    cert_pem = req.get("cert")
    chain_pem = req.get("chain")
    if not isinstance(cert_pem, str) or not cert_pem.strip() or len(cert_pem) > 256 * 1024:
        raise Refused(400, "cert must be PEM text", field="cert")
    if chain_pem is not None and (not isinstance(chain_pem, str) or len(chain_pem) > 256 * 1024):
        raise Refused(400, "chain must be PEM text", field="chain")
    path = _acme_key_path()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise Refused(409, "no ACME key is waiting for a certificate") from None
    if not stat.S_ISREG(st.st_mode) or time.time() - st.st_mtime > ACME_CSR_TTL_S:
        path.unlink(missing_ok=True)
        raise Refused(409, "the waiting ACME key has expired; the next renewal makes a new one")
    try:
        leaf = x509.load_pem_x509_certificate(cert_pem.encode("utf-8"))
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (ValueError, x509.ExtensionNotFound):
        raise Refused(400, "cert must be a PEM certificate with subject alternative names", field="cert") from None
    names = {str(n).lower().rstrip(".") for n in san.get_values_for_type(x509.DNSName)}
    names |= {str(a) for a in san.get_values_for_type(x509.IPAddress)}
    if not names or not names <= domains:
        raise Refused(403, "the certificate names are not the ACME domains of the policy", field="cert")
    key_pem = policy._read_nofollow(path)
    from cryptography.hazmat.primitives import serialization
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    try:
        pending_pub = serialization.load_pem_private_key(key_pem, password=None).public_key()
        same = pending_pub.public_bytes(serialization.Encoding.DER, spki) == \
            leaf.public_key().public_bytes(serialization.Encoding.DER, spki)
    except (ValueError, TypeError):
        same = False
    if not same:
        raise Refused(400, "the certificate is not for the ACME key waiting here", field="cert")
    why = _acme_chain_error(leaf, cert_pem, chain_pem, names)
    if why:
        raise Refused(403, why, field="cert")
    demo.stop()
    try:
        info = certs.cert_upload(cert_pem, key_pem=key_pem, chain_pem=chain_pem)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    path.unlink(missing_ok=True)
    _reply_event("cert.changed", {"type": "hub", "id": "tls"},
                 {"action": "acme_renewed", "subject": str(info.get("subject") or ""),
                  "expires": str(info.get("not_after") or ""), "fingerprint": str(info.get("sha256_fingerprint") or "")},
                 {"type": "service", "name": "acme"})
    _restart_kit()
    return {"cert": info}


def _enterprise_saml_sp_key(req: dict) -> dict:
    from .enterprise import saml_auth
    demo.stop()
    cert_pem, _ = saml_auth.ensure_sp_keypair()
    return {"ok": True, "sp_cert": cert_pem}


def _enterprise_mfa_set(req: dict) -> dict:
    """Turning a second factor off. Turning one on is enrolment through the helper (enterprise_mfa_enrol_begin): a
    seed the kit made is never taken (E11 b; the reviewer's A1, A2, A5)."""
    from .enterprise import mfa, policy, rbac, sessions, users
    uid = _resolve_enterprise_user_id(users, req)
    ent_tok = req.get("enterprise_session")
    sess = None
    if isinstance(ent_tok, str) and ent_tok.strip():
        sess = sessions.validate_session(ent_tok.strip(), touch=False)
        if sess is None or sess.get("user_id") != uid:
            raise Refused(403, "valid enterprise session required for MFA update")
    else:
        if not policy.setup_code_fallback_effective():
            raise Refused(401, "enterprise session required")
        _check_code(req.get("code"), req.get("client"))
    enabled = req.get("enabled") is True
    if enabled:
        raise Refused(403, "an authenticator is enrolled on the Hub page (the Hub makes and keeps its seed)",
                      code="enrol_through_helper")
    if not enabled:
        target_user = _root_user(uid) or users.get_user(uid)
        if target_user is None:
            raise Refused(404, "user not found")
        toggles = policy.get_toggles()
        if (
            toggles.get("mfa_enabled")
            or (toggles.get("mfa_require_all_local") and target_user.get("source") == "local")
            or (toggles.get("mfa_require_admins") and rbac.is_admin_role(target_user.get("role", "")))
        ):
            raise Refused(403, "MFA cannot be disabled while required by policy")
        current_code = req.get("current_code")
        password = req.get("password")
        has_code = isinstance(current_code, str) and bool(current_code.strip())
        has_pw = isinstance(password, str) and bool(password)
        if not has_code and not has_pw:
            raise Refused(400, "current_code or password is required to disable MFA")
        if has_code and not (_root_factor_ok(uid, current_code.strip()) if _root_has_factor(uid)
                             else mfa.verify_user_mfa(uid, current_code.strip())):
            raise Refused(401, "invalid MFA code", field="current_code")
        if has_pw and not users.verify_local_password(uid, password):
            raise Refused(401, "password is incorrect", field="password")
    secret_enc = req.get("secret_enc") or ""
    recovery_hashes = req.get("recovery_hashes") or []
    last_step = req.get("last_step") or 0
    if not isinstance(secret_enc, str) or not isinstance(recovery_hashes, list) or isinstance(last_step, bool) or not isinstance(last_step, int):
        raise Refused(400, "invalid MFA parameters")
    # I15: a second factor root already holds is removed only from a session this helper sealed for the account
    # (its password and that factor checked here)
    if _root_has_factor(uid):
        sealed = (_sealed_root_user(ent_tok.strip(), sess)
                  if isinstance(ent_tok, str) and ent_tok.strip() and sess is not None else None)
        if sealed is None or sealed.get("id") != uid:
            raise Refused(403, "changing the second factor the Hub holds needs a sign-in on the Hub page with it",
                          field="enterprise_session")
    demo.stop()
    try:
        user = users.set_user_mfa(uid, False, secret_enc, recovery_hashes, last_step)
    except (users.UserError, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e
    _root_mfa_clear(uid)
    return {"user": _strip_hash(user)}


def _enterprise_scim_op(req: dict) -> dict:
    from .enterprise import policy, scim, users
    if not (policy.get_toggles().get("scim_enabled")):
        raise Refused(403, "SCIM provisioning is disabled")
    auth = req.get("auth") or ""
    if not isinstance(auth, str) or not scim.authenticate_scim(auth):
        raise Refused(401, "invalid SCIM bearer token")
    action = _text(req, "action", 32, word=True)
    if action not in ("create", "delete", "patch"):
        raise Refused(400, f"unknown SCIM action {action!r}", field="action")
    demo.stop()
    try:
        if action == "create":
            payload = req.get("payload")
            if not isinstance(payload, dict):
                raise Refused(400, "payload must be an object", field="payload")
            return {"user": scim.create_user_from_scim(payload)}
        uid = _text(req, "user_id", 128, word=True)
        if action == "delete":
            return {"deleted": scim.delete_user_from_scim(uid)}
        payload = req.get("payload")
        if not isinstance(payload, dict):
            raise Refused(400, "payload must be an object", field="payload")
        return {"user": scim.patch_user_from_scim(uid, payload)}
    except (scim.ScimError, users.UserError, ValueError) as e:
        raise Refused(400, str(e)) from e


OPS = {"check": _check, "key_set": _key_set, "key_remove": _key_remove, "passphrase_set": _passphrase_set,
       "local_intake_token_set": _local_intake_token_set, "local_intake_token_remove": _local_intake_token_remove,
       "module": _module, "setting": _setting, "general": _general, "general_group": _general_group, "backup_last": lambda req: _backup_last(), "spoolman_url": _spoolman_url, "apply": _apply, "mode": _mode, "job": _job,
       "journal": _journal, "backup_keep": _backup_keep, "backup_list": _backup_list, "backup_open": _backup_open,
       "report_open": _report_open,
       "backup_password_set": _backup_password_set, "backup_password_remove": _backup_password_remove,
       "restore_pin": _restore_pin, "restore_password": _restore_password,
       "restore_forget": _restore_forget, "station_pairing": _station_pairing, "trust_status": _trust_status, "trust_add": _trust_add,
       "trust_list": _trust_list, "trust_rename": _trust_rename, "trust_revoke": _trust_revoke,
       "trust_revoke_all": _trust_revoke_all, "trust_enabled": _trust_enabled, "reader_usb": _reader_usb,
       "port_change": _port_change,
       "enterprise_get": _enterprise_get, "enterprise_policy_set": _enterprise_policy_set,
       "enterprise_user_op": _enterprise_user_op, "enterprise_role_op": _enterprise_role_op,
       "enterprise_secret_set": _enterprise_secret_set, "enterprise_auth_local": _enterprise_auth_local,
       "enterprise_auth_mfa": _enterprise_auth_mfa,
       "enterprise_mfa_enrol_begin": _enterprise_mfa_enrol_begin,
       "enterprise_mfa_enrol_confirm": _enterprise_mfa_enrol_confirm,
       "enterprise_mfa_enrol_code": _enterprise_mfa_enrol_code,
       "enterprise_saml_sp_key": _enterprise_saml_sp_key,
       "enterprise_change_password": _enterprise_change_password,
       "enterprise_mfa_set": _enterprise_mfa_set,
       "enterprise_mfa_reset": _enterprise_mfa_reset,
       "enterprise_service_account_op": _enterprise_service_account_op,
       "enterprise_scim_op": _enterprise_scim_op,
       "cert_info": _cert_info, "cert_renew_self": _cert_renew_self, "cert_csr": _cert_csr,
       "cert_upload": _cert_upload, "cert_ca_bundle": _cert_ca_bundle,
       "cert_acme_renew": _cert_acme_renew,
       "session_seal": _session_seal, "session_unseal": _session_unseal, "session_seals_drop": _session_seals_drop,
       "session_seals_forget": _session_seals_forget,
       "acme_csr": _acme_csr, "acme_install": _acme_install}


# what may save a setting and start a job: these run under _job_lock, whole
LOCKED_OPS = ("module", "setting", "general", "general_group", "spoolman_url", "mode", "backup_keep", "apply", "job", "reader_usb", "port_change")
NO_CODE_OPS = ("trust_status",              # it answers only about the token it was given
               "backup_last",               # the time of the newest backup, and nothing else (N12)
               "enterprise_auth_local",     # kit server verifies local user passwords without reading scrypt hashes
               "enterprise_auth_mfa",       # the second step of that sign-in, checked against root's own copy
               "enterprise_change_password", # authenticated user self-service password change without setup code
               "enterprise_scim_op",        # SCIM bearer-token authenticated user provisioning
               "session_seal",              # spends a grant left by enterprise_auth_local; no grant, no seal
               "acme_csr", "acme_install")  # scheduled ACME renewal: only a cert for root's own pending key


def _with_events(reply: dict) -> dict:
    if _REPLY_EVENTS:
        reply["events"] = list(_REPLY_EVENTS)
        _REPLY_EVENTS.clear()
    return reply


def _request_actor(req) -> dict:
    """Who a request over the socket comes from, for its events: the user of a valid enterprise session, else the
    Hub page. A label only: what the request may do is _access's decision."""
    tok = req.get("enterprise_session") if isinstance(req, dict) else None
    if isinstance(tok, str) and tok.strip():
        try:
            from .enterprise import sessions
            sess = sessions.validate_session(tok.strip(), touch=False)
            if sess is not None:
                return {"type": "user", "id": str(sess.get("user_id") or ""), "name": str(sess.get("username") or "")}
        except Exception:  # noqa: BLE001 - the label falls back to the page
            pass
    return {"type": "page"}


def handle(req) -> dict:
    """One request -> one reply {ok, status[, error][, ...]}. Never raises. In the helper's own process (no event sink
    given) every event raised meanwhile goes back in the reply (event_sink.ReplySink, F-072); one the Hub page made
    is by the session's user, looked up when the first such event is written (after the demo decision)."""
    from . import event_sink
    if type(event_sink.sink()) is not event_sink.NullSink:      # the command line as root, a test: its own sink
        return _handle(req)
    who: dict = {}

    def hand(kind, subject, data, actor):
        if actor.get("type") == "page" and not actor.get("id"):
            if "actor" not in who:
                who["actor"] = {"type": "page"}             # an event raised while it is looked up stays the page's
                who["actor"] = _request_actor(req)
            actor = who["actor"]
        _reply_event(kind, subject, data, actor)

    event_sink.set_sink(event_sink.ReplySink(hand))
    try:
        return _handle(req)
    finally:
        event_sink.set_sink(None)


def _handle(req) -> dict:
    """`handle`; the reply never holds a value, except trust_add's new token."""
    t0 = time.monotonic()
    _REPLY_EVENTS.clear()
    _CALLER.clear()
    op = req.get("op") if isinstance(req, dict) else None
    op_label = op if isinstance(op, str) and op in OPS else "<unknown>"
    try:
        _sweep_stale_reader_pending()
        if not isinstance(req, dict) or op not in OPS:
            raise Refused(400, "unknown request")
        # demo: nothing is changed through the root helper. Decided once, before any trust read; from here on every
        # path is the real one, whatever marker appears meanwhile
        if op != "check" and demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
        # from here on only the normalised request exists: the access check and the handler never see the raw one
        req = normalise(req)
        with demo.real_paths():
            if op not in NO_CODE_OPS:
                _access(req)
            if op in LOCKED_OPS:
                with _job_lock():
                    reply = {"ok": True, "status": 200, **OPS[op](req)}
            else:
                reply = {"ok": True, "status": 200, **OPS[op](req)}
        log.debug("setup helper: op=%s status=200 elapsed_ms=%.1f", op_label, (time.monotonic() - t0) * 1000)
        return _with_events(reply)
    except Refused as e:
        log.debug("setup helper: op=%s refused status=%d reason=%s elapsed_ms=%.1f",
                  op_label, e.status, e.message, (time.monotonic() - t0) * 1000)
        return _with_events({"ok": False, "status": e.status, "error": e.message, **e.extra})
    except Exception:  # noqa: BLE001 - logged (without values) to the journal, a plain refusal to the page
        log.exception("setup helper: %s failed", op_label)
        return _with_events({"ok": False, "status": 500,
                             "error": "the setup helper failed; see: journalctl -u 'filament-kit-setup@*'"})


# ---------- the background jobs ----------

def run_job(name: str, cmd: list[str] | None = None) -> int:
    """filament-kit-setup-job.service: the job's command, its output in job_log() for the page. /run is root's, so
    the log cannot be swapped for a link by the service user; it is made 640 root:filament-kit. stdin is /dev/null:
    with no terminal nothing asks, and neither the setup code nor a pairing link is printed."""
    demo.stop()                  # a job that was queued before the demo does not run in it
    d = run_dir()
    d.mkdir(mode=0o750, parents=True, exist_ok=True)
    os.chmod(d, 0o750)
    root = hasattr(os, "geteuid") and os.geteuid() == 0
    if root:
        shutil.chown(d, user="root", group=setup_code.GROUP)
    fd = os.open(job_log(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        if root:
            os.fchmod(fh.fileno(), 0o640)
            os.fchown(fh.fileno(), 0, setup_code._gid(setup_code.GROUP))
        if cmd is None and name == "port_change":
            fh.write(header(name) + "\n")
            fh.flush()
            try:
                port = _consume_pending_port()
            except (OSError, UnicodeDecodeError, ValueError) as e:
                fh.write(f"error: {e}\n")
                fh.write(f"\n{FINISHED} 1)\n")
                log.info("setup: job %s failed before start (%s)", name, e)
                return 1
            cmd = [WRAPPER, "port", str(port), "--yes"]
        else:
            cmd = cmd or [WRAPPER, *JOBS[name]]
            fh.write(header(name) + "\n")
            fh.flush()
        # systemd's SIGTERM reaches the command too, whose own handler puts the kit back (updates._sigterm_exits): wait
        # for it, so its exit lands in the log (subprocess.run would kill it on an exception here)
        old = None
        try:
            old = signal.signal(signal.SIGTERM, lambda *a: None)
        except ValueError:              # not the main thread
            pass
        try:
            job_env = {**os.environ, "PYTHONUNBUFFERED": "1"}
            if name in ("backup", "restore", "update", "rollback"):
                job_env["FILAMENT_KIT_ACTOR"] = "page"
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, check=False,
                               env=job_env)
            code = r.returncode
        except OSError as e:
            fh.write(f"error: {e}\n")
            code = 1
        finally:
            if old is not None:
                signal.signal(signal.SIGTERM, old)
            if name == "reader_setup":
                from . import reader_flash
                try:
                    reader_flash.drop_pending()
                except OSError:
                    pass
        fh.write(f"\n{FINISHED} {code})\n")
    # the page's own audit line says who started it; the page restarts during a job, so the end is logged here
    log.info("setup: job %s finished (exit %s)", name, code)
    return code


def job_run(name: str) -> int:
    """The job unit: `name` is its instance (%i), which the helper checked; checked again, as anyone can start a unit
    of that name by hand."""
    if name not in JOBS:
        print("not a job", file=sys.stderr)
        return 2
    return run_job(name)


def _stdin_fd() -> int | None:
    try:
        return sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return None


def _is_socket(fd: int) -> bool:
    import stat
    try:
        return stat.S_ISSOCK(os.fstat(fd).st_mode)
    except OSError:
        return False


def _allowed_uids() -> set[int]:
    uids = {0}
    try:
        import pwd
        uids.add(pwd.getpwnam(setup_code.GROUP).pw_uid)
    except (ImportError, KeyError):
        pass
    return uids


def _peer_ok(fd: int) -> bool | None:
    """True/False: the peer of the unix socket `fd` is / is not root or the service user (SO_PEERCRED); None when
    `fd` is no unix socket (run by hand at a terminal: then the caller's own rights apply)."""
    if fd < 0 or not _is_socket(fd) or not hasattr(socket, "SO_PEERCRED"):
        return None
    s = socket.socket(fileno=os.dup(fd))
    try:
        _pid, uid, _gid = struct.unpack("3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                           struct.calcsize("3i")))
    except OSError:
        return False
    finally:
        s.close()
    return uid in _allowed_uids()


def _read_request(fd: int) -> bytes | None:
    """One line from the socket `fd` within READ_TIMEOUT seconds in all; None when it does not come in time. More
    than MAX_REQUEST bytes come back as they are (the caller refuses them)."""
    import time
    s = socket.socket(fileno=os.dup(fd))
    data = b""
    end = time.monotonic() + READ_TIMEOUT
    try:
        while b"\n" not in data and len(data) <= MAX_REQUEST:
            left = end - time.monotonic()
            if left <= 0:
                return None
            s.settimeout(left)
            try:
                chunk = s.recv(4096)
            except (TimeoutError, socket.timeout):
                return None
            if not chunk:
                break
            data += chunk
    finally:
        s.close()
    return data.split(b"\n", 1)[0] if b"\n" in data else data


def _json_depth_ok(raw: bytes) -> bool:
    """False when the request's objects and lists nest deeper than MAX_DEPTH, decided on the bytes before any
    parsing (a deeply nested line would otherwise raise RecursionError in the parser, F-121)."""
    depth, in_str, esc = 0, False, False
    for b in raw:
        if in_str:
            if esc:
                esc = False
            elif b == 0x5C:                     # backslash
                esc = True
            elif b == 0x22:                     # closing quote
                in_str = False
        elif b == 0x22:
            in_str = True
        elif b in (0x7B, 0x5B):                 # { [
            depth += 1
            if depth > MAX_DEPTH:
                return False
        elif b in (0x7D, 0x5D):                 # } ]
            depth -= 1
    return True


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    logging_cfg.configure(config.load())
    if len(argv) == 2 and argv[0] == "job-run":
        return job_run(argv[1])
    if argv:
        print("usage: python -m filament_kit.setup_helper job-run NAME", file=sys.stderr)
        return 2
    reply_to = sys.stdout.buffer
    sys.stdout = sys.stderr            # whatever a CLI function prints goes to the journal, never into the reply
    fd = _stdin_fd()
    # the request is read (within READ_TIMEOUT) before any answer, even a refusal: closing a socket with unread
    # data resets it, and the caller would never see why
    raw = _read_request(fd) if fd is not None and _is_socket(fd) else sys.stdin.buffer.readline(MAX_REQUEST + 1)
    if fd is not None and _peer_ok(fd) is False:
        log.warning("setup helper: refused a connection from a user that is neither root nor filament-kit")
        reply = {"ok": False, "status": 403, "error": "not allowed"}
    else:
        if raw is None:
            reply = {"ok": False, "status": 408, "error": "no complete request in time"}
        elif len(raw) > MAX_REQUEST:
            reply = {"ok": False, "status": 413, "error": "request too large"}
        elif not _json_depth_ok(raw):
            reply = {"ok": False, "status": 400, "error": "request nested too deeply"}
        else:
            try:
                req = json.loads(raw or b"null")
            except (ValueError, RecursionError):
                req = None
            reply = handle(req)
    fd_out = reply.pop("fd", None) if isinstance(reply, dict) else None
    data = json.dumps(reply).encode("utf-8") + b"\n"
    if fd_out is not None:
        try:
            if _is_socket(reply_to.fileno()):
                with socket.socket(fileno=os.dup(reply_to.fileno())) as s:
                    socket.send_fds(s, [data], [fd_out])
                return 0
            data = json.dumps({"ok": False, "status": 500, "error": "a file can only go back over the socket"}).encode() + b"\n"
        finally:
            os.close(fd_out)
    reply_to.write(data)
    reply_to.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
