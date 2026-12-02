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

import base64
import contextvars
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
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
from datetime import datetime, timedelta, timezone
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
        # the same restore bringing back this Hub's host-bound files too (moving to a new host): the built-in
        # administrator's, asked as the restore job with `with_host_files`
        "restore_host_files": ("restore", "--uploaded", "--yes", "--with-host-files"),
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
        "restore_host_files": "a restore is running; wait until it has finished",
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


def _n_number(key, v):
    """A finite number (a time in epoch seconds); never true or false."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        raise _bad(key, "must be a number")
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
    if not isinstance(v, str):
        raise _bad(key, "must be a role id")
    v = v.strip()
    if not v:
        return None                     # the handler's default
    if _pg_get_role(v) is None:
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
    "job": {"name": _n_text(64), "confirm": _n_text(32), "sha256": _n_text(128), "with_host_files": _n_flag},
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
        "toggles", "sessions", "password", "ldap", "saml", "oidc", "siem", "acme", "network", "devices", "step_up",
        "sso", "service_accounts")},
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
    "enterprise_factor_begin": {"pending_ref": _n_raw(256), "provider": _n_text(64),
                                "username": _n_text(128), "user_id": _n_text(128), "client_ip": _n_text(128)},
    "enterprise_factor_verify": {"pending_ref": _n_raw(256), "provider": _n_text(64), "proof": _n_obj,
                                 "username": _n_text(128), "user_id": _n_text(128), "client_ip": _n_text(128)},
    "enterprise_session_create_local": {"pending_ref": _n_raw(256), "kind": _n_choice("browser", "client"),
                                        "client_type": _n_text(32), "client_ip": _n_text(128),
                                        "user_agent": _n_raw(512)},
    "enterprise_pkce_create_local": {"code_challenge": _n_text(128), "redirect_uri": _n_text(512),
                                     "client_type": _n_text(32)},
    "enterprise_pkce_exchange": {"code": _n_raw(256), "code_verifier": _n_raw(256),
                                 "redirect_uri": _n_text(512), "client_ip": _n_text(128),
                                 "user_agent": _n_raw(512)},
    "enterprise_factor_step_up": {"provider": _n_text(64), "proof": _n_obj, "client_ip": _n_text(128)},
    "enterprise_factor_enrol_begin": {"provider": _n_text(64), "user_id": _n_text(128), "name": _n_text(64),
                                      "enrol_code": _n_raw(64), "step_up_proof": _n_obj},
    "enterprise_factor_enrol_confirm": {"provider": _n_text(64), "user_id": _n_text(128),
                                        "credential_id": _n_text(128), "proof": _n_obj,
                                        "session_id": _n_text(128)},
    "enterprise_factor_revoke": {**_USER_REF, "credential_id": _n_text(128), "step_up_proof": _n_obj},
    "enterprise_enrol_code_issue": dict(_USER_REF),
    "enterprise_ldap_claim": {"old_host": _n_text(512)},
    "enterprise_saml_sp_key": {},
    "enterprise_change_password": {**_USER_REF, "current_password": _n_raw(1024), "new_password": _n_raw(1024),
                                   "password": _n_raw(1024), "keep_session_id": _n_text(128),
                                   "step_up_proof": _n_obj},
    "enterprise_mfa_reset": dict(_USER_REF),
    "enterprise_service_account_op": {"action": _n_choice("list", "create", "revoke"), "name": _n_text(128),
                                      "role": _n_role, "expires_in_days": _n_int, "expires_days": _n_int,
                                      "allowed_cidrs": _n_list(_n_text(64), 64),
                                      "cidr_allowlist": _n_list(_n_text(64), 64),
                                      "created_by": _n_ignored, "owner_id": _n_ignored, "sa_id": _n_text(128)},
    "enterprise_scim_op": {"auth": _n_raw(1024),
                           "action": _n_choice("auth", "list", "get", "groups", "create", "delete", "patch"),
                           "payload": _n_obj, "user_id": _n_text(128), "start_index": _n_int, "count": _n_int,
                           "filter": _n_raw(1024)},
    "enterprise_approver_check": {**_USER_REF, "token": _n_raw(512), "recheck": _n_flag,
                                  "approved_at": _n_number, "approval": _n_raw(128)},
    "enterprise_sso_status": {},
    "enterprise_admin_sign_in_check": {},
    "enterprise_ldap_sync_op": {"action": _n_choice("accounts", "apply"), "offset": _n_int, "limit": _n_int,
                                "changes": _n_list(_n_obj, 500), "grant_ref": _n_raw(256)},
    "enterprise_sessions_revoke_all": {},
    "cert_info": {},
    "cert_renew_self": {"extra_dns": _n_list(_n_text(253), 100), "hosts": _n_list(_n_text(253), 100),
                        "days": _n_int},
    "cert_csr": {"cn": _n_text(253), "sans": _n_list(_n_text(253), 100), "key_type": _n_text(16)},
    "cert_upload": {"cert": _n_raw(), "key": _n_raw(), "chain": _n_raw()},
    "cert_ca_bundle": {"delete": _n_flag, "bundle": _n_raw(), "ldap_bind_password": _n_raw(1024)},
    "cert_acme_renew": {"directory_url": _n_text(2048), "domains": _n_list(_n_text(253), 100),
                        "email": _n_text(320), "ca_pem": _n_raw()},
    "session_unseal": {},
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
    """A saved change whose next step (the apply, a job, the restart) did not go through (F-121): a stored event
    (via reply on Enterprise-OFF, directly to PostgreSQL / root audit spool on Enterprise-ON) and a journal line."""
    _helper_event("check.failed", {"type": "hub", "id": "setup_helper"}, {"text": text[:300]}, {"type": "page"})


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


def _pin_summary(m, sha: str) -> dict:
    """What the page shows of a pinned upload before the restore is confirmed: its summary, and by name every file the
    restore writes under /etc/filament-kit (`etc_files`; this Hub's host-bound files are in `host_files`)."""
    from . import backup
    return m.summary() | {"sha256": sha, "other_host": bool(m.host) and m.host != backup.host(),
                          "replaces_data": (config.paths().etc / "config.json").exists(),
                          "etc_files": m.etc_files(),
                          "host_files": m.host_files()}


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
    return _pin_summary(m, sha)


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
    return _pin_summary(m, sha)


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
    if name == "restore_host_files":
        raise Refused(400, "ask the restore job with with_host_files")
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
    if name == "restore" and req.get("with_host_files") is True:
        name = "restore_host_files"            # `_access` held it to the built-in administrator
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


# ---------- Enterprise PostgreSQL helpers (lazy store/repo access; zero direct SQL here) ----------

_ACTIVE_TX: contextvars.ContextVar = contextvars.ContextVar("setup_helper_active_tx", default=None)
_ENT_ON_REQ: contextvars.ContextVar = contextvars.ContextVar("setup_helper_ent_on", default=None)
# the decision `_access` took for a session acting on other accounts, re-checked in the op's write transaction
# (`_recheck_in_tx`): (op, request, caller user id, caller role, the caller as the floors measure it)
_AUTHZ_RECHECK: contextvars.ContextVar = contextvars.ContextVar("setup_helper_authz_recheck", default=None)
_CODE_GRANT_TTL_S = 60


def _enterprise_enabled() -> bool:
    """Whether the Enterprise module is on. A settings file that cannot be read counts as on (fail closed): the
    base install's rules would take the setup code alone where multi-user login refuses it."""
    try:
        return "enterprise" in modules.enabled(config.load())
    except Exception:  # noqa: BLE001
        log.warning("setup helper: the settings could not be read; treating Enterprise as on")
        return True


def _is_enterprise_request() -> bool:
    val = _ENT_ON_REQ.get()
    return _enterprise_enabled() if val is None else bool(val)


def _break_glass_active() -> bool:
    try:
        from .enterprise.store import break_glass
        return bool(break_glass.is_active())
    except Exception:  # noqa: BLE001
        return False


def _store():
    from .enterprise import store
    return store.get("helper")


def _repos():
    from .enterprise.store import repos
    return repos


def _sha256_bytes(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _inet_or_none(value) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.lower() == "loopback":
        return "127.0.0.1"
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


@contextmanager
def _helper_write_tx():
    """Open a helper write transaction and expose it as `_ACTIVE_TX` for event hooks."""
    with _store().write.helper() as tx:
        tok = _ACTIVE_TX.set(tx)
        try:
            pending = _AUTHZ_RECHECK.get()
            if pending is not None:
                _AUTHZ_RECHECK.set(None)        # once, in the request's first write transaction: the op's own
                _recheck_in_tx(tx, *pending)
            yield tx
        finally:
            _ACTIVE_TX.reset(tok)


def _pg_get_role(role_id: str):
    if not _enterprise_enabled():
        from .enterprise import rbac
        return rbac.get_role(role_id)
    with _store().read.helper() as tx:
        return _repos().roles.get_role(tx, role_id)


def _pg_list_roles() -> list:
    with _store().read.helper() as tx:
        return _repos().roles.list_roles(tx)


def _role_effective_perms(role_rec) -> dict[str, int]:
    from .enterprise import rbac
    sec = dict(role_rec.sections or {})
    fns = dict(role_rec.functions or {})
    return {
        fn: int(fns.get(fn, sec.get(section, rbac.NA)))
        for section, fn_list in rbac.SECTIONS.items()
        for fn in fn_list
    }


def _pg_role_allows(role_id: str, fn_key: str, need_level: int) -> bool:
    rec = _pg_get_role(role_id)
    if rec is None:
        return False
    perms = _role_effective_perms(rec)
    return int(perms.get(fn_key, 0)) >= int(need_level)


def _pg_role_is_admin(role_id: str) -> bool:
    if not isinstance(role_id, str) or not role_id.strip():
        return False
    rec = _pg_get_role(role_id.strip())
    return bool(rec is not None and rec.admin_class)


def _pg_role_is_subset(sub_or_perms, sup_role_id: str) -> bool:
    from .enterprise import rbac
    sup = _pg_get_role(sup_role_id)
    if sup is None:
        return False
    sup_perms = _role_effective_perms(sup)
    if isinstance(sub_or_perms, dict):
        sub_perms = {fn: int(sub_or_perms.get(fn, rbac.NA)) for fn in sup_perms}
    elif isinstance(sub_or_perms, str) and sub_or_perms.strip():
        sub = _pg_get_role(sub_or_perms.strip())
        if sub is None:
            return False
        sub_perms = _role_effective_perms(sub)
    else:
        return False
    return all(sub_perms.get(fn, 0) <= sup_perms.get(fn, 0) for fn in sup_perms)


def _is_builtin_administrator(role_id) -> bool:
    """The only predicate in this helper that grants access as an administrator: the immutable built-in
    `administrator` role. It gates the boundary operations listed in the design, section 8.6 (restoring an Enterprise
    dump, dropping Enterprise, security-critical toggles and policy sections, key material, identity mapping, all
    sessions, the administrator role itself, the break-glass-class ops with a session, the setup-code grant's level,
    the subset rules on the caller's side). Connector approval is plain RBAC (`_connector_approver_role`).
    Admin-class (`role.admin_class`, rbac.is_admin_role: RW on any `system.*`, `enterprise.*` or `devices.paired`
    function) never grants access here; it only marks whom the stronger protections cover (MFA for admins,
    admins_local_only, the administrator lockout tiers, the step-up floors), and on a target it marks what only the
    built-in administrator may hand out or manage. Everything else is plain RBAC (`_pg_role_allows`)."""
    return isinstance(role_id, str) and role_id.strip().lower() == "administrator"


def _pg_load_policy(tx=None) -> dict:
    from .enterprise import policy
    from .enterprise.store import errors as store_errors
    if tx is None:
        with _store().read.helper() as rtx:
            doc = _repos().policy.current(rtx)
    else:
        doc = _repos().policy.current(tx)
    if doc is None or not doc.document:
        raise store_errors.StoreUnavailable("policy document missing", reason="policy_missing")
    pol = policy._parse_xml(doc.document.encode("utf-8"))
    pol.setdefault("toggles", {})["admins_local_only"] = bool(doc.admins_local_only)
    return pol


def _pg_get_toggles(tx=None) -> dict[str, bool]:
    from .enterprise import policy
    from .enterprise.store import break_glass
    pol = _pg_load_policy(tx)
    raw = {key: bool(pol["toggles"].get(key, policy.DEFAULTS["toggles"].get(key, False)))
           for key in (*policy.TOGGLE_KEYS, "admins_local_only")}
    return dict(break_glass.overlay_toggles(raw))


def _pg_admins_local_only(tx=None) -> bool:
    if tx is None:
        with _store().read.helper() as rtx:
            doc = _repos().policy.current(rtx)
    else:
        doc = _repos().policy.current(tx)
    return bool(doc is not None and doc.admins_local_only)


def _pg_setup_code_fallback_effective(toggles: dict | None = None) -> bool:
    from .enterprise import policy
    tg = _pg_get_toggles() if toggles is None else toggles
    if not bool(tg.get("setup_code_fallback", policy.DEFAULTS["toggles"]["setup_code_fallback"])):
        return False
    local_only = bool(tg.get("admins_local_only", False))
    try:
        with _store().read.helper() as tx:
            admin_count = _repos().users.count_active_admins(tx, local_only=local_only, builtin_only=True)
    except Exception:  # noqa: BLE001 - fail closed: assume an administrator exists
        admin_count = 1
    if admin_count == 0:
        return True
    glass = policy.setup_code_fallback_break_glass()
    return policy.SETUP_CODE_FALLBACK_AFTER_ADMIN if glass is None else glass


def _pg_get_user(user_id: str, tx=None):
    if not isinstance(user_id, str) or not user_id.strip():
        return None
    if tx is None:
        with _store().read.helper() as rtx:
            return _repos().users.get_by_id(rtx, user_id.strip())
    return _repos().users.get_by_id(tx, user_id.strip())


def _pg_get_user_by_username(username: str, tx=None):
    if not isinstance(username, str) or not username.strip():
        return None
    if tx is None:
        with _store().read.helper() as rtx:
            return _repos().users.get_by_username(rtx, username.strip())
    return _repos().users.get_by_username(tx, username.strip())


def _pg_resolve_target_user_optional(req: dict, tx=None):
    uid = req.get("user_id")
    if isinstance(uid, str) and uid.strip():
        return _pg_get_user(uid.strip(), tx=tx)
    uname = req.get("username")
    if isinstance(uname, str) and uname.strip():
        return _pg_get_user_by_username(uname.strip(), tx=tx)
    return None


def _pg_has_second_factor(user_id: str | None, tx=None) -> bool:
    """True when `user_id` has an active second-factor credential in PostgreSQL. Fails closed on store error."""
    if not isinstance(user_id, str) or not user_id.strip():
        return False
    try:
        if tx is None:
            with _store().read.helper() as rtx:
                creds = _repos().credentials.list_meta(rtx, user_id.strip(), state="active")
        else:
            creds = _repos().credentials.list_meta(tx, user_id.strip(), state="active")
    except Exception:  # noqa: BLE001 - fail closed (A4)
        _SECURITY_LOG.warning("setup helper: could not read credentials for %s; counting as enrolled", user_id)
        return True
    return any(c.type != "password" for c in creds)


def _touch_seal(session_id: str) -> None:
    """Renew `auth.session_seal.last_used_at` on sealed requests."""
    if not session_id:
        return
    with _store().write.helper() as tx:
        _repos().sessions.touch_seal(tx, session_id)


def _validate_helper_session(tok, *, renew_seal: bool = False):
    """Validate an enterprise session token through `ctx.begin_user` on the helper read handle."""
    if not isinstance(tok, str) or not tok.strip():
        return None
    token_hash = _sha256_bytes(tok.strip())
    with _store().read.helper() as tx:
        row = _repos().sessions.validate(tx, token_hash)
    if row is not None and row.sealed and renew_seal:
        _touch_seal(row.session_id)
    return row


def _delete_user_sessions_helper(tx, user_id: str, *, except_session_id: str | None = None) -> int:
    """Revoke a user's sessions from the helper write transaction."""
    sess_repo = _repos().sessions
    if hasattr(sess_repo, "delete_user_sessions"):
        return int(sess_repo.delete_user_sessions(tx, user_id, except_session_id=except_session_id))
    from .enterprise.store import errors as store_errors
    try:
        return int(sess_repo.revoke_user(tx, user_id, except_session_id=except_session_id))
    except store_errors.PermissionDenied:
        return 0


def _caller_actor() -> dict[str, str]:
    uid = _CALLER.get("user_id")
    if uid:
        return {"type": "user", "id": str(uid), "name": str(_CALLER.get("username") or "")}
    return {"type": "page"}


def _check(req: dict) -> dict:
    """Base install: returns {}. Enterprise ON: issues a 60 s per-request `auth.code_grant` for BOTH explicit
    setup code AND trusted-computer token success and returns {grant_ref, admin_level, expires_at}."""
    if not _is_enterprise_request():
        return {}
    from .enterprise.store import errors as store_errors
    try:
        toggles = _pg_get_toggles()
        multiuser = bool(toggles.get("multiuser_login"))
        admin_level = _code_grant_admin_level(toggles)
        grant_ref = secrets.token_urlsafe(32)
        ref_hash = _sha256_bytes(grant_ref)
        client = req["client"] if isinstance(req.get("client"), str) else "?"
        with _helper_write_tx() as tx:
            expires_at = _repos().sessions.code_grant_issue(
                tx, ref_hash=ref_hash, client=client, admin_level=admin_level, ttl_s=_CODE_GRANT_TTL_S,
            )
        return {
            "grant_ref": grant_ref,
            "admin_level": bool(admin_level),
            "expires_at": float(expires_at.timestamp()),
        }
    except store_errors.StoreUnavailable:
        if _break_glass_active():
            return {"db_unavailable": True}
        raise


def _code_grant_admin_level(toggles: dict) -> bool:
    """The level of the grant `_check` issues: administrator only when what `_access` accepted for this request
    stands for an administrator. Without multi-user login, or while the setup-code fallback is effective, the code is
    the administrator's credential (I4); otherwise it came with a sealed session, and that session's role decides
    (`_is_builtin_administrator`)."""
    if not bool(toggles.get("multiuser_login")) or _pg_setup_code_fallback_effective(toggles):
        return True
    if bool(_CALLER.get("sealed")) and _is_builtin_administrator(_CALLER.get("role")):
        return True
    row = _CALLER.get("row")
    return row is not None and _builtin_admin_code_suffices(row, toggles)


_RO, _RW = 1, 2
_BREAK_GLASS_OPS = frozenset({
    "trust_add", "trust_enabled", "trust_revoke", "trust_revoke_all",
    "key_set", "key_remove", "passphrase_set",
    "restore_pin", "restore_password", "restore_forget",
})
# I5 (F-002 part) and I16 (F-074): setting, replacing or removing the backup password, opening a backup and the
# backup job need the setup code (or the root command line) even with an administrator's session. This list is the
# one place that choice lives.
# ops that always take the code, whatever session comes with them (revoke-all as session_seals_drop all, F-113)
_CODE_ALWAYS_OPS = frozenset({"backup_password_set", "backup_password_remove", "backup_open",
                              "enterprise_sessions_revoke_all"})
_CODE_ALWAYS_JOBS = frozenset({"backup", "restore"})
# ops outside the permission map and the break-glass list that take the code (or, under multi-user login with the
# fallback off, an administrator's sealed session with it), like the break-glass ops
_CODE_OUTSIDE_MAP_OPS = frozenset({"check", "trust_list", "trust_rename"})
# ops whose own credential _access checks: the session itself (its seal, its factors, PKCE hand-off) or the code
_SELF_OPS = frozenset({
    "session_unseal",
    "session_seals_forget",
    "enterprise_pkce_create_local",
    "enterprise_factor_step_up",
    "enterprise_factor_enrol_begin",
    "enterprise_factor_enrol_confirm",
    "enterprise_factor_revoke",
})
# jobs that need system.features (the map's "job" entry) rather than a permission of their own
_FEATURE_JOBS = frozenset({"apply", "check", "library_rollback", "local_intake_plan", "local_intake_remove",
                           "local_intake_share", "corrections_send", "reader_setup", "port_change"})
CONFIRM_CODE = "this change also needs the setup code (at the Hub: sudo spoolwarden setup-code)"
_SECURITY_CRITICAL_TOGGLES = frozenset({
    "multiuser_login", "setup_code_fallback", "rbac", "local_accounts",
    "ldap_sso", "saml_sso", "oidc_sso", "scim_enabled",
    "mfa_enabled", "mfa_require_admins", "mfa_require_all_local",
    "siem_forwarding", "activity_audit", "allow_legacy_device_tokens",
    "mtls_enabled", "cert_management", "acme_enabled", "admins_local_only",
    # policy.PHISHING_RESISTANT_TOGGLES: refused at save while no provider is phishing-resistant, administrator's
    # once one is
    "require_phishing_resistant_admins", "require_phishing_resistant_all_local",
})
_SECURITY_CRITICAL_SECTIONS = frozenset({
    "sessions", "password", "ldap", "saml", "oidc", "siem", "acme", "network", "devices", "step_up", "sso",
    # the cap on the keys a caller other than the built-in administrator may make: that caller never moves it
    "service_accounts",
})
_ENTERPRISE_OP_PERMS: dict[str, tuple[str, int]] = {
    "enterprise_get": ("enterprise.toggles", _RO),
    "enterprise_policy_set": ("enterprise.toggles", _RW),
    "enterprise_user_op": ("enterprise.users", _RW),
    "enterprise_role_op": ("enterprise.roles", _RW),
    "enterprise_secret_set": ("enterprise.sso", _RW),
    "enterprise_saml_sp_key": ("enterprise.sso", _RW),
    "enterprise_ldap_claim": ("enterprise.sso", _RW),
    "enterprise_mfa_reset": ("enterprise.users", _RW),
    "enterprise_enrol_code_issue": ("enterprise.users", _RW),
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
    "enterprise_sessions_revoke_all": ("enterprise.users", _RW),
    "enterprise_ldap_sync_op": ("enterprise.sso", _RW),
}
_JOB_PERMISSIONS: dict[str, tuple[str, int]] = {
    "backup": ("system.backups", _RW),
    "restore": ("system.backups", _RW),
    # never asked by this name (`_job` refuses it): the restore job with `with_host_files` runs it
    "restore_host_files": ("system.backups", _RW),
    "update": ("system.updates", _RW),
    "rollback": ("system.updates", _RW),
    "report": ("system.logs", _RW),
    "remote_issue": ("system.logs", _RW),
    "station_pair": ("devices.stations", _RW),
    "local_intake_install": ("devices.paired", _RW),
    "library_update": ("spools.inventory", _RW),
}


def _enterprise_subset_violation(op: str, req: dict, caller_role: str) -> str | None:
    from .enterprise import rbac
    action = req.get("action")
    if op == "enterprise_user_op":
        if action == "create":
            target_role = req.get("role") or "viewer"
            if not isinstance(target_role, str) or not _pg_role_is_subset(target_role, caller_role):
                return "cannot create user with role exceeding caller permissions"
            if _is_builtin_administrator(target_role) and not _is_builtin_administrator(caller_role):
                return "only the built-in administrator may assign the administrator role"
        elif action in ("update", "delete", "set_password"):
            target = _pg_resolve_target_user_optional(req)
            if target is not None and not _pg_role_is_subset(target.role_id, caller_role):
                return "cannot manage user whose role exceeds caller permissions"
            if target is not None and not _is_builtin_administrator(caller_role) and _is_builtin_administrator(target.role_id):
                return "only the built-in administrator may manage an account holding the administrator role"
            if action == "update" and req.get("role") is not None:
                new_role = req.get("role")
                if not isinstance(new_role, str) or not _pg_role_is_subset(new_role, caller_role):
                    return "cannot assign role exceeding caller permissions"
                if _is_builtin_administrator(new_role) and not _is_builtin_administrator(caller_role):
                    return "only the built-in administrator may assign the administrator role"
    elif op in ("enterprise_mfa_reset", "enterprise_enrol_code_issue", "enterprise_factor_revoke"):
        target = _pg_resolve_target_user_optional(req)
        if target is not None and not _pg_role_is_subset(target.role_id, caller_role):
            return "cannot manage second factor for user whose role exceeds caller permissions"
        if target is not None and not _is_builtin_administrator(caller_role) and _is_builtin_administrator(target.role_id):
            return "only the built-in administrator may manage an account holding the administrator role"
    elif op == "enterprise_service_account_op":
        if action == "create":
            target_role = req.get("role") or "viewer"
            if not isinstance(target_role, str) or not target_role.strip() or not _pg_role_is_subset(target_role.strip(), caller_role):
                return "cannot create service account with role exceeding caller permissions"
            if not _is_builtin_administrator(caller_role) and _is_builtin_administrator(target_role.strip()):
                return "only the built-in administrator may give a service account the administrator role"
        elif action == "revoke":
            sa_id = req.get("sa_id")
            if isinstance(sa_id, str) and sa_id.strip():
                with _store().read.helper() as tx:
                    sa = next(
                        (item for item in _repos().service_accounts.list_accounts(tx) if item.id == sa_id.strip()),
                        None,
                    )
                if sa is not None and not _pg_role_is_subset(sa.role_id, caller_role):
                    return "cannot revoke service account whose role exceeds caller permissions"
                if sa is not None and not _is_builtin_administrator(caller_role) and (
                    _is_builtin_administrator(sa.role_id)
                    or (not getattr(sa, "owner_id", None) and str(getattr(sa, "created_by", "") or "") == "cli")
                ):
                    # ctx.may_disable_service_account: a key holding the administrator role, or an ownerless key
                    # made at the root command line, is the built-in administrator's
                    return "only the built-in administrator may revoke this service account"
    elif op == "enterprise_role_op":
        raw_id = req.get("id") if req.get("id") is not None else req.get("role_id")
        role_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if action == "delete" and role_id:
            if _pg_get_role(role_id) is not None and not _pg_role_is_subset(role_id, caller_role):
                return "cannot delete role exceeding caller permissions"
            if _pg_get_role(role_id) is not None and not _is_builtin_administrator(caller_role) and _is_builtin_administrator(role_id):
                return "only the built-in administrator may delete the administrator role"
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
                if not _pg_role_is_subset(cand_perms, caller_role):
                    return "cannot create role with permissions exceeding caller permissions"
                if not _is_builtin_administrator(caller_role) and _is_builtin_administrator(role_id):
                    return "only the built-in administrator may create the administrator role"
        elif action == "update" and role_id:
            existing = _pg_get_role(role_id)
            if existing is not None:
                if not _pg_role_is_subset(role_id, caller_role):
                    return "cannot modify role exceeding caller permissions"
                if not _is_builtin_administrator(caller_role) and _is_builtin_administrator(role_id):
                    return "only the built-in administrator may change the administrator role"
                sections = req.get("sections")
                functions = req.get("functions") if "functions" in req else req.get("overrides")
                if (sections is None or isinstance(sections, dict)) and (functions is None or isinstance(functions, dict)):
                    try:
                        merged_sec = dict(existing.sections or {})
                        if sections is not None:
                            for sec, lvl in sections.items():
                                if sec not in rbac.SECTIONS:
                                    raise rbac.RoleError(f"Unknown section: {sec!r}")
                                merged_sec[sec] = rbac._coerce_level(lvl)
                        merged_fn = (
                            rbac._normalize_functions(functions)
                            if functions is not None
                            else dict(existing.functions or {})
                        )
                    except rbac.RoleError as e:
                        raise Refused(400, str(e)) from e
                    cand_perms = {
                        fn: merged_fn.get(fn, merged_sec.get(sec, rbac.NA))
                        for sec, fns in rbac.SECTIONS.items()
                        for fn in fns
                    }
                    if not _pg_role_is_subset(cand_perms, caller_role):
                        return "cannot update role with permissions exceeding caller permissions"
    elif op == "session_seals_drop":
        if req.get("all") is True:
            if not _is_builtin_administrator(caller_role):
                return "only an administrator may drop all session seals"
            return None
        ids = req.get("session_ids")
        if isinstance(ids, list) and ids:
            id_set = {sid.strip() for sid in ids if isinstance(sid, str) and sid.strip()}
            if id_set:
                target_roles: list[str] = []
                with _store().read.helper() as tx:
                    sessions_map = {s.id: s for s in _repos().sessions.list_sessions(tx)}
                    seen_uids: set[str] = set()
                    for sid in id_set:
                        sess = sessions_map.get(sid)
                        if sess is not None and sess.user_id and sess.user_id not in seen_uids:
                            seen_uids.add(sess.user_id)
                            u = _repos().users.get_by_id(tx, sess.user_id)
                            if u is not None and u.role_id:
                                target_roles.append(u.role_id)
                for target_role in target_roles:
                    if not _pg_role_is_subset(target_role, caller_role):
                        return "cannot drop session seal for user whose role exceeds caller permissions"
                    if not _is_builtin_administrator(caller_role) and _is_builtin_administrator(target_role):
                        return "only the built-in administrator may drop the seals of an administrator's session"
    return None


def _pending_restore_carries_enterprise_db(req: dict) -> bool:
    """Whether the restore this job confirms is the built-in administrator's: the upload (the pinned copy in the
    root-only backups folder, the hash the request names; decrypted with the pinned password when it is encrypted)
    carries `enterprise/spoolwarden.dump`, or, on a Hub with Enterprise on, its result drops Enterprise (the settings
    file it puts back, `etc/filament-kit/config.xml` or else `config.json`, or the manifest's module list, has no
    `enterprise`; the restore replaces etc/filament-kit and runs `modules apply`). Anything that cannot be read or
    does not match counts as needing the built-in administrator (fail closed)."""
    from . import backup, backup_io as bio
    try:
        p = backup.pending()
        sha = req.get("sha256")
        if not isinstance(sha, str) or not bio.is_file(p) or not hmac.compare_digest(bio.sha256_file(p), sha):
            return True
        if bio.is_encrypted(p):
            pw_path = backup.backups_dir() / backup.PENDING_PASSWORD
            pw = bio.read_bytes(pw_path, 4 * backup.MAX_PASSWORD_LEN + 16).decode("utf-8")
            with bio.scratch_dir(backup.backups_dir(), ".gate-dec-") as scratch:
                dec = scratch / "backup.zip"
                bio.decrypt_file(p, dec, pw)
                return _restore_zip_needs_builtin(dec)
        return _restore_zip_needs_builtin(p)
    except Exception:  # noqa: BLE001 - unreadable, damaged or swapped: fail closed
        return True


def _restore_zip_needs_builtin(path) -> bool:
    """The checked zip at `path` (root-only): carries the Enterprise dump, or would leave Enterprise off here."""
    import json
    from . import backup, backup_io as bio
    m = backup.verify(path)
    if m.enterprise_db is not None:
        return True
    if not _enterprise_enabled():
        return False
    if "enterprise" not in (m.modules or []):
        return True
    names = {(i.root, i.path) for i in m.files}
    with bio.open_zip(path) as zf:
        if ("etc/filament-kit", "config.xml") in names:
            with bio.member(zf, "files/etc/filament-kit/config.xml") as fh:
                cfg = bio.parse_statexml(fh.read(16 * 2**20), "config")
        elif ("etc/filament-kit", "config.json") in names:
            with bio.member(zf, "files/etc/filament-kit/config.json") as fh:
                cfg = json.loads(fh.read(16 * 2**20).decode("utf-8"))
        else:
            return True                     # no settings file: the restore leaves none, so Enterprise goes off
    return "enterprise" not in modules.enabled(cfg if isinstance(cfg, dict) else {})


# Map ops that are the built-in administrator's whatever they are asked to do (key material, identity mapping, all
# sessions). The break-glass-class ops (_BREAK_GLASS_OPS: keys, passphrase, restore pin/password/forget, trusted
# computers) reach the same predicate through `_admin_session`. The SCIM token is set through enterprise_secret_set.
# Everything not named here or in `_enterprise_requires_admin` is plain RBAC with the subset rules and the window
# (delegated administration: users, roles, service accounts, MFA resets, enrolment codes, other users' factors,
# per-user session drops, the LDAP sync pass, non-critical policy).
_BUILTIN_ADMIN_OPS = frozenset({
    "enterprise_secret_set", "enterprise_saml_sp_key",
    "cert_upload", "cert_ca_bundle", "cert_csr", "cert_renew_self", "cert_acme_renew",
    "backup_password_set", "backup_password_remove", "backup_open",
    "enterprise_ldap_claim",
    "enterprise_sessions_revoke_all",
})


def _touches_builtin_administrator_role(op: str, req: dict) -> bool:
    """Creating an account with, assigning, or editing the built-in `administrator` role. A custom role holding
    every permission passes the subset rule against `administrator`, so without this it could make anyone the
    built-in administrator and route around every other gate."""
    def _is_admin_role_id(val) -> bool:
        return isinstance(val, str) and val.strip().lower() == "administrator"

    action = req.get("action")
    if op == "enterprise_user_op" and action in ("create", "update"):
        return _is_admin_role_id(req.get("role"))
    if op == "enterprise_service_account_op" and action == "create":
        return _is_admin_role_id(req.get("role"))
    if op == "enterprise_role_op" and action in ("create", "update", "delete"):
        return _is_admin_role_id(req.get("id") if req.get("id") is not None else req.get("role_id"))
    return False


def _target_roles(op: str, req: dict) -> list[str]:
    """The roles of the accounts (or service keys) an op acts on, for the assurance floors; [] when it acts on none."""
    if op == "enterprise_user_op" and req.get("action") not in ("update", "delete", "set_password"):
        return []
    if op in ("enterprise_user_op", "enterprise_mfa_reset", "enterprise_enrol_code_issue", "enterprise_factor_revoke"):
        target = _pg_resolve_target_user_optional(req)
        return [target.role_id] if target is not None else []
    if op == "session_seals_drop" and req.get("all") is not True:
        ids = {s for s in (req.get("session_ids") or []) if isinstance(s, str) and s}
        out: list[str] = []
        with _store().read.helper() as tx:
            for sess in _repos().sessions.list_sessions(tx):
                if sess.id in ids and sess.user_id:
                    u = _repos().users.get_by_id(tx, sess.user_id)
                    if u is not None:
                        out.append(u.role_id)
        return out
    if op == "enterprise_service_account_op" and req.get("action") == "revoke":
        sa_id = req.get("sa_id")
        with _store().read.helper() as tx:
            sa = next((a for a in _repos().service_accounts.list_accounts(tx) if a.id == sa_id), None)
        return [sa.role_id] if sa is not None else []
    return []


def _row_principal(row) -> dict:
    """The caller a helper-validated session stands for, as `policy_eval.floor_ok` measures it."""
    return {"kind": "user", "aal": int(getattr(row, "aal", 0) or 0),
            "auth_method": str(getattr(row, "auth_method", "") or "")}


def _floor_refusal(pol: dict, key: str) -> str:
    return f"this needs a sign-in at assurance level {(pol.get('sessions') or {}).get(key, 1)} ({key})"


def _needs_admin_function_floor(op: str, req: dict) -> bool:
    """Whether a session's op is held to the administrator floor whether or not it names an account: every op inside
    the recent-proof window, and every write that needs RW on an admin-class function (`enterprise.*`, `system.*`,
    `devices.paired`). The read actions of the window's ops are no writes."""
    from .enterprise import rbac
    if _needs_fresh_proof(op, req):
        return True
    if req.get("action") in _FRESH_PROOF_READ_ACTIONS.get(op, frozenset()):
        return False
    if op == "job":
        perm = _JOB_PERMISSIONS.get(req.get("name"), _ENTERPRISE_OP_PERMS["job"])
    else:
        perm = _ENTERPRISE_OP_PERMS.get(op)
    return perm is not None and rbac.is_admin_permissions({perm[0]: perm[1]})


def _manage_floor_violation(op: str, req: dict, row) -> str | None:
    """The assurance floors of a session's op (`policy_eval.floor_ok`): an op inside the window or one that needs RW
    on an admin-class function meets `admin_function`, target or not; each account it acts on is besides a write on
    another account (`manage`, with the target's class). None when the floors are met."""
    from .enterprise.auth import policy_eval
    roles = _target_roles(op, req)
    if not roles and not _needs_admin_function_floor(op, req):
        return None
    pol = _pg_load_policy()
    who = _row_principal(row)
    if not policy_eval.floor_ok(who, "admin_function", pol):
        return _floor_refusal(pol, "admin_min_aal")
    for role_id in roles:
        target_admin = _pg_role_is_admin(role_id)
        if not policy_eval.floor_ok(who, "manage", pol, target_admin=target_admin):
            # every write on another account needs the administrator floor, whatever the target's class
            return _floor_refusal(pol, "admin_min_aal")
    return None


# Nobody manages their own account through the administrator path: password, factors, unlock,
# role, active. Own changes go through the self-service path with the current factor; revoking one's own sessions
# stays allowed. Root's command line is the recovery.
OWN_ACCOUNT_CODE = "own_account_self_service"


def _own_account_violation(op: str, req: dict, row) -> None:
    if op == "enterprise_user_op":
        action = req.get("action")
        if action not in ("update", "delete", "set_password"):
            return
        if action == "update" and all(req.get(k) is None for k in ("role", "active", "enabled",
                                                                      "must_change_password")):
            return                          # one's own name or e-mail address: not a security attribute
    elif op not in ("enterprise_mfa_reset", "enterprise_enrol_code_issue"):
        return
    target = _pg_resolve_target_user_optional(req)
    if target is not None and row is not None and target.id == row.user_id:
        raise Refused(403, "your own account is changed on your account page (with your current password or "
                           "second factor), not through user management", code=OWN_ACCOUNT_CODE)


_RECHECK_OPS = frozenset({
    "enterprise_user_op", "enterprise_mfa_reset", "enterprise_enrol_code_issue", "enterprise_factor_revoke",
    "session_seals_drop", "enterprise_service_account_op",
})


def _arm_recheck(op: str, req: dict, row) -> None:
    """Note the decision `_access` took for a session acting on other accounts, for `_recheck_in_tx`."""
    if op not in _RECHECK_OPS or row is None:
        return
    if op == "session_seals_drop" and req.get("all") is True:
        return
    if req.get("action") in ("list", "accounts"):
        return
    _AUTHZ_RECHECK.set((op, dict(req), row.user_id, row.role_id, _row_principal(row)))


def _recheck_in_tx(tx, op: str, req: dict, caller_id: str, caller_role: str, caller: dict) -> None:
    """Authorize again inside the op's own write transaction (authorize first, then change), on rows held FOR SHARE: the
    caller's account (still active, still the role `_access` judged) and every target account, whose role must still
    be a subset of the caller's, not the built-in administrator's (unless the caller is), and within the assurance
    floor. A demotion, a role change or a disable that committed after `_access` is seen here, and nothing changes;
    one that comes later waits for this transaction."""
    from .enterprise import rbac
    users_repo, sessions_repo = _repos().users, _repos().sessions
    target_ids: list[str] = []
    target_role_ids: list[str] = []
    if op == "session_seals_drop":
        target_ids = sessions_repo.user_ids_of_sessions(tx, [s for s in (req.get("session_ids") or [])
                                                              if isinstance(s, str)])
    elif op == "enterprise_service_account_op":
        sa_id = req.get("sa_id")
        if req.get("action") == "revoke":
            sa = next((a for a in _repos().service_accounts.list_accounts(tx) if a.id == sa_id), None)
            if sa is not None:
                target_role_ids.append(sa.role_id)
        elif req.get("action") == "create":
            target_role_ids.append(str(req.get("role") or "viewer").strip())
    else:
        uid = req.get("user_id")
        if not (isinstance(uid, str) and uid.strip()) and isinstance(req.get("username"), str):
            rec = users_repo.get_by_username(tx, req["username"].strip()) if hasattr(users_repo, "get_by_username") \
                else None
            uid = rec.id if rec is not None else None
        if isinstance(uid, str) and uid.strip():
            target_ids = [uid.strip()]
        if op == "enterprise_user_op" and req.get("role") is not None:
            target_role_ids.append(str(req.get("role")).strip())
    held = users_repo.lock_for_share(tx, [caller_id, *target_ids])
    me = held.get(caller_id)
    if me is None or not me[1] or me[0] != caller_role:
        raise Refused(403, "your account or role changed while this was being decided; nothing was changed")
    for tid in target_ids:
        if tid in held:
            target_role_ids.append(held[tid][0])

    def perms(role_id: str) -> dict[str, int] | None:
        rec = _repos().roles.get_role(tx, role_id)
        return _role_effective_perms(rec) if rec is not None else None

    mine = perms(caller_role)
    if mine is None:
        raise Refused(403, "your role changed while this was being decided; nothing was changed")
    from .enterprise.auth import policy_eval
    builtin = _is_builtin_administrator(caller_role)
    pol = _pg_load_policy(tx)
    if any(target_role_ids) and not policy_eval.floor_ok(caller, "admin_function", pol):
        raise Refused(403, _floor_refusal(pol, "admin_min_aal"))
    for role_id in target_role_ids:
        if not role_id:
            continue
        if not builtin and _is_builtin_administrator(role_id):
            raise Refused(403, "only the built-in administrator may manage an account holding the administrator role")
        theirs = perms(role_id)
        if theirs is None or not all(int(theirs.get(fn, 0)) <= int(mine.get(fn, 0)) for fn in theirs):
            raise Refused(403, "cannot manage an account whose role exceeds your permissions")
        target_admin = rbac.is_admin_permissions(theirs)
        if not policy_eval.floor_ok(caller, "manage", pol, target_admin=target_admin):
            raise Refused(403, _floor_refusal(pol, "admin_min_aal"))


def _enterprise_requires_admin(op: str, req: dict) -> bool:
    if op == "session_seals_drop" and req.get("all") is True:
        return True
    # a restore that puts back the Enterprise database (accounts, roles, credentials, the audit trail): the built-in
    # administrator only; a zip with no Enterprise dump keeps plain RBAC (system.backups RW)
    if op == "job" and req.get("name") == "restore":
        # this Hub's host-bound files (database.xml, TLS keys, mTLS files, the setup code, the spools) come back only
        # on the built-in administrator's word
        return req.get("with_host_files") is True or _pending_restore_carries_enterprise_db(req)
    if op == "job" and req.get("name") == "restore_host_files":
        return True
    if op in _BUILTIN_ADMIN_OPS:
        return True
    if op in ("module", "mode", "apply") and _drops_enterprise(op, req):
        return True
    if _touches_builtin_administrator_role(op, req):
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
    cur_toggles = _pg_get_toggles()
    return any(
        k in _SECURITY_CRITICAL_TOGGLES
        and (
            v != bool(cur_toggles.get(k))
            or (k == "rbac" and v is False)
            or (k == "setup_code_fallback" and v is True)
        )
        for k, v in toggles_upd.items()
    )


def _builtin_admin_code_suffices(row, toggles: dict) -> bool:
    """Whether a local built-in administrator's Hub browser session, without a seal, together with the setup code the
    helper checks in the same request, passes for the ops only the built-in administrator may do (the owner's rule /
    RC-6): only for a local built-in administrator's Hub browser session (`auth_method == "local"` and
    `kind == "browser"`) with no enrolled second factor while policy asks no second factor of administrators
    (`mfa_require_admins` and `mfa_require_all_local` both off). RC-6 never applies to an account that has an
    enrolled second factor. The code proves presence at the Hub, the session the identity; it seals nothing and never
    moves `auth_time`. Once the account has an enrolled second factor or policy asks a second factor of
    administrators, a seal is needed (or root turns the setup-code fallback on)."""
    from .enterprise import policy
    if (row is None or row.restrictions or not _is_builtin_administrator(row.role_id)
            or row.auth_method != "local" or row.kind != "browser"):
        return False
    has_2fa = getattr(row, "has_second_factor", None)
    if has_2fa is None:
        uid = getattr(row, "user_id", None)
        if uid and _pg_has_second_factor(uid):
            return False
    elif bool(has_2fa):
        return False
    defaults = policy.DEFAULTS["toggles"]
    return not any(bool(toggles.get(k, defaults[k])) for k in ("mfa_require_admins", "mfa_require_all_local"))


def _admin_session(tok, toggles: dict | None = None) -> bool:
    """A live enterprise session of an active built-in administrator that this helper sealed, or one without a seal
    where `_builtin_admin_code_suffices`: what the code must come with when the fallback is off (the caller checks the
    code). Validated once via `ctx.begin_user`; a seal's `last_used_at` is renewed (F-084). Its ops are the built-in
    administrator's, so a session below the administrator floor is refused 403."""
    from .enterprise.auth import policy_eval
    row = _validate_helper_session(tok, renew_seal=False)
    if row is None or row.restrictions:
        return False
    if not _is_builtin_administrator(row.role_id):
        return False
    if not row.sealed and not _builtin_admin_code_suffices(row, _pg_get_toggles() if toggles is None else toggles):
        return False
    pol = _pg_load_policy()
    if not policy_eval.floor_ok(_row_principal(row), "admin_function", pol):
        raise Refused(403, _floor_refusal(pol, "admin_min_aal"))
    if row.sealed:
        _touch_seal(row.session_id)
    _CALLER.update(
        user_id=row.user_id,
        username=row.username,
        role=row.role_id,
        session_id=row.session_id if row.sealed else "",        # never from an unsealed session (F-090)
        sealed=row.sealed,
        admin_class=row.role_admin_class,
        row=row,
    )
    return True


def _drops_enterprise(op: str, req: dict) -> bool:
    """True when this `module` or `mode` request would leave Enterprise off while it is on now. `apply` (and the
    `apply` job) only carries out the saved choice, so it drops Enterprise only when the saved choice already has it
    off; then the request is no Enterprise request and its own rules apply. A request that cannot be read as a change
    counts as one that drops it (fail closed)."""
    try:
        cfg = config.load()
        on = modules.enabled(cfg)
        if "enterprise" not in on:
            return False
        if op == "module":
            name, want = req.get("name"), req.get("on")
            if name not in modules.MODULES or not isinstance(want, bool):
                return True
            if (name in on) == want:
                return False
            chosen, _notes = modules.toggle(on, name)
            return "enterprise" not in chosen
        if op == "mode":
            mode = modules.canonical_mode(req.get("mode"))
            if mode not in modules.MODES:
                return True
            return "enterprise" not in modules.enabled(modules.set_mode(cfg, mode, say=None))
    except Exception:  # noqa: BLE001 - an unreadable request or setting is treated as dropping Enterprise
        return True
    return False


# A sealed session is only as fresh as the last factor the helper itself verified for it (`auth.session.auth_time`).
# The ops below change who may do what, or how the Hub is secured, so they take a session whose factor is younger
# than `sessions.root_op_max_age_s` (0: no limit), or a setup code checked in the same request; a seal renewal
# (`touch_seal`) never moves `auth_time`. The read-only actions of those ops are not changes.
_FRESH_PROOF_OPS = frozenset({
    "enterprise_policy_set", "enterprise_user_op", "enterprise_role_op", "enterprise_secret_set",
    "enterprise_saml_sp_key", "enterprise_ldap_claim", "enterprise_mfa_reset", "enterprise_enrol_code_issue",
    "enterprise_service_account_op", "enterprise_factor_revoke", "enterprise_sessions_revoke_all",
    "enterprise_ldap_sync_op", "session_seals_drop", "enterprise_change_password",
    "cert_renew_self", "cert_csr", "cert_upload", "cert_ca_bundle", "cert_acme_renew",
    # device credentials: a pairing opened, a local-intake token set or removed
    "station_pairing", "local_intake_token_set", "local_intake_token_remove",
})
_FRESH_PROOF_READ_ACTIONS: dict[str, frozenset] = {
    "enterprise_user_op": frozenset({"list"}),
    "enterprise_role_op": frozenset({"list"}),
    "enterprise_service_account_op": frozenset({"list"}),
    "enterprise_ldap_sync_op": frozenset({"accounts"}),
}
# jobs that change the installed software (system.updates RW) or create device credentials (a Weigh Station paired,
# the local label reader installed with its token); settings, other modules and report download are not in the window
_FRESH_PROOF_JOBS = frozenset({"update", "rollback", "station_pair", "local_intake_install"})


def _needs_fresh_proof(op: str, req: dict) -> bool:
    if op in ("module", "mode", "apply"):
        return _drops_enterprise(op, req)
    if op == "job" and req.get("name") in _FRESH_PROOF_JOBS:
        return True
    if op == "job" and req.get("name") == "restore" and req.get("with_host_files") is True:
        return True
    if op == "job" and req.get("name") == "apply":
        return _drops_enterprise("apply", req)
    if op not in _FRESH_PROOF_OPS:
        return False
    return req.get("action") not in _FRESH_PROOF_READ_ACTIONS.get(op, frozenset())


def _root_op_max_age_s() -> int:
    """`sessions.root_op_max_age_s` of the policy in force; the store being down raises (no answer is no pass)."""
    from .enterprise import policy
    default = int(policy.DEFAULTS["sessions"]["root_op_max_age_s"])
    sess = _pg_load_policy().get("sessions") or {}
    try:
        return int(sess.get("root_op_max_age_s", default))
    except (TypeError, ValueError):
        return default


def _session_proof_fresh(row, max_age_s: int) -> bool:
    if max_age_s <= 0:
        return True
    at = getattr(row, "auth_time", None)
    if not isinstance(at, datetime):
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return 0 <= (_utc_now() - at).total_seconds() <= max_age_s


def _step_up_options() -> list[dict]:
    """The helper's own second factors, as the Hub page's step-up prompt lists them."""
    from .enterprise.auth import registry
    registry.ensure_builtins_loaded()
    out = []
    for prov in registry.all_providers():
        kind = str(getattr(prov.kind, "value", prov.kind) or "")
        if "second" not in prov.roles or getattr(prov, "verifier", "") != "helper" or kind == "knowledge":
            continue
        out.append({
            "provider_id": prov.id,
            "kind": kind,
            "phishing_resistant": bool(prov.phishing_resistant),
            "label_key": prov.ui.label_key,
            "prompt_key": prov.ui.prompt_key,
            "input_kind": prov.ui.input_kind,
            "fields": list(prov.ui.fields),
        })
    return out


def _step_up_refused(max_age_s: int) -> Refused:
    return Refused(403, "step_up_required", code="step_up_required", required_aal=SEAL_MIN_AAL,
                   max_age_s=int(max_age_s), pending_ref="", options=_step_up_options())


def _fresh_or_code(row, op: str, req: dict) -> bool:
    """For a sealed session that passed every other check: True when it may go on without the code (no fresh proof
    needed, or its factor is fresh enough). False when a setup code in this request is to stand in as the proof.
    Raises 403 `step_up_required` when neither is there."""
    if not _needs_fresh_proof(op, req):
        return True
    max_age = _root_op_max_age_s()
    if _session_proof_fresh(row, max_age):
        return True
    code = req.get("code")
    if isinstance(code, str) and code.strip() and not code.startswith(trusted.PREFIX):
        return False
    if op == "enterprise_ldap_sync_op" and isinstance(req.get("grant_ref"), str) and req["grant_ref"].strip():
        return False
    raise _step_up_refused(max_age)         # the caller stays named, for the refusal's event


# The caller as _access resolved it from root-held state (ctx.begin_user + auth.session_seal), for the handlers:
# caller-bound fields (an owner, the session a password change keeps) come from here, never from the request (F-090).
_CALLER: dict = {}


# Enterprise-OFF base-install event path (Plan Review 2 change 1):
# The helper unit may not write the service user's state folder (ProtectSystem=strict), so when Enterprise is OFF
# the security events it raises go back in its reply ("events") for the kit server to store and forward
# (store_reply_events), and each is also a journal line of this root unit, which the kit server cannot remove
# (F-006, I4). Every event raised while it answers a base-install request takes that way (`handle` gives this
# process an event_sink.ReplySink, F-072); the kit server takes the security kinds (event_kinds.SECURITY_KINDS:
# settings changes too), and logs any other.
# On the Enterprise-ON path, ReplySink is bypassed and events go directly through `tx.event(...)` -> `api.event_append`
# (spooled via `audit_spool.spool_event(..., source="root")` when the database is unreachable), with NO `"events"`
# key in replies.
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


def _event_severity(kind: str, severity: str | None = None) -> str:
    if severity:
        return severity
    from . import event_kinds
    k = event_kinds.get(kind)
    return k.severity if k is not None else "info"


def _event_condition(kind: str, subject: dict, condition: tuple[str, str] | None = None):
    if condition is not None:
        return condition
    from . import event_kinds
    k = event_kinds.get(kind)
    if k is None or k.condition is None:
        return None
    ck = event_kinds.condition_key(k, str(subject.get("id") or ""))
    if not ck:
        return None
    state = "raised" if k.condition == event_kinds.RAISES else "cleared"
    return (ck, state)


def _spool_root_event(
    kind: str,
    subject: dict,
    clean: dict[str, str],
    actor: dict,
    *,
    severity: str,
    condition=None,
) -> None:
    try:
        from .enterprise.store import audit_spool
        audit_spool.spool_event(
            kind=kind,
            severity=severity,
            subject=subject,
            actor=actor,
            data=clean,
            condition=condition,
            source="root",
        )
    except Exception:  # noqa: BLE001 - journal line already written; never crash the request
        log.exception("setup helper: could not spool root event %s", kind)


def _helper_event(
    kind: str,
    subject: dict,
    data: dict,
    actor: dict,
    *,
    severity: str | None = None,
    condition: tuple[str, str] | None = None,
    has_state_change: bool = False,
) -> None:
    """Emit a helper event: via `_reply_event` (ReplySink / reply JSON) when Enterprise is OFF, or directly via
    `tx.event(...)` -> `api.event_append` (spooled via `audit_spool.spool_event(..., source="root")` when DB is
    unreachable) when Enterprise is ON."""
    clean = {k: str(v) for k, v in (data or {}).items() if v is not None}
    subj = {"type": subject} if isinstance(subject, str) else dict(subject or {"type": "hub"})
    act = dict(actor or {"type": "page"})
    if not _is_enterprise_request():
        _reply_event(kind, subj, clean, act)
        return
    _SECURITY_LOG.warning("setup helper: event %s %s", kind, " ".join(f"{k}={v}" for k, v in sorted(clean.items())))
    sev = _event_severity(kind, severity)
    cond = _event_condition(kind, subj, condition)
    active_tx = _ACTIVE_TX.get()
    if active_tx is not None:
        active_tx.event(kind, subj, act, clean, severity=sev, condition=cond, has_state_change=has_state_change)
        return
    try:
        with _store().write.helper() as tx:
            tx.event(kind, subj, act, clean, severity=sev, condition=cond, has_state_change=False)
    except Exception:  # noqa: BLE001 - DB unreachable: spool under root source
        _spool_root_event(kind, subj, clean, act, severity=sev, condition=cond)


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
    _helper_event(
        "auth.setup_code_used",
        {"type": "hub", "id": "setup_code"},
        {"op": str(op), "ip": req["client"] if isinstance(req.get("client"), str) else "?", "reason": reason},
        {"type": "page"},
        severity="bad",
    )


def _has_admin_code_grant(grant_ref: str, client=None) -> bool:
    """True when `grant_ref` names a live, unexpired `auth.code_grant` row with `admin_level = true` that was issued
    to this request's client (the address the code was typed from): a grant does not travel to another client."""
    if not isinstance(grant_ref, str) or not grant_ref.strip():
        return False
    ref_hash = _sha256_bytes(grant_ref)
    with _store().read.helper() as tx:
        return _repos().sessions.code_grant_admin_level(
            tx, ref_hash, client if isinstance(client, str) else "?",
        ) is True


def _code_only_limits(op, req: dict) -> None:
    """The setup code alone never gets around a local account's second factor (the owner's MFA rule, limit 2): it
    sets no authenticator, and it neither resets the second factor nor sets the password of an account that has one."""
    if op in (
        "enterprise_factor_revoke",
        "enterprise_factor_enrol_begin",
        "enterprise_factor_enrol_confirm",
        "enterprise_enrol_code_issue",
        "enterprise_pkce_create_local",
        "enterprise_factor_step_up",
    ):
        raise Refused(401, "enterprise session required")
    if op == "enterprise_mfa_reset" or (op == "enterprise_user_op" and req.get("action") == "set_password"):
        target = _pg_resolve_target_user_optional(req)
        if target is not None and _pg_has_second_factor(target.id):
            raise Refused(403, "the setup code cannot reset the second factor or the password of an account that "
                               "has one; sign in as an administrator, or at the Hub: sudo spoolwarden enterprise "
                               "reset-mfa / reset-password")


def _access(req: dict) -> None:
    """Enterprise session, or the code, or a trusted computer's token in its place. A token that doesn't work counts
    against no lockout: 256 random bits are out of a guesser's reach, and a revoked browser's owner shouldn't be
    locked out for it.

    Under multi-user login a session counts here only when this helper sealed it (`ctx.begin_user().sealed`: browser
    session at `aal >= SEAL_MIN_AAL` with all recorded credentials still active, I15). Any other valid session (SSO,
    the kit API, password-only AAL-1) is no login here once the fallback is off, code or not (F-084); while the
    fallback is effective it needs the code as well. The code alone stands in for a login only while
    `_pg_setup_code_fallback_effective` allows it (I4). `req` is the normalised request (`normalise`); the caller it
    resolves is left in `_CALLER` for the handlers."""
    op = req.get("op")
    code = req.get("code")
    ent_tok = req.get("enterprise_session")
    if op not in _BREAK_GLASS_OPS | _CODE_OUTSIDE_MAP_OPS | _SELF_OPS | set(_ENTERPRISE_OP_PERMS):
        raise Refused(500, "this operation has no access rule")      # a new op must be classified first (P6)
    if op == "job" and req.get("name") not in _FEATURE_JOBS | set(_JOB_PERMISSIONS):
        raise Refused(400, "no such job")
    ent_on = _is_enterprise_request()
    multiuser = False
    toggles: dict = {}
    if ent_on:
        from .enterprise.store import errors as store_errors
        try:
            toggles = _pg_get_toggles()
            multiuser = bool(toggles.get("multiuser_login"))
        except store_errors.StoreUnavailable:
            if not _break_glass_active():
                raise
            toggles = {}
            multiuser = False
        if multiuser and isinstance(code, str) and code.startswith(trusted.PREFIX):
            raise Refused(401, "a trusted computer does not stand in for a login under multi-user login: sign in",
                          trust_gone=True)
    confirmed = False
    if op == "session_unseal":
        # the kit server's sign-out: holding the session's own token is the proof, and the request names no other
        # session; root checks the token is a live session (ctx.begin_user), and that session's seal is all that
        # goes, which gives nothing
        if isinstance(ent_tok, str) and ent_tok.strip():
            row = _validate_helper_session(ent_tok.strip(), renew_seal=False)
            if row is not None:
                _CALLER.update(user_id=row.user_id, username=row.username, role=row.role_id,
                               session_id=row.session_id, sealed=row.sealed, row=row)
                return
        raise Refused(403, "only the session itself may drop its seal")
    if op == "session_seals_forget":
        # F-113: a seal goes with its own session's token; any other seal, or every seal, with the code (or at the
        # root command line)
        ids = req.get("session_ids") or []
        if req.get("all") is not True and isinstance(ent_tok, str) and ent_tok.strip() and ids:
            row = _validate_helper_session(ent_tok.strip(), renew_seal=False)
            if row is not None and row.sealed and set(ids) == {row.session_id}:
                return
        if not isinstance(code, str) or not code.strip() or code.startswith(trusted.PREFIX):
            raise Refused(403, "dropping another session's seal needs the setup code", field="code")
        # every seal, or any list of other sessions' seals (which can name every one), as session_seals_drop all:
        # under multi-user login with the fallback off the code comes with the built-in administrator's sealed session
        if multiuser and not _pg_setup_code_fallback_effective(toggles):
            if not _admin_session(ent_tok, toggles):
                raise Refused(403, "dropping other sessions' seals needs the built-in administrator's session with "
                                   "the setup code")
            confirmed = True
        _check_code(code, req.get("client"))
        if multiuser:
            _emit_code_used(op, req, "confirm" if confirmed else "code_only")
        return
    if op in (
        "enterprise_pkce_create_local",
        "enterprise_factor_step_up",
        "enterprise_factor_enrol_begin",
        "enterprise_factor_enrol_confirm",
    ):
        row = _validate_helper_session(ent_tok, renew_seal=True)
        if row is None:
            raise Refused(401, "enterprise session required")
        _CALLER.update(
            user_id=row.user_id,
            username=row.username,
            role=row.role_id,
            session_id=row.session_id,
            sealed=row.sealed,
            admin_class=row.role_admin_class,
            row=row,
        )
        return
    if op == "enterprise_factor_revoke":
        if isinstance(code, str) and code.startswith(trusted.PREFIX):
            raise Refused(403, "trusted browser token cannot be used to revoke a factor")
        row = _validate_helper_session(ent_tok, renew_seal=False)
        if row is None:
            raise Refused(401, "enterprise session required")
        target = _pg_resolve_target_user_optional(req)
        target_uid = target.id if target is not None else (req.get("user_id") or row.user_id)
        if target_uid == row.user_id:
            if row.sealed:
                _touch_seal(row.session_id)
            _CALLER.update(
                user_id=row.user_id,
                username=row.username,
                role=row.role_id,
                session_id=row.session_id,
                sealed=row.sealed,
                admin_class=row.role_admin_class,
                row=row,
                self_revoke=True,
            )
            return
        # Revoking another user's factor requires enterprise.users RW + subset (and sealed session or fallback confirm)
        if row.restrictions:
            raise Refused(403, "restricted session cannot manage another user's factors")
        rbac_on = bool(toggles.get("rbac"))
        fallback_allowed = _pg_setup_code_fallback_effective(toggles)
        denied = None
        if not rbac_on:
            if not _is_builtin_administrator(row.role_id):
                denied = "administrator role required"
        else:
            if not _pg_role_allows(row.role_id, "enterprise.users", _RW):
                denied = f"role {row.role_id!r} is not permitted to perform {op}"
            else:
                denied = _enterprise_subset_violation(op, req, row.role_id)
        if denied is None:
            denied = _manage_floor_violation(op, req, row)
        if denied is not None:
            raise Refused(403, denied)
        _arm_recheck(op, req, row)
        if row.sealed:
            _touch_seal(row.session_id)
        _CALLER.update(
            user_id=row.user_id,
            username=row.username,
            role=row.role_id,
            session_id=row.session_id if row.sealed else "",
            sealed=row.sealed,
            admin_class=row.role_admin_class,
            row=row,
            self_revoke=False,
        )
        if row.sealed:
            if _fresh_or_code(row, op, req):
                return
            _check_code(code, req.get("client"))
            _emit_code_used(op, req, "confirm")
            return
        if not fallback_allowed and not _builtin_admin_code_suffices(row, toggles):
            raise Refused(401, "this sign-in was not confirmed by the Hub: sign in again on this page")
        if not isinstance(code, str) or not code.strip():
            raise Refused(403, CONFIRM_CODE, field="code")
        _check_code(code, req.get("client"))
        _emit_code_used(op, req, "unsealed_session")
        return
    elif op not in _BREAK_GLASS_OPS and op in _ENTERPRISE_OP_PERMS and multiuser:
        rbac_on = bool(toggles.get("rbac"))
        fallback_allowed = _pg_setup_code_fallback_effective(toggles)
        # F-113: dropping every seal needs the code (or the root command line), whatever session comes with it
        code_always = (op in _CODE_ALWAYS_OPS or (op == "job" and req.get("name") in _CODE_ALWAYS_JOBS)
                       or (op == "session_seals_drop" and req.get("all") is True))
        if isinstance(ent_tok, str) and ent_tok.strip():
            row = _validate_helper_session(ent_tok.strip(), renew_seal=False)
            if row is not None:
                _own_account_violation(op, req, row)
            if row is not None and not row.restrictions:
                denied = None
                if not rbac_on:
                    if not _is_builtin_administrator(row.role_id):
                        denied = "administrator role required"
                else:
                    fn_key, need_level = (
                        _JOB_PERMISSIONS.get(req.get("name"), _ENTERPRISE_OP_PERMS["job"])
                        if op == "job"
                        else _ENTERPRISE_OP_PERMS[op]
                    )
                    if not _pg_role_allows(row.role_id, fn_key, need_level):
                        denied = f"role {row.role_id!r} is not permitted to perform {op}"
                    elif _enterprise_requires_admin(op, req) and not _is_builtin_administrator(row.role_id):
                        denied = "administrator role required for security-critical policy or secret changes"
                    elif op in (
                        "enterprise_user_op",
                        "enterprise_mfa_reset",
                        "enterprise_enrol_code_issue",
                        "enterprise_role_op",
                        "enterprise_service_account_op",
                        "session_seals_drop",
                    ):
                        denied = _enterprise_subset_violation(op, req, row.role_id)
                if denied is None:
                    denied = _manage_floor_violation(op, req, row)
                if denied is None:
                    _arm_recheck(op, req, row)
                    # the session id only from the seal (root-held), never from an unsealed session (F-090)
                    if row.sealed:
                        _touch_seal(row.session_id)
                    _CALLER.update(
                        user_id=row.user_id,
                        username=row.username,
                        role=row.role_id,
                        session_id=row.session_id if row.sealed else "",
                        sealed=row.sealed,
                        admin_class=row.role_admin_class,
                        row=row,
                    )
                    if row.sealed and not code_always and _fresh_or_code(row, op, req):
                        return
                    if not row.sealed and not fallback_allowed and not _builtin_admin_code_suffices(row, toggles):
                        # F-084: with the fallback off the code does not make an unsealed record a login, except
                        # a local built-in administrator's browser session while policy asks no second factor of
                        # administrators: the code below is then checked as for any unsealed session
                        raise Refused(401, "this sign-in was not confirmed by the Hub: sign in again on this page")
                    # a sealed session with an op that always needs it, or (fallback on) an unsealed one: the code
                    if op == "enterprise_ldap_sync_op" and isinstance(req.get("grant_ref"), str) and req["grant_ref"].strip():
                        if _has_admin_code_grant(req["grant_ref"], req.get("client")):
                            return
                        if not isinstance(code, str) or not code.strip():
                            raise Refused(401, "invalid or expired setup code grant", field="grant_ref")
                    if not isinstance(code, str) or not code.strip():
                        raise Refused(403, CONFIRM_CODE, field="code")
                    _check_code(code, req.get("client"))
                    _emit_code_used(op, req, "confirm" if row.sealed else "unsealed_session")
                    return
                if not code or not fallback_allowed:
                    raise Refused(403, denied)
        if op == "enterprise_ldap_sync_op" and isinstance(req.get("grant_ref"), str) and req["grant_ref"].strip():
            if _has_admin_code_grant(req["grant_ref"], req.get("client")):
                return
            if not isinstance(code, str) or not code.strip():
                raise Refused(401, "invalid or expired setup code grant", field="grant_ref")
        if not fallback_allowed:
            raise Refused(401, "enterprise session required")
    elif multiuser:
        # break-glass ops and the ones outside the map: with the fallback off the code alone is no login; it must
        # come with an administrator's session (or the root command line does it)
        if not _pg_setup_code_fallback_effective(toggles):
            if not _admin_session(ent_tok, toggles):
                raise Refused(401, "enterprise session required")
            confirmed = True
    if ent_on and op == "enterprise_ldap_sync_op" and isinstance(req.get("grant_ref"), str) and req["grant_ref"].strip():
        if _has_admin_code_grant(req["grant_ref"], req.get("client")):
            return
        if not isinstance(code, str) or not code.strip():
            raise Refused(401, "invalid or expired setup code grant", field="grant_ref")
    if isinstance(code, str) and code.startswith(trusted.PREFIX):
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


def _dt_ts(val) -> float | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return float(val.timestamp())
    return float(val)


def _user_rec_dict(rec, *, mfa_enrolled: bool = False) -> dict:
    from .enterprise import users as ent_users
    # the qualified id is built only by enterprise/users.py (one qualification of federated subjects)
    ext = ent_users.federated_external_id(rec.issuer, rec.subject) if rec.issuer and rec.subject else (rec.subject or "")
    return {
        "id": rec.id,
        "username": rec.username,
        "display_name": rec.display_name,
        "email": rec.email,
        "source": rec.source,
        "issuer": rec.issuer,
        "subject": rec.subject,
        "external_id": ext,
        "role": rec.role_id,
        "admin_class": bool(rec.admin_class),
        "active": bool(rec.active),
        "must_change_password": bool(rec.must_change_password),
        "mfa_enabled": bool(mfa_enrolled),
        "created_at": _dt_ts(rec.created_at),
        "updated_at": _dt_ts(rec.updated_at),
        "last_login_at": _dt_ts(rec.last_login_at),
        "disabled_at": _dt_ts(rec.disabled_at),
        "disabled_by": rec.disabled_by,
    }


def _role_rec_dict(rec) -> dict:
    return {
        "id": rec.id,
        "name": rec.name,
        "builtin": bool(rec.builtin),
        "device": bool(rec.device),
        "admin_class": bool(rec.admin_class),
        "sections": dict(rec.sections or {}),
        "functions": dict(rec.functions or {}),
        "created_at": _dt_ts(rec.created_at),
        "updated_at": _dt_ts(rec.updated_at),
    }


def _session_rec_dict(rec) -> dict:
    return {
        "id": rec.id,
        "user_id": rec.user_id,
        "kind": rec.kind,
        "client_type": rec.client_type,
        "auth_method": rec.auth_method,
        "amr": list(rec.amr or ()),
        "aal": int(rec.aal),
        "phishing_resistant": bool(rec.phishing_resistant),
        "auth_time": _dt_ts(rec.auth_time),
        "idp_acr": rec.idp_acr,
        "client_ip": rec.client_ip or "",
        "user_agent": rec.user_agent,
        "created_at": _dt_ts(rec.created_at),
        "last_seen_at": _dt_ts(rec.last_seen_at),
        "expires_at": _dt_ts(rec.expires_at),
        "abs_expires_at": _dt_ts(rec.abs_expires_at),
    }


def _sa_rec_dict(rec) -> dict:
    return {
        "id": rec.id,
        "name": rec.name,
        "role": rec.role_id,
        "owner_id": rec.owner_id or "",
        "created_by": rec.created_by,
        "created_at": _dt_ts(rec.created_at),
        "expires_at": _dt_ts(rec.expires_at),
        "active": bool(rec.active),
        "last_used_at": _dt_ts(rec.last_used_at),
        "allowed_cidrs": list(rec.allowed_cidrs or ()),
        "disabled_reason": rec.disabled_reason,
    }


def _cred_meta_dict(meta) -> dict:
    return {
        "id": meta.id,
        "user_id": meta.user_id,
        "type": meta.type,
        "state": meta.state,
        "name": meta.name,
        "created_at": _dt_ts(meta.created_at),
        "changed_at": _dt_ts(meta.changed_at),
        "last_used_at": _dt_ts(meta.last_used_at),
        "expires_at": _dt_ts(meta.expires_at),
    }


def _emit_enterprise_event(kind: str, **data: str) -> None:
    """Emit an enterprise event (direct via active PG tx / helper write tx on Enterprise-ON, or via sink)."""
    clean = {k: str(v) for k, v in data.items() if v is not None}
    if _is_enterprise_request():
        _helper_event(kind, {"type": "hub"}, clean, _caller_actor(), has_state_change=True)
        return
    from . import event_sink
    actor = event_sink.current_actor_or("page")
    event_sink.emit_stored(kind, "hub", clean, actor=actor)


def _caller_hides_admin_records(tx) -> bool:
    role = _CALLER.get("role")
    if not isinstance(role, str) or not role.strip():
        return False
    if _is_builtin_administrator(role):
        return False
    return bool(_pg_get_toggles(tx).get("rbac"))


def _hub_list_filter(tx):
    """What a caller the Hub lists hide admin records from (`_caller_hides_admin_records`) sees: `(target id, role
    id, ownerless command-line key) -> bool`, or None when it sees every row. Accounts and keys whose role is not
    admin-class, its own account, and every account it may manage by the rule of the writes (`ctx.may_manage` on
    enterprise.users: RW, not the built-in administrator's, a subset of its role, at the floors of
    `policy_eval.floor_ok`); never an account holding `administrator`. The reads themselves have floors: other
    accounts' rows are manager-level reads (`manager`), and the built-in administrator's view of every row is an
    administrator-level read (`admin`); a session short of one sees what the next lower view gives it."""
    from .enterprise import rbac
    from .enterprise.auth import policy_eval
    row = _CALLER.get("row")
    who = _row_principal(row) if row is not None else None
    pol = _pg_load_policy(tx)
    if not _caller_hides_admin_records(tx):
        # every row is an administrator-level read: a session meets the administrator floor for it (a session below
        # it sees what the rule below gives it); the code with no session meets every floor
        if who is None or policy_eval.floor_ok(who, "admin", pol):
            return None
    roles = {r.id: r for r in _repos().roles.list_roles(tx)}
    caller_id = _CALLER.get("user_id") or ""
    rec = roles.get(_CALLER.get("role"))
    mine = _role_effective_perms(rec) if rec is not None else {}
    # another account's row is a manager-level read: below the manager floor a session sees only itself
    reads_others = who is None or policy_eval.floor_ok(who, "manager", pol)

    def visible(target_id: str, role_id: str, cli_key: bool = False) -> bool:
        if caller_id and target_id == caller_id:
            return True
        if not reads_others:
            return False
        if _is_builtin_administrator(role_id):
            return False
        trec = roles.get(role_id)
        if trec is None:
            return False
        if not trec.admin_class:
            return True
        theirs = _role_effective_perms(trec)
        return bool(
            who is not None and not cli_key
            and int(mine.get("enterprise.users", 0)) >= _RW
            and all(int(lvl) <= int(mine.get(fn, 0)) for fn, lvl in theirs.items())
            and policy_eval.floor_ok(who, "admin_function", pol)
            and policy_eval.floor_ok(who, "manage", pol, target_admin=rbac.is_admin_permissions(theirs))
        )
    return visible


def _disable_owned_service_accounts_helper(tx, user_id: str, username: str = "") -> None:
    sa_repo = _repos().service_accounts
    uname = username.strip().lower()
    for sa in sa_repo.list_accounts(tx):
        if not sa.active:
            continue
        if sa.owner_id == user_id:
            sa_repo.disable_as_helper(tx, sa.id, reason="owner_removed")
        elif not sa.owner_id and uname:
            cb = (sa.created_by or "").strip().lower()
            if cb == f"user:{uname}" or (cb == uname and cb != "cli"):
                sa_repo.disable_as_helper(tx, sa.id, reason="owner_removed")


def _enterprise_get(req: dict) -> dict:
    """Users and sessions only for a caller whose role reads them (enterprise.users, which also covers the sessions
    page), not for every role that reads the toggles (F-092)."""
    from .enterprise import certs
    try:
        cert = certs.cert_info()
    except certs.CertError:
        cert = None
    with _store().read.helper() as tx:
        pol = _pg_load_policy(tx)
        role_recs = _repos().roles.list_roles(tx)
        role = _CALLER.get("role")
        role_map = {r.id: r for r in role_recs}
        rbac_on = bool((pol.get("toggles") or {}).get("rbac"))
        if role and rbac_on:
            rrec = role_map.get(role)
            people = bool(rrec is not None and int(_role_effective_perms(rrec).get("enterprise.users", 0)) >= _RO)
        else:
            people = True
        if people:
            visible = _hub_list_filter(tx)
            all_users = _repos().users.list_users(tx)
            hidden = {u.id for u in all_users if visible is not None and not visible(u.id, u.role_id)}
            users_out = [
                _user_rec_dict(u, mfa_enrolled=_pg_has_second_factor(u.id, tx=tx))
                for u in all_users
                if u.id not in hidden
            ]
            sessions_out = [
                _session_rec_dict(s)
                for s in _repos().sessions.list_sessions(tx)
                if s.user_id not in hidden
            ]
        else:
            users_out = []
            sessions_out = []
    return {
        "policy": pol,
        "users": users_out,
        "roles": [_role_rec_dict(r) for r in role_recs],
        "sessions": sessions_out,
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


def _pg_save_policy(tx, norm_pol: dict, *, actor_type: str, actor_id: str, actor_name: str, reason: str = "") -> int:
    from .enterprise import ldap_auth, policy
    doc_bytes = policy._render_xml(norm_pol)
    doc_str = doc_bytes.decode("utf-8")
    doc_sha = hashlib.sha256(doc_bytes).digest()
    toggles = norm_pol.get("toggles") or {}
    toggles_on = [k for k, v in sorted(toggles.items()) if v is True and k != "admins_local_only"]
    admins_local_only = bool(toggles.get("admins_local_only", False))
    sess_cfg = norm_pol.get("sessions") or {}
    pw_cfg = norm_pol.get("password") or {}
    siem_cfg = norm_pol.get("siem") or {}
    cfg = config.load()
    ev_keep = int((cfg.get("events") or {}).get("keep_days", 400) or 400)
    siem_keep = int(siem_cfg.get("retention_days") or 0)
    eff_keep = min(ev_keep, siem_keep) if siem_keep > 0 else ev_keep
    eff_keep = max(365, min(3650, eff_keep))
    typed_cols = {
        "toggles_on": toggles_on,
        "admins_local_only": admins_local_only,
        "password_max_age_days": int(pw_cfg.get("max_age_days") or 0),
        "browser_idle_s": int(sess_cfg.get("browser_idle_s") or policy.DEFAULTS["sessions"]["browser_idle_s"]),
        "browser_abs_s": int(sess_cfg.get("browser_abs_s") or policy.DEFAULTS["sessions"]["browser_abs_s"]),
        "client_sliding_s": int(sess_cfg.get("client_sliding_s") or policy.DEFAULTS["sessions"]["client_sliding_s"]),
        "client_abs_s": int(sess_cfg.get("client_abs_s") or policy.DEFAULTS["sessions"]["client_abs_s"]),
        "sso_client_sliding_s": int(
            sess_cfg.get("sso_client_sliding_s")
            or sess_cfg.get("client_sliding_s")
            or policy.DEFAULTS["sessions"]["sso_client_sliding_s"]
        ),
        "sso_client_abs_s": int(
            sess_cfg.get("sso_client_abs_s")
            or sess_cfg.get("client_abs_s")
            or policy.DEFAULTS["sessions"]["sso_client_abs_s"]
        ),
        "max_sessions_per_user": int(
            sess_cfg.get("max_sessions_per_user") or policy.DEFAULTS["sessions"]["max_sessions_per_user"]
        ),
        "manager_min_aal": int(sess_cfg.get("manager_min_aal") or 1),
        "admin_min_aal": int(sess_cfg.get("admin_min_aal") or 1),
        "auditor_min_aal": int(sess_cfg.get("auditor_min_aal") or 1),
        "sso_mfa_contexts": list((norm_pol.get("sso") or {}).get("mfa_contexts") or []),
        "step_up_directory_exempt": bool((norm_pol.get("step_up") or {}).get("directory_exempt", False)),
        "step_up_service_accounts_exempt": bool(
            (norm_pol.get("step_up") or {}).get("service_accounts_exempt", True)
        ),
        "service_accounts_delegated_max_days": int(
            (norm_pol.get("service_accounts") or {}).get("delegated_max_days",
                                                         policy.DEFAULTS["service_accounts"]["delegated_max_days"])
        ),
        "audit_keep_days": eff_keep,
    }
    source_settings: list[dict] = []
    group_rules: list[dict] = []
    for src in ("ldap", "saml", "oidc"):
        sc = norm_pol.get(src) or {}
        if src == "ldap":
            issuer = ldap_auth.server_identity(sc)
        elif src == "saml":
            issuer = str(sc.get("idp_entity_id") or "").strip()
        else:
            issuer = str(sc.get("issuer_url") or "").strip().rstrip("/")
        source_settings.append({
            "source": src,
            "issuer": issuer,
            "jit": bool(sc.get("jit_provision", True)),
            "default_role": str(sc.get("default_role") or "viewer"),
        })
        for idx, rule in enumerate(sc.get("group_rules") or []):
            if isinstance(rule, dict):
                grp = str(rule.get("group") or "").strip()
                rid = str(rule.get("role") or "").strip()
                if grp and rid:
                    group_rules.append({"source": src, "kind": "rule", "ord": idx, "group_exact": grp, "role_id": rid})
        for idx, (grp, rid) in enumerate((sc.get("group_map") or {}).items()):
            grp_s = str(grp or "").strip()
            rid_s = str(rid or "").strip()
            if grp_s and rid_s:
                group_rules.append({"source": src, "kind": "map", "ord": idx, "group_exact": grp_s, "role_id": rid_s})
    dv = norm_pol.get("devices") or {}
    device_roles = {
        k: str(dv.get(k) or policy.DEFAULTS["devices"][k]).strip()
        for k in policy.DEVICE_ROLE_KEYS
    }
    return _repos().policy.append_version(
        tx,
        document=doc_str,
        document_sha256=doc_sha,
        typed_cols=typed_cols,
        source_settings=source_settings,
        group_rules=group_rules,
        device_roles=device_roles,
        actor_type=actor_type,
        actor_id=actor_id,
        actor_name=actor_name,
        reason=reason,
    )


def _enterprise_policy_set(req: dict) -> dict:
    from .enterprise import policy, secrets_store, siem
    try:                                # the one merge the page also uses to see what the change turns off
        updates = siem.policy_updates(req)
    except siem.SectionError as e:
        raise Refused(400, str(e), field=e.section) from None
    if not updates:
        raise Refused(400, "at least one policy section is required", field="policy")
    # a phishing-resistant requirement is refused while no registered provider can meet it (the registry decides)
    pol_req = req.get("policy") if isinstance(req.get("policy"), dict) else {}
    for asked in (req, pol_req, {"toggles": updates.get("toggles") or {}}):
        phr_problem = policy.phishing_resistant_toggle_problem(asked)
        if phr_problem:
            raise Refused(400, phr_problem, field="toggles")
    for asked in (req, pol_req, {"sessions": updates.get("sessions")}):
        window_problem = policy.root_op_window_problem(asked)
        if window_problem:
            raise Refused(400, window_problem, field="sessions")
    demo.stop()
    with _store().read.helper() as rtx:
        cur = _pg_load_policy(rtx)
        all_users = _repos().users.list_users(rtx)
        has_ldap_pw = bool(_repos().secrets.get_config_secret(rtx, "ldap_bind_pw"))
    mtls_before = bool((cur.get("toggles") or {}).get("mtls_enabled"))
    new_pol = siem.merged_policy(cur, updates)
    # Preserve admins_local_only toggle across siem.merged_policy if supplied in req/policy toggles
    pol_arg = req.get("policy") if isinstance(req.get("policy"), dict) else {}
    for src_t in (pol_arg.get("toggles"), req.get("toggles")):
        if isinstance(src_t, dict) and "admins_local_only" in src_t:
            new_pol.setdefault("toggles", {})["admins_local_only"] = bool(src_t["admins_local_only"])
    fresh_bind_pw = _ldap_fresh_bind_password(req, cur, new_pol, has_ldap_pw=has_ldap_pw)
    user_dicts = [_user_rec_dict(u) for u in all_users]
    try:
        siem.check_target(new_pol.get("siem") or {})
        _validate_admins_local_only_policy(new_pol, all_users)
        policy.validate_policy_change(new_pol, user_dicts, current_toggles=cur.get("toggles") or {})
        norm_pol = policy._normalize_policy(new_pol)
        norm_pol.setdefault("toggles", {})["admins_local_only"] = bool(
            (new_pol.get("toggles") or {}).get("admins_local_only", False)
        )
    except (policy.PolicyError, ValueError) as e:
        _helper_event(
            "enterprise.policy_changed",
            {"type": "hub"},
            {"setting": ",".join(sorted(updates)), "state": "refused", "changes": str(e)[:300]},
            _caller_actor(),
        )
        raise Refused(400, str(e)) from e
    actor = _caller_actor()
    actor_type = "user" if actor.get("type") == "user" else "cli"
    with _helper_write_tx() as tx:
        # the last-administrator rule decided again under the built-in administrators' row locks a removal also
        # takes: a removal and this save never both pass on what the other has not committed yet
        _repos().users.lock_active_builtin_admins(tx)
        locked_users = [_user_rec_dict(u) for u in _repos().users.list_users(tx, include_inactive=False)]
        locked_cur = _pg_load_policy(tx)
        from .enterprise.store import break_glass
        if break_glass.is_active():
            stored_on = {k for k in policy.BREAK_GLASS_OVERLAY_KEYS if (locked_cur.get("toggles") or {}).get(k)}
            overlaid = [k for k in policy.BREAK_GLASS_OVERLAY_KEYS if k in stored_on and not norm_pol["toggles"].get(k)]
            if overlaid:
                _helper_event(
                    "enterprise.policy_changed",
                    {"type": "hub"},
                    {"setting": ",".join(sorted(updates)), "state": "refused",
                     "changes": f"break-glass overlay ({', '.join(overlaid)} off)"},
                    _caller_actor(),
                )
                raise Refused(
                    400,
                    f"break-glass is on, and this save would store its overlay ({', '.join(overlaid)} off) as the policy; nothing was saved",
                )
        if policy.policy_takes_admin_sign_in_to_zero(locked_cur.get("toggles") or {}, norm_pol, locked_users):
            _helper_event(
                "enterprise.policy_changed",
                {"type": "hub"},
                {"setting": ",".join(sorted(updates)), "state": "refused",
                 "changes": policy.LAST_ADMIN_POLICY_REFUSAL[:300]},
                _caller_actor(),
            )
            raise Refused(400, policy.LAST_ADMIN_POLICY_REFUSAL)
        _pg_save_policy(
            tx,
            norm_pol,
            actor_type=actor_type,
            actor_id=str(actor.get("id") or ""),
            actor_name=str(actor.get("name") or ""),
            reason=",".join(sorted(updates)),
        )
        if fresh_bind_pw:
            enc = secrets_store.encrypt_secret("ldap_bind_pw", fresh_bind_pw)
            _repos().secrets.set_config_secret(tx, "ldap_bind_pw", enc, actor.get("name") or actor.get("id") or "root")
        tx.event(
            "enterprise.policy_changed",
            {"type": "hub"},
            actor,
            {
                "setting": ",".join(sorted(updates)),
                "state": "saved",
                **({"changes": ch} if (ch := siem.policy_changes(cur, norm_pol)) else {}),
            },
        )
    # the network controls an outage keeps (break-glass with the store down): written once the save has committed
    from .enterprise import policy as ent_policy
    ent_policy.remember_network_policy(norm_pol)
    if bool((norm_pol.get("toggles") or {}).get("mtls_enabled")) != mtls_before:
        _restart_kit()
    _apply_for_egress(cur, norm_pol)
    return {"policy": norm_pol}


def _validate_admins_local_only_policy(new_pol: dict, all_users: list) -> None:
    """Enforce revision 5 §5.6(b) #1-#3 on helper policy writes."""
    from .enterprise import policy
    toggles = new_pol.get("toggles") or {}
    if not bool(toggles.get("admins_local_only", False)):
        return
    non_local_admins = [u.username for u in all_users if u.active and u.admin_class and u.source != "local"]
    if non_local_admins:
        raise policy.PolicyError(
            "Cannot enable admins_local_only while active non-local accounts hold an administrator-class role: "
            + ", ".join(sorted(non_local_admins))
        )
    if not bool(toggles.get("local_accounts", True)):
        raise policy.PolicyError("Cannot disable local_accounts while admins_local_only is enabled")
    if not policy.builtin_admin_exists([_user_rec_dict(u) for u in all_users], admins_local_only=True):
        raise policy.PolicyError(
            "Cannot enable admins_local_only without at least one active local administrator holding the "
            "built-in administrator role"
        )


def _ldap_fresh_bind_password(req: dict, cur: dict, new_pol: dict, *, has_ldap_pw: bool = False) -> str:
    """F-071 at the root boundary: a change that re-targets LDAP (url, TLS settings, StartTLS, bind DN; read from the
    merged policy, `ldap_auth.retargets`) while a bind password is stored needs a fresh one in `ldap_bind_password`,
    whoever sends it. Returns the fresh password to store with the change ("" when none is given)."""
    from .enterprise import ldap_auth
    fresh = req.get("ldap_bind_password")
    if fresh is not None and (not isinstance(fresh, str) or not fresh or len(fresh) > 512):
        raise Refused(400, "ldap_bind_password must be a non-empty string", field="ldap_bind_password")
    new_ldap = new_pol.get("ldap") or {}
    changes = {k: new_ldap.get(k) for k in ldap_auth.TARGET_FIELDS}
    if not fresh and ldap_auth.retargets(cur.get("ldap") or {}, changes) and has_ldap_pw:
        _helper_event(
            "enterprise.policy_changed",
            {"type": "hub"},
            {"setting": "ldap", "state": "refused", "changes": "LDAP re-target without a fresh bind password"},
            _caller_actor(),
        )
        raise Refused(400, "ldap_bind_password is required when changing the LDAP server URL, TLS settings or bind DN",
                      field="ldap_bind_password")
    return fresh or ""


def _resolve_enterprise_user_pg(req: dict, tx=None):
    uid = req.get("user_id")
    if isinstance(uid, str) and uid.strip():
        found = _pg_get_user(uid.strip(), tx=tx)
        if found is None:
            raise Refused(404, f"user {uid.strip()!r} not found", field="user_id")
        return found
    uname = req.get("username")
    if isinstance(uname, str) and uname.strip():
        found = _pg_get_user_by_username(uname.strip(), tx=tx)
        if found is None:
            raise Refused(404, f"user {uname.strip()!r} not found", field="username")
        return found
    raise Refused(400, "user_id or username is required", field="user_id")


def _configured_issuer_for(pol: dict, source: str) -> str:
    from .enterprise import ldap_auth
    if source == "ldap":
        return ldap_auth.server_identity(pol.get("ldap") or {})
    if source == "saml":
        return str((pol.get("saml") or {}).get("idp_entity_id") or "").strip()
    if source == "oidc":
        return str((pol.get("oidc") or {}).get("issuer_url") or "").strip().rstrip("/")
    return ""


def _split_external_id(source: str, external_id: str, pol: dict) -> tuple[str, str]:
    """(issuer, subject) of an administrator-entered external id. A qualified id is split by enterprise/users.py
    (`federated_subject`, the one place that reads `issuer|subject`); a bare one takes the configured issuer."""
    from .enterprise import users as ent_users
    raw = (external_id or "").strip()
    subj = ent_users.federated_subject({"source": source, "external_id": raw})
    if raw and subj and subj != raw:
        iss = raw[: len(raw) - len(subj) - 1].strip()
        if iss and subj.strip():
            return iss, subj.strip()
    issuer = _configured_issuer_for(pol, source)
    if source in ("saml", "oidc") and raw and not issuer:
        raise Refused(400, f"no {source} issuer is configured for external_id", field="external_id")
    return issuer or source, raw


def _leaves_no_admin_who_signs_in(tx, user_id: str, *, locked: bool = False) -> bool:
    """The last-administrator rule (`policy.leaves_no_admin_who_signs_in`) over the accounts and the policy `tx`
    reads under the built-in administrators' row locks (which a policy save also takes): whether taking the built-in
    administrator `user_id` away takes those who can sign in from one or more to zero. `locked`: the caller already
    holds all those locks in `tx`."""
    from .enterprise import policy
    if not locked:
        _repos().users.lock_active_builtin_admins(tx)
    accounts = [_user_rec_dict(u) for u in _repos().users.list_users(tx, include_inactive=False)]
    return policy.leaves_no_admin_who_signs_in(_pg_get_toggles(tx), accounts, user_id)


def _assert_keeps_an_admin_who_signs_in(tx, user_id: str, takes_builtin: bool, refusal: str) -> None:
    """The last-administrator rule for a change of the account `user_id` in the write transaction `tx`: the built-in
    administrators' rows and the target's are locked first, and the target's role and `active` flag are read under
    those locks, never taken from a read before the transaction. `takes_builtin`: whether the change takes the
    built-in administrator role away from an account that holds it (a disable, a delete, another role). Refused 400
    with `refusal` when it would leave no built-in administrator who can sign in."""
    users_repo = _repos().users
    users_repo.lock_active_builtin_admins(tx)
    held = users_repo.lock_for_share(tx, [user_id]).get(user_id)
    if held is None:
        raise Refused(404, f"user {user_id!r} not found", field="user_id")
    cur_role, cur_active = held
    if cur_active and _is_builtin_administrator(cur_role) and takes_builtin \
            and _leaves_no_admin_who_signs_in(tx, user_id, locked=True):
        raise Refused(400, refusal)


def _enterprise_user_op(req: dict) -> dict:
    from .enterprise.store import errors as store_errors
    action = _text(req, "action", 32, word=True)
    if action not in ("list", "create", "update", "delete", "set_password"):
        raise Refused(400, f"unknown user action {action!r}", field="action")
    if action == "list":
        with _store().read.helper() as tx:
            rows = _repos().users.list_users(tx)
            visible = _hub_list_filter(tx)
            if visible is not None:
                rows = [u for u in rows if visible(u.id, u.role_id)]
            return {"users": [_user_rec_dict(u, mfa_enrolled=_pg_has_second_factor(u.id, tx=tx)) for u in rows]}
    demo.stop()
    try:
        if action == "create":
            username = _text(req, "username", 128, word=True)
            pw = req.get("password")
            if pw is not None and not isinstance(pw, str):
                raise Refused(400, "password must be a string", field="password")
            source = req.get("source") or "local"
            role_id = req.get("role") or "viewer"
            with _store().read.helper() as rtx:
                pol = _pg_load_policy(rtx)
                admins_local = _pg_admins_local_only(rtx)
                role_rec = _repos().roles.get_role(rtx, role_id)
            if role_rec is None:
                raise Refused(400, f"unknown role {role_id!r}", field="role")
            # Revision 5 §5.6(b)#5: refuse putting an admin-class role on a non-local account when admins_local_only
            if admins_local and source != "local" and role_rec.admin_class:
                raise Refused(
                    403,
                    f"admins_local_only is enabled: non-local account {username!r} cannot hold administrator-class role {role_id!r}",
                    code="admins_local_only",
                    field="role",
                )
            active = req.get("active") if "active" in req else req.get("enabled")
            phc = ""
            if source == "local":
                if not isinstance(pw, str) or not pw:
                    raise Refused(400, "password is required for local accounts", field="password")
                _validate_new_password(pw, pol)
                phc = _hash_password_phc(pw)
            else:
                issuer, subject = _split_external_id(source, req.get("external_id") or "", pol)
            # an account a delegated administrator makes with a password starts with a password change: the password
            # it chose does not outlive the window it was made in
            delegated = _delegated_caller() and source == "local"
            with _helper_write_tx() as tx:
                if source == "local":
                    rec = _repos().users.create_local(
                        tx,
                        username=username,
                        display_name=req.get("display_name") or "",
                        email=req.get("email") or "",
                        role_id=role_id,
                        phc=phc,
                        must_change_password=req.get("must_change_password") is True or delegated,
                        active=active is not False,
                    )
                else:
                    rec = _repos().users.create_external(
                        tx,
                        source=source,
                        issuer=issuer,
                        subject=subject or username,
                        username=username,
                        display_name=req.get("display_name") or "",
                        email=req.get("email") or "",
                        role_id=role_id,
                        active=active is not False,
                    )
                tx.event(
                    "enterprise.user_changed",
                    {"type": "hub", "id": rec.id, "name": rec.username},
                    _caller_actor(),
                    {"target": rec.username, "action": "created", "role": rec.role_id,
                     **({"delegated": "1"} if delegated else {})},
                )
            return {"user": _user_rec_dict(rec)}

        with _store().read.helper() as rtx:
            target = _resolve_enterprise_user_pg(req, tx=rtx)
            pol = _pg_load_policy(rtx)
            admins_local = _pg_admins_local_only(rtx)
            new_role_rec = _repos().roles.get_role(rtx, req["role"]) if req.get("role") is not None else None

        uid = target.id
        if action == "update":
            active = req.get("active") if "active" in req else req.get("enabled")
            new_role = req.get("role")
            if new_role is not None and new_role_rec is None:
                raise Refused(400, f"unknown role {new_role!r}", field="role")
            eff_admin = new_role_rec.admin_class if new_role_rec is not None else target.admin_class
            eff_role = new_role if new_role is not None else target.role_id
            eff_active = target.active if active is None else bool(active)
            # Revision 5 §5.6(b)#5: refuse putting an admin-class role on a non-local account when admins_local_only
            if admins_local and target.source != "local" and eff_admin and eff_active:
                raise Refused(
                    403,
                    f"admins_local_only is enabled: non-local account {target.username!r} cannot hold administrator-class role {eff_role!r}",
                    code="admins_local_only",
                    field="role",
                )
            if _delegated_caller() and target.source == "local" and req.get("must_change_password") is False:
                raise Refused(
                    403,
                    "only the built-in administrator may clear must_change_password",
                    field="must_change_password",
                )
            disabled_by = (_CALLER.get("username") or _CALLER.get("user_id") or "root") if active is False else None
            with _helper_write_tx() as tx:
                # the last-administrator rule: the last active built-in administrator who can sign in stays, whatever
                # admin-class custom roles are held (the root command line's create-admin makes another). Decided
                # under row locks on the built-in administrators and on the target, on the target as this
                # transaction reads it: two requests disabling each other wait on each other's locks, the second
                # sees what the first left, and a promotion that committed after the read above is seen here
                if active is False or new_role is not None:
                    _assert_keeps_an_admin_who_signs_in(
                        tx, uid, active is False or not _is_builtin_administrator(new_role),
                        "cannot disable or demote the last active built-in administrator who can sign in")
                rec = _repos().users.update_user(
                    tx,
                    uid,
                    display_name=req.get("display_name"),
                    email=req.get("email"),
                    role_id=new_role,
                    active=active,
                    must_change_password=req.get("must_change_password"),
                    disabled_by=disabled_by,
                )
                if active is False:
                    _repos().sessions.clear_seals(tx, user_id=uid)
                    _disable_owned_service_accounts_helper(tx, uid, target.username)
                if active is False or (new_role is not None and new_role != target.role_id):
                    _delete_user_sessions_helper(tx, uid)              # with the change, in this transaction
                tx.event(
                    "enterprise.user_changed",
                    {"type": "hub", "id": rec.id, "name": rec.username},
                    _caller_actor(),
                    {"target": rec.username, "action": "updated", "role": rec.role_id},
                )
                has_2fa = _pg_has_second_factor(uid, tx=tx)
            return {"user": _user_rec_dict(rec, mfa_enrolled=has_2fa)}

        if action == "delete":
            with _helper_write_tx() as tx:
                _assert_keeps_an_admin_who_signs_in(
                    tx, uid, True,
                    "cannot delete the last active built-in administrator who can sign in")
                _disable_owned_service_accounts_helper(tx, uid, target.username)
                _repos().sessions.clear_seals(tx, user_id=uid)
                _delete_user_sessions_helper(tx, uid)                  # with the delete, in this transaction
                _repos().users.delete_user(tx, uid)
                tx.event(
                    "enterprise.user_changed",
                    {"type": "hub", "id": uid, "name": target.username},
                    _caller_actor(),
                    {"target": target.username, "action": "deleted", "role": target.role_id},
                )
            return {}

        # action == "set_password"
        if target.source != "local":
            raise Refused(400, "cannot set a local password for an external account", field="user_id")
        pw = req.get("password")
        if not isinstance(pw, str) or not pw:
            raise Refused(400, "password is required", field="password")
        history_keep = int((pol.get("password") or {}).get("history_count", 5))
        with _store().read.helper() as rtx:
            history_phcs = _repos().credentials.get_password_history(rtx, uid, limit=max(history_keep, 1)) if history_keep > 0 else []
        _validate_new_password(pw, pol, history_phcs=history_phcs)
        new_phc = _hash_password_phc(pw)
        # F-090: only the caller's own session (as _access resolved it) may be kept
        keep_session_id = _caller_session_or_none(req.get("keep_session_id"))
        from .enterprise import users as ent_users
        delegated = _delegated_caller()
        with _helper_write_tx() as tx:
            # the whole reset in one transaction: password, sessions (with their hand-off codes, known-device
            # markers and, revoking all, the revocation note), unlock (attempts, markers, delays), one event
            _repos().credentials.set_password(
                tx, uid, new_phc, history_keep=history_keep, clear_must_change=not delegated,
            )
            if delegated:
                _repos().users.update_user(tx, uid, must_change_password=True)
            _repos().sessions.clear_seals(tx, user_id=uid)
            _delete_user_sessions_helper(tx, uid, except_session_id=keep_session_id)
            ent_users.clear_account_lockout(uid, tx=tx)
            tx.event(
                "enterprise.user_changed",
                {"type": "hub", "id": uid, "name": target.username},
                _caller_actor(),
                {"target": target.username, "action": "password_reset", "role": target.role_id},
            )
        return {}
    except Refused:
        raise
    except (store_errors.ConstraintViolation, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e


def _enterprise_role_op(req: dict) -> dict:
    from .enterprise import rbac
    from .enterprise.store import errors as store_errors
    action = _text(req, "action", 32, word=True)
    if action not in ("list", "create", "update", "delete"):
        raise Refused(400, f"unknown role action {action!r}", field="action")
    if action == "list":
        return {"roles": [_role_rec_dict(r) for r in _pg_list_roles()]}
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
            sec_levels = rbac._normalize_sections(sections)
            fn_overrides = rbac._normalize_functions(functions)
            with _helper_write_tx() as tx:
                rec = _repos().roles.create_role(
                    tx, role_id=role_id, name=name or role_id, sections=sec_levels, functions=fn_overrides,
                )
                tx.event(
                    "enterprise.role_changed",
                    {"type": "hub", "id": rec.id},
                    _caller_actor(),
                    {"role": rec.id, "action": "created"},
                )
            return {"role": _role_rec_dict(rec)}
        if action == "update":
            sections = req.get("sections")
            if sections is not None and not isinstance(sections, dict):
                raise Refused(400, "sections must be an object", field="sections")
            functions = req.get("functions") if "functions" in req else req.get("overrides")
            if functions is not None and not isinstance(functions, dict):
                raise Refused(400, "functions must be an object", field="functions")
            with _store().read.helper() as rtx:
                existing = _repos().roles.get_role(rtx, role_id)
                if existing is None:
                    raise Refused(404, f"role {role_id!r} not found", field="id")
                if existing.builtin:
                    raise Refused(400, f"built-in role {role_id!r} cannot be modified", field="id")
                admins_local = _pg_admins_local_only(rtx)
                all_users = _repos().users.list_users(rtx, include_inactive=True) if admins_local else []
            merged_sec = dict(existing.sections or {})
            if sections is not None:
                for sec, lvl in sections.items():
                    if sec not in rbac.SECTIONS:
                        raise rbac.RoleError(f"Unknown section: {sec!r}")
                    merged_sec[sec] = rbac._coerce_level(lvl)
            merged_fn = (
                rbac._normalize_functions(functions)
                if functions is not None
                else dict(existing.functions or {})
            )
            cand_perms = {
                fn: merged_fn.get(fn, merged_sec.get(sec, rbac.NA))
                for sec, fns in rbac.SECTIONS.items()
                for fn in fns
            }
            # Revision 5 §5.6(b)#5: refuse promoting a role to admin-class while non-local accounts hold it
            if admins_local and rbac.is_admin_permissions(cand_perms):
                non_local_holders = sorted(
                    u.username for u in all_users if u.source != "local" and u.role_id == role_id
                )
                if non_local_holders:
                    raise Refused(
                        403,
                        f"admins_local_only is enabled: making role {role_id!r} administrator-class would affect "
                        f"non-local account(s): {', '.join(non_local_holders)}",
                        code="admins_local_only",
                    )
            with _helper_write_tx() as tx:
                rec = _repos().roles.update_role(
                    tx,
                    role_id,
                    name=req.get("name"),
                    sections=merged_sec if sections is not None else None,
                    functions=merged_fn if functions is not None else None,
                )
                tx.event(
                    "enterprise.role_changed",
                    {"type": "hub", "id": rec.id},
                    _caller_actor(),
                    {"role": rec.id, "action": "updated"},
                )
            return {"role": _role_rec_dict(rec)}
        # action == "delete"
        with _store().read.helper() as rtx:
            existing = _repos().roles.get_role(rtx, role_id)
            if existing is None:
                raise Refused(404, f"role {role_id!r} not found", field="id")
            if existing.builtin:
                raise Refused(400, f"built-in role {role_id!r} cannot be deleted", field="id")
            if role_id in _roles_in_use_pg(rtx):
                raise Refused(400, f"role {role_id!r} is currently in use")
        with _helper_write_tx() as tx:
            _repos().roles.delete_role(tx, role_id)
            tx.event(
                "enterprise.role_changed",
                {"type": "hub", "id": role_id},
                _caller_actor(),
                {"role": role_id, "action": "deleted"},
            )
        return {}
    except Refused:
        raise
    except (rbac.RoleError, store_errors.ConstraintViolation, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e


def _caller_session_or_none(asked) -> str | None:
    """The session id a password change may keep: the caller's own, as _access resolved it, or none (F-090)."""
    own = _CALLER.get("session_id")
    return asked if isinstance(asked, str) and asked and own and hmac.compare_digest(asked, own) else None


def _roles_in_use_pg(tx) -> set[str]:
    """Every place a role id is given out (F-091): users, service accounts, the device roles of the policy and the
    SSO group maps, group rules and default roles. A role made later with a deleted id would hand them its rights."""
    used = {str(u.role_id) for u in _repos().users.list_users(tx, include_inactive=True) if u.role_id}
    used |= {str(a.role_id) for a in _repos().service_accounts.list_accounts(tx, include_inactive=True) if a.role_id}
    pol = _pg_load_policy(tx)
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
    with _store().read.helper() as rtx:
        target = _resolve_enterprise_user_pg(req, tx=rtx)
    uid = target.id
    demo.stop()
    from .enterprise import users as ent_users
    with _helper_write_tx() as tx:
        # the whole reset in one transaction: factors, sessions (and the revocation note), unlock, one event
        _repos().credentials.clear_second_factors(tx, uid)
        _repos().sessions.clear_seals(tx, user_id=uid)
        _delete_user_sessions_helper(tx, uid)
        ent_users.clear_account_lockout(uid, tx=tx)
        tx.event(
            "enterprise.user_changed",
            {"type": "hub", "id": uid, "name": target.username},
            _caller_actor(),
            {"target": target.username, "action": "mfa_reset", "role": target.role_id},
        )
    return {"user": _user_rec_dict(target, mfa_enrolled=False)}


def _enterprise_service_account_op(req: dict) -> dict:
    from .enterprise.store import errors as store_errors
    action = _text(req, "action", 32, word=True)
    if action not in ("list", "create", "revoke"):
        raise Refused(400, f"unknown service account action {action!r}", field="action")
    if action == "list":
        with _store().read.helper() as tx:
            rows = _repos().service_accounts.list_accounts(tx)
            visible = _hub_list_filter(tx)
            if visible is not None:
                rows = [a for a in rows if visible(
                    "", a.role_id, cli_key=not a.owner_id and str(a.created_by or "") == "cli")]
            return {"service_accounts": [_sa_rec_dict(a) for a in rows]}
    demo.stop()
    try:
        if action == "create":
            name = _text(req, "name", 128)
            role = req.get("role") or "viewer"
            if not isinstance(role, str) or not role.strip():
                raise Refused(400, "role must be a string", field="role")
            # a key is exempt from the assurance floors, so it never holds the administrator role
            if _is_builtin_administrator(role):
                raise Refused(403, "a service account cannot hold the administrator role", field="role")
            from .enterprise.service_accounts import MAX_LIFETIME_DAYS
            raw_exp = req.get("expires_in_days") if req.get("expires_in_days") is not None else req.get("expires_days")
            if raw_exp is None:
                expires_in_days = 90
            elif (isinstance(raw_exp, bool) or not isinstance(raw_exp, int)
                  or not 1 <= raw_exp <= MAX_LIFETIME_DAYS):
                raise Refused(400, f"expires_in_days must be a whole number from 1 to {MAX_LIFETIME_DAYS}",
                              field="expires_in_days")
            else:
                expires_in_days = raw_exp
            delegated = _delegated_caller()
            if delegated:
                # a key a delegated administrator makes outlives the window it was made in by at most this much
                expires_in_days = min(expires_in_days, _delegated_max_days(_pg_load_policy()))
            raw_cidrs = req.get("allowed_cidrs") if req.get("allowed_cidrs") is not None else req.get("cidr_allowlist")
            cidrs: tuple[str, ...] = ()
            if raw_cidrs is not None:
                if not isinstance(raw_cidrs, (list, tuple)):
                    raise Refused(400, "allowed_cidrs must be a list", field="allowed_cidrs")
                parsed_cidrs: list[str] = []
                for c in raw_cidrs:
                    try:
                        parsed_cidrs.append(str(ipaddress.ip_network(str(c).strip(), strict=False)))
                    except ValueError as exc:
                        raise Refused(400, f"invalid CIDR {c!r}", field="allowed_cidrs") from exc
                cidrs = tuple(parsed_cidrs)
            # F-090: the owner is the caller _access resolved, never a name in the request; under multi-user login
            # an account nobody owns (made with the code alone) is refused, as it would outlive every leaver
            owner_id = _CALLER.get("user_id") or None
            actor_username = (_CALLER.get("username") or "").strip()
            created_by = f"user:{actor_username}" if actor_username else (f"user:{owner_id}" if owner_id else "page")
            if not owner_id and _multiuser_on():
                raise Refused(400, "a service account needs an owner: sign in to make one", field="owner_id")
            raw_token = "fka_" + secrets.token_urlsafe(32)
            token_hash = _sha256_bytes(raw_token)
            expires_at = _utc_now() + timedelta(days=expires_in_days)
            with _helper_write_tx() as tx:
                rec = _repos().service_accounts.create_account(
                    tx,
                    name=name,
                    token_hash=token_hash,
                    role_id=role.strip(),
                    owner_id=owner_id,
                    created_by=created_by,
                    expires_at=expires_at,
                    allowed_cidrs=cidrs,
                )
                tx.event(
                    "enterprise.service_account_changed",
                    {"type": "hub", "id": rec.id},
                    _caller_actor(),
                    {"target": rec.name, "action": "created", "role": rec.role_id,
                     **({"delegated": "1"} if delegated else {})},
                )
            return {"token": raw_token, "service_account": _sa_rec_dict(rec)}
        sa_id = _text(req, "sa_id", 128, word=True)
        with _helper_write_tx() as tx:
            revoked = _repos().service_accounts.revoke_account(tx, sa_id)
            if not revoked:
                raise Refused(404, f"service account {sa_id!r} not found", field="sa_id")
            tx.event(
                "enterprise.service_account_changed",
                {"type": "hub", "id": sa_id},
                _caller_actor(),
                {"target": sa_id, "action": "revoked", "role": ""},
            )
        return {"revoked": True}
    except Refused:
        raise
    except (store_errors.ConstraintViolation, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e


def _delegated_caller() -> bool:
    """A caller other than the built-in administrator: a session whose role is not `administrator`. The setup code
    with no session (or a grant from it) is the administrator's own credential, and root's command line is root."""
    role = _CALLER.get("role")
    return isinstance(role, str) and bool(role.strip()) and not _is_builtin_administrator(role)


def _delegated_max_days(pol: dict) -> int:
    """`service_accounts.delegated_max_days` of the policy in force (default 90, at most the global maximum): the
    longest key a caller other than the built-in administrator may make. An unreadable value is the default."""
    from .enterprise.service_accounts import MAX_LIFETIME_DAYS
    sect = pol.get("service_accounts") if isinstance(pol.get("service_accounts"), dict) else {}
    raw = sect.get("delegated_max_days", pol.get("service_accounts_delegated_max_days"))
    if isinstance(raw, bool):
        return _DELEGATED_MAX_DAYS_DEFAULT
    try:
        days = int(raw) if raw is not None else _DELEGATED_MAX_DAYS_DEFAULT
    except (TypeError, ValueError):
        return _DELEGATED_MAX_DAYS_DEFAULT
    return max(1, min(days, MAX_LIFETIME_DAYS))


_DELEGATED_MAX_DAYS_DEFAULT = 90


def _multiuser_on() -> bool:
    if not _enterprise_enabled():
        return False
    return bool(_pg_load_policy().get("toggles", {}).get("multiuser_login"))


# Secrets that have their own op, with the rules of that op (the CA bundle clears a stored LDAP bind password, F-071;
# the SAML SP pair and the ACME account key are made by the helper itself): the generic op never writes them.
_DEDICATED_SECRET_OPS = {"ca_bundle": "cert_ca_bundle", "saml_sp_key": "enterprise_saml_sp_key",
                         "saml_sp_cert": "enterprise_saml_sp_key", "acme_account_key": "cert_acme_renew"}


def _enterprise_secret_set(req: dict) -> dict:
    """Secrets that are not certificate material (the schema refuses those, F-088); deleted only on delete: true."""
    from .enterprise import secrets_store
    name = _text(req, "name", 64, word=True)
    if name not in _ENTERPRISE_SECRETS or name in _CERT_SECRETS:
        raise Refused(400, f"unknown enterprise secret {name!r}", field="name")
    if name in _DEDICATED_SECRET_OPS:
        raise Refused(400, f"{name} is set only through the {_DEDICATED_SECRET_OPS[name]} op", field="name")
    demo.stop()
    updated_by = _CALLER.get("username") or _CALLER.get("user_id") or "root"
    deleting = req.get("delete") is True
    val = req.get("value")
    if not deleting:
        if val is None:
            raise Refused(400, "value is required (or delete: true)", field="value")
        if not isinstance(val, str) or not val:
            raise Refused(400, "value must be a non-empty string", field="value")
    try:
        with _helper_write_tx() as tx:
            if name == "scim_token":
                _repos().federation.scim_token_set_hash(tx, None if deleting else _sha256_bytes(val))
            elif deleting:
                _repos().secrets.delete_config_secret(tx, name)
            else:
                enc = secrets_store.encrypt_secret(name, val)
                _repos().secrets.set_config_secret(tx, name, enc, updated_by)
    except (secrets_store.SecretsError, ValueError) as e:
        raise Refused(400, str(e)) from e
    return {}


# A seal requires browser kind AND aal >= SEAL_MIN_AAL (replacing SEAL_ON_PASSWORD_WHEN_NO_FACTOR).
# Local password-only sign-ins produce aal=1 sessions that are never sealed; client sessions are never sealed.
SEAL_MIN_AAL = 2
_WRONG_LOGIN = "Invalid username or password"
_NO_ROOT_FACTOR = ("the Hub holds no second factor for this account: enrol the authenticator again to reach root "
                   "operations")

# Helper-side failure gate (F-066) backed by identity.helper_attempt in PostgreSQL
_HELPER_FAIL_WINDOW_S = 3600
_HELPER_FREE_FAILS = 10
_HELPER_DELAY_CAP_S = 900
_ENROL_CODE_TTL_S = 900
_ENROL_PENDING_TTL_S = 600
_ENROL_CONFIRM_MAX_FAILS = 5
_PKCE_CODE_TTL_S = 120
_SIGNIN_PROOF_TTL_S = 300
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_AMR_KINDS = {"pwd": "knowledge", "otp": "possession", "recovery": "possession", "hwk": "possession", "swk": "possession"}


def _root_store_broken(e: Exception) -> None:
    """Root's MFA key cannot be read or decryption failed: audit event and journal line, fail closed (F-066)."""
    _helper_event(
        "check.failed",
        {"type": "hub", "id": "root_mfa"},
        {"text": f"the root helper's second-factor key cannot be used ({str(e)[:160]}); at the Hub: "
                 "sudo spoolwarden enterprise reset-mfa for the accounts concerned"},
        {"type": "page"},
    )


# ---------- PHC password hashing, TOTP enc:v2: encryption & failure gate helpers ----------

def _hash_password_phc(password: str) -> str:
    try:
        from .enterprise.auth import password_hash
        return password_hash.hash_password(password)
    except ImportError:
        salt = secrets.token_bytes(16)
        ln, r, p = 17, 8, 1
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=1 << ln, r=r, p=p, maxmem=2 ** 28, dklen=32)
        s_b64 = base64.b64encode(salt).decode("ascii").rstrip("=")
        h_b64 = base64.b64encode(dk).decode("ascii").rstrip("=")
        return f"$scrypt$ln={ln},r={r},p={p}${s_b64}${h_b64}"


def _verify_password_phc(password: str, phc: str) -> tuple[bool, bool]:
    try:
        from .enterprise.auth import password_hash
        res = password_hash.verify_password(password, phc)
        if isinstance(res, tuple):
            return bool(res[0]), bool(res[1])
        needs = password_hash.needs_rehash(phc) if hasattr(password_hash, "needs_rehash") else False
        return bool(res), bool(needs)
    except ImportError:
        if not isinstance(phc, str) or not phc.startswith("$scrypt$"):
            return False, False
        parts = phc.split("$")
        if len(parts) != 5:
            return False, False
        try:
            params = dict(kv.split("=", 1) for kv in parts[2].split(","))
            ln, r, p = int(params["ln"]), int(params["r"]), int(params["p"])
            salt = base64.b64decode(parts[3] + "=" * ((4 - len(parts[3]) % 4) % 4))
            expected = base64.b64decode(parts[4] + "=" * ((4 - len(parts[4]) % 4) % 4))
        except (ValueError, KeyError):
            return False, False
        if not (10 <= ln <= 20 and 1 <= r <= 32 and 1 <= p <= 16):
            return False, False
        dk = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=1 << ln, r=r, p=p, maxmem=max(2 ** 28, 256 * (1 << ln) * r),
            dklen=len(expected),
        )
        ok = hmac.compare_digest(dk, expected)
        return ok, (ok and (ln < 17 or r < 8 or p < 1))


def _dummy_verify_password(password: str) -> None:
    try:
        from .enterprise.auth import password_hash
        password_hash.dummy_verify(password)
        return
    except ImportError:
        pass
    from .enterprise import users
    users.dummy_verify(password)


def _validate_new_password(password: str, pol: dict, *, history_phcs: list[str] | None = None) -> None:
    from .enterprise import users
    pw_cfg = pol.get("password") or {}
    min_len = int(pw_cfg.get("min_length", 12))
    if len(password) < min_len:
        raise Refused(400, f"Password must be at least {min_len} characters", field="password")
    if pw_cfg.get("check_common", True) and password.strip().lower() in getattr(users, "_COMMON_PASSWORDS", ()):
        raise Refused(400, "Password is too common", field="password")
    for old_phc in history_phcs or ():
        ok, _ = _verify_password_phc(password, old_phc)
        if ok:
            raise Refused(400, "Password was used recently; choose a different password", field="password")


def _mfa_key(create: bool) -> bytes:
    """Load (or create when `create=True`) the root-only 32-byte MFA key at /etc/filament-kit/root-mfa/mfa.key."""
    try:
        from .enterprise import root_mfa
        if hasattr(root_mfa, "_key"):
            return root_mfa._key(create=create)
    except Exception as exc:
        raise ValueError(str(exc)) from exc
    key_dir = config.paths().etc / "root-mfa"
    key_path = key_dir / "mfa.key"
    if key_path.exists():
        raw = base64.b64decode(key_path.read_bytes().strip(), validate=True)
        if len(raw) != 32:
            raise ValueError("the MFA key is damaged")
        return raw
    if not create:
        raise ValueError("there is no MFA key")
    key_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    key_path.write_bytes(base64.b64encode(key) + b"\n")
    if os.name != "nt":
        os.chmod(key_path, 0o600)
    return key


def _seal_totp_seed(user_id: str, secret: str, credential_id: str = "") -> str:
    """Encrypt a TOTP seed via `root_mfa` (`enc:v2:` + `sw:totp:` AAD)."""
    from .enterprise import root_mfa
    try:
        if credential_id:
            return root_mfa.encrypt_seed(user_id, secret, credential_id=credential_id)
        return root_mfa.encrypt_seed(user_id, secret)
    except root_mfa.RootMfaError as exc:
        raise ValueError(str(exc)) from exc


def _open_totp_seed(user_id: str, seed_enc: str, credential_id: str = "") -> str:
    """Decrypt a TOTP seed via `root_mfa`; raises ValueError on tamper or wrong host key."""
    from .enterprise import root_mfa
    try:
        if credential_id:
            return root_mfa.decrypt_seed(user_id, seed_enc, credential_id=credential_id)
        return root_mfa.decrypt_seed(user_id, seed_enc)
    except root_mfa.RootMfaError as exc:
        raise ValueError(str(exc)) from exc


def _derive_recovery_codes(user_id: str, credential_id: str, count: int = 10) -> list[str]:
    """Derive `count` recovery codes bound to `(mfa.key, user_id, credential_id)` so begin & confirm match across
    stateless helper invocations without storing plaintext codes in the database."""
    key = _mfa_key(create=True)
    codes: list[str] = []
    for idx in range(count):
        digest = hmac.new(key, f"sw:recovery:{user_id}:{credential_id}:{idx}".encode("utf-8"), hashlib.sha256).digest()
        raw = digest[:8].hex().upper()
        codes.append(f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}")
    return codes


def _verify_recovery_hash(code: str, stored: str) -> bool:
    from .enterprise import mfa
    norm = mfa._normalize_recovery_code(code)
    if not norm or not isinstance(stored, str) or not stored.startswith("$s1$"):
        return False
    parts = stored.split("$")
    if len(parts) != 4 or not parts[2] or not parts[3]:
        return False
    candidate = mfa._hash_recovery_code(norm, salt_hex=parts[2])
    return hmac.compare_digest(stored, candidate)


def _verify_enrol_code_hash(code: str, stored: str) -> bool:
    from .enterprise import mfa
    if not isinstance(code, str) or not code.strip() or not isinstance(stored, str) or not stored:
        return False
    if stored.startswith("$s1$"):
        return _verify_recovery_hash(code, stored)
    norm = mfa._normalize_recovery_code(code)
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    return hmac.compare_digest(stored, digest)


def _get_pending_totp(tx, user_id: str, *, credential_id: str | None = None) -> tuple[str, str] | None:
    """Fetch a pending TOTP credential's `(credential_id, seed_enc)` through the credentials repository."""
    return _repos().credentials.get_pending_totp(tx, user_id, credential_id=credential_id)


def _backoff_wait_s(recent: int) -> int:
    over = max(0, int(recent) - _HELPER_FREE_FAILS)
    return min(_HELPER_DELAY_CAP_S, max(1, 2 ** min(over, 10)))


def _session_check_limit(pol: dict | None) -> int:
    """The gate for a secret checked for a signed-in session (password change, re-enrolment): no sign-in lockout
    stands in front of it, so the policy's `lock_max` holds here too; never looser than the helper's own gate."""
    try:
        lock_max = int(((pol or {}).get("password") or {}).get("lock_max") or 0)
    except (TypeError, ValueError):
        lock_max = 0
    return min(_HELPER_FREE_FAILS, lock_max) if lock_max > 0 else _HELPER_FREE_FAILS


def _reserve_helper_attempt(user_id: str, limit: int = _HELPER_FREE_FAILS) -> int:
    """Commit a failure-gate reservation in `identity.helper_attempt` BEFORE verifying any secret (F-066). `limit`:
    the failures allowed in the window, at most the helper's own `_HELPER_FREE_FAILS`."""
    return _reserve_helper_attempt_counted(user_id, limit)[0]


def _reserve_helper_attempt_counted(user_id: str, limit: int = _HELPER_FREE_FAILS) -> tuple[int, int]:
    """`_reserve_helper_attempt`, also answering the unrefunded tries in the window, this one included."""
    with _store().write.helper() as tx:
        attempt_id, recent = _repos().credentials.helper_attempt_reserve(
            tx, user_id, _HELPER_FAIL_WINDOW_S, max(1, min(int(limit), _HELPER_FREE_FAILS)), _HELPER_DELAY_CAP_S,
        )
    if attempt_id is None:
        wait_s = _backoff_wait_s(recent)
        _SECURITY_LOG.warning("setup helper: try for account %s refused by failure gate (wait=%ds)", user_id, wait_s)
        raise Refused(
            429,
            "account is temporarily locked due to failed attempts",
            code="rate_limited",
            verified=False,
            wait_s=wait_s,
        )
    return attempt_id, int(recent)


def _refund_helper_attempt(tx, attempt_id: int | None) -> None:
    if attempt_id is not None:
        _repos().credentials.helper_attempt_refund(tx, attempt_id)


def _helper_provider(provider_id: str):
    """The registered provider `provider_id` when the root helper verifies it (`verifier == "helper"`); any other id
    is refused. The registry is the only list: a new helper-verified provider needs no change here."""
    from .enterprise.auth import registry
    registry.ensure_builtins_loaded()
    try:
        prov = registry.get(provider_id)
    except KeyError:
        prov = None
    if prov is None or getattr(prov, "verifier", "") != "helper":
        raise Refused(400, f"unknown provider {provider_id!r}", code="provider_unknown", field="provider")
    return prov


def _provider_kind(provider_id: str) -> str:
    """The factor kind of a helper-verified provider, from the registry; "" for any other id."""
    try:
        prov = _helper_provider(provider_id)
    except Refused:
        return ""
    kind = getattr(prov, "kind", "")
    return str(getattr(kind, "value", kind) or "")


def _credential_free(satisfied: tuple[str, ...]) -> bool:
    """True when `satisfied` names helper-verified providers only, none of which keeps a credential of its own."""
    if not satisfied:
        return False
    for pid in satisfied:
        try:
            prov = _helper_provider(pid)
        except Refused:
            return False
        if getattr(prov, "credential_type", None) is not None:
            return False
    return True


def _compute_aal_from_satisfied(satisfied: tuple[str, ...]) -> int:
    kinds = {k for k in (_provider_kind(p) for p in satisfied) if k}
    return 2 if len(kinds) >= 2 else 1


def _compute_aal_from_amr(amr: tuple[str, ...]) -> int:
    kinds = {_AMR_KINDS[a] for a in amr if a in _AMR_KINDS}
    return 2 if len(kinds) >= 2 else 1


def _valid_pkce_redirect_uri(uri: str) -> bool:
    if not isinstance(uri, str) or not uri or any(ch.isspace() or ord(ch) < 0x20 or ch == "\\" for ch in uri):
        return False
    if uri == "spoolwarden://auth/callback":
        return True
    try:
        parsed = urlparse(uri)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "http"
        and parsed.hostname in ("127.0.0.1", "localhost")
        and port is not None
        and 1 <= port <= 65535
        and not parsed.username
        and not parsed.password
    )


def _merge_signin_proof(tx, ref_hash: bytes, user_id: str, provider: str, factor_amr: tuple[str, ...], cred_id: str) -> tuple[str, ...]:
    existing = _repos().signin.proof_take(tx, ref_hash)
    if existing is not None:
        if existing.user_id != user_id:
            raise Refused(403, "pending sign-in does not match account", code="forbidden")
        satisfied = tuple(dict.fromkeys((*existing.satisfied, provider)))
        amr = tuple(dict.fromkeys((*existing.amr, *factor_amr)))
        cred_ids = tuple(dict.fromkeys(c for c in (*existing.credential_ids, cred_id) if c))
    else:
        satisfied = (provider,)
        amr = tuple(factor_amr)
        cred_ids = (cred_id,) if cred_id else ()
    _repos().signin.proof_upsert(
        tx,
        ref_hash=ref_hash,
        user_id=user_id,
        satisfied=satisfied,
        amr=amr,
        credential_ids=cred_ids,
        ttl_s=_SIGNIN_PROOF_TTL_S,
    )
    return satisfied


def _helper_account_ref(tx, user):
    """The provider-facing view of `user` (enterprise.auth.types.AccountRef), read in the helper's transaction."""
    from .enterprise.auth.types import AccountRef
    creds = _repos().credentials.list_meta(tx, user.id, state="active") if user.source == "local" else []
    return AccountRef(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        email=user.email,
        source=user.source,
        issuer=user.issuer,
        subject=user.subject,
        role_id=user.role_id,
        active=bool(user.active),
        must_change_password=bool(user.must_change_password),
        admin_class=bool(user.admin_class),
        credential_types=frozenset(c.type for c in creds),
    )


def _helper_client_ctx(req: dict):
    """The request origin as a provider sees it. The helper knows only the address; it never seals on this."""
    from .enterprise.auth.types import ClientContext
    return ClientContext(kind="client", surface="hub", client_type="", client_ip=str(_inet_or_none(
        req.get("client_ip") or req.get("client")) or ""))


def _helper_pending(pending_ref: str, user_id: str | None, client):
    """A pending sign-in view for a provider's begin/verify; the helper's own state is `signin_proof`."""
    from .enterprise.auth.pending import PendingSignIn
    now = _utc_now()
    return PendingSignIn(
        ref=pending_ref, ref_hash=_sha256_bytes(pending_ref), user_id=user_id, client_kind=client.kind,
        client_type=client.client_type, client_ip=client.client_ip, network="", pkce_challenge="", redirect_uri="",
        first_method=None, amr=(), phishing_resistant=False, satisfied=(), fails=0, created_at=now,
        expires_at=now + timedelta(seconds=_SIGNIN_PROOF_TTL_S),
    )


def _registered_factor_verify(prov, account, pending_ref: str, proof: dict, pol: dict, client,
                              attempt_id: int | None = None):
    """Run a registered helper-verified provider's own `verify` as root; the built-in password, TOTP and recovery
    checks are providers too, so no factor has native code here. A wrong proof keeps its reserved try (`attempt_id`);
    any other refusal gives it back. A stored secret that cannot be opened is refused as a wrong proof and audited.
    A result for another account, or not verified in the helper, is refused."""
    from .enterprise.auth.helper_client import HelperRefused
    from .enterprise.auth.types import FactorSecretUnusable
    from .enterprise.store import errors as store_errors
    try:
        result = prov.verify(_helper_pending(pending_ref, account.id, client), account, proof, pol, client)
    except Refused as e:
        if e.status != 401:
            _refund_helper_attempt_now(attempt_id)
        raise
    except store_errors.StoreError:
        raise
    except FactorSecretUnusable as e:
        _refund_helper_attempt_now(attempt_id)
        _root_store_broken(ValueError(e.detail or str(e)))
        raise Refused(401, str(e), code="invalid_credentials", verified=False, wait_s=0) from None
    except Exception as e:  # noqa: BLE001 - a provider's failure is a refused proof, never a 500
        status = int(getattr(e, "http_status", 0) or getattr(e, "status", 0) or 401)
        code = str(getattr(e, "code", "") or "invalid_credentials")
        if status >= 500:
            raise Refused(status, "the factor could not be checked", code=code) from None
        status = status if 400 <= status < 500 else 401
        if status != 401:
            _refund_helper_attempt_now(attempt_id)
        message = e.error if isinstance(e, HelperRefused) and e.error else "invalid credentials"
        raise Refused(status, message, code=code, verified=False, wait_s=0) from None
    if getattr(result, "verified_by", "") != "helper" or (result.account_id and result.account_id != account.id):
        raise Refused(401, "invalid credentials", code="invalid_credentials", verified=False, wait_s=0)
    return result


def _refund_helper_attempt_now(attempt_id: int | None) -> None:
    """Give back a reserved try in its own transaction: the proof was refused before it was checked."""
    if attempt_id is not None:
        with _helper_write_tx() as tx:
            _refund_helper_attempt(tx, attempt_id)


def _helper_factor_dummy(prov, pending_ref: str, proof: dict, pol: dict, client) -> Refused:
    """Run `prov`'s own check with no account, so an account the helper cannot verify (unknown, inactive, not local,
    or locked by the failure gate) costs the work a wrong proof costs: the built-in password check's dummy hash is
    this rule. Its outcome is never used. Answers the refusal a wrong proof gets."""
    from .enterprise.auth.helper_client import HelperRefused
    try:
        prov.verify(_helper_pending(pending_ref, None, client), None, proof, pol, client)
    except HelperRefused as e:
        if e.status == 400 and e.code == "bad_request":
            return Refused(400, e.error, code="bad_request", field="proof")
        if e.status == 401 and e.error:
            return Refused(401, e.error, code="invalid_credentials", verified=False, wait_s=0)
    except Exception:  # noqa: BLE001 - timing work only
        pass
    return Refused(401, "invalid credentials", code="invalid_credentials", verified=False, wait_s=0)


def _helper_signin_user(tx, ref_hash: bytes, prov, req: dict, proof: dict, *, by_name: bool = False):
    """The account a helper factor is checked against, resolved here and never taken from the service's `user_id`:
    the account an earlier factor of this pending sign-in proved (its live `signin_proof`), else the name in the proof
    for a first factor (`by_name`: for any factor, as a challenge decides nothing). A `user_id` or name the service
    also sends must agree with it (403). None when no account is resolved."""
    proved_uid = _repos().signin.proof_user(tx, ref_hash)
    named = str((proof or {}).get("username") or req.get("username") or "").strip()
    if proved_uid:
        user = _repos().users.get_by_id(tx, proved_uid)
        if user is not None and named and named.casefold() != str(user.username).casefold():
            raise Refused(403, "pending sign-in does not match account", code="forbidden")
    elif named and (by_name or "first" in getattr(prov, "roles", ())):
        user = _repos().users.get_by_username(tx, named)
    else:
        user = None
    claimed = str(req.get("user_id") or "").strip()
    if claimed and user is not None and claimed != user.id:
        raise Refused(403, "pending sign-in does not match account", code="forbidden")
    return user


# ---------- PostgreSQL Auth, PKCE, Step-Up, Factor & LDAP Operations (CONTRACT.md §6.2) ----------

def _enterprise_factor_begin(req: dict) -> dict:
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    pending_ref = req.get("pending_ref")
    if not isinstance(pending_ref, str) or not pending_ref.strip():
        raise Refused(400, "pending_ref is required", field="pending_ref")
    provider = (req.get("provider") or "").strip().lower()
    prov = _helper_provider(provider)
    toggles = _pg_get_toggles()
    if not toggles.get("local_accounts", True):
        raise Refused(403, "Local account authentication is disabled", code="forbidden")
    # every helper-verified provider, the built-in ones included: its own begin, as root. A challenge decides nothing,
    # so an account it cannot resolve gets one too (no answer here tells a known name from an unknown one).
    client = _helper_client_ctx(req)
    with _store().write.helper() as tx:
        user = _helper_signin_user(tx, _sha256_bytes(pending_ref.strip()), prov, req, {}, by_name=True)
    with _store().read.helper() as rtx:
        account = _helper_account_ref(rtx, user) if user is not None and user.active else None
        pol = _pg_load_policy(rtx)
    if account is not None and not prov.applicable(account, pol, client):
        raise Refused(400, f"provider {provider!r} is not applicable", code="factor_not_applicable",
                      field="provider")
    ch = prov.begin(_helper_pending(pending_ref.strip(), account.id if account else None, client), account, pol,
                    client)
    challenge = {"provider_id": prov.id, "input_kind": ch.input_kind, "data": dict(ch.data or {})}
    return {"challenge": challenge}


def _enterprise_factor_verify(req: dict) -> dict:
    """Universal local factor verification in the root helper (R1, F-066, §8.4). Every factor is its registered
    provider's own check, as root; the account is the one the helper resolves from the pending sign-in's proof."""
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    pending_ref = req.get("pending_ref")
    if not isinstance(pending_ref, str) or not pending_ref.strip():
        raise Refused(400, "pending_ref is required", field="pending_ref")
    ref_hash = _sha256_bytes(pending_ref.strip())
    provider = (req.get("provider") or "").strip().lower()
    prov = _helper_provider(provider)
    proof = req.get("proof")
    if not isinstance(proof, dict):
        raise Refused(400, "proof must be an object", field="proof")
    toggles = _pg_get_toggles()
    if not toggles.get("local_accounts", True):
        raise Refused(403, "Local account authentication is disabled", code="forbidden")

    client = _helper_client_ctx(req)
    ref = pending_ref.strip()
    with _store().write.helper() as tx:
        user = _helper_signin_user(tx, ref_hash, prov, req, proof)
    with _store().read.helper() as rtx:
        account = _helper_account_ref(rtx, user) if user is not None else None
        pol = _pg_load_policy(rtx)
    if user is None or not user.active or user.source != "local":
        # an account the helper cannot verify costs the provider's own work, as a wrong proof does
        raise _helper_factor_dummy(prov, ref, proof, pol, client)
    if not prov.applicable(account, pol, client):
        raise Refused(400, f"provider {provider!r} is not applicable", code="factor_not_applicable",
                      field="provider")
    # T1: the failure-gate try is committed BEFORE the secret is checked; a locked account costs the same work
    try:
        attempt_id = _reserve_helper_attempt(user.id)
    except Refused:
        _helper_factor_dummy(prov, ref, proof, pol, client)
        raise
    result = _registered_factor_verify(prov, account, ref, proof, pol, client, attempt_id)
    factor_amr = tuple(str(a) for a in (result.amr or ()))
    cred_id = str(result.credential_id or "")
    # T2: refund the try and record the proof
    with _helper_write_tx() as tx:
        _refund_helper_attempt(tx, attempt_id)
        satisfied = _merge_signin_proof(tx, ref_hash, user.id, prov.id, factor_amr, cred_id)
    return {
        "verified": True,
        "user_id": user.id,
        "amr": list(factor_amr),
        "phishing_resistant": bool(prov.phishing_resistant and result.phishing_resistant),
        "credential_id": cred_id,
        "satisfied": list(satisfied),
        "wait_s": 0,
    }


def _enterprise_session_create_local(req: dict) -> dict:
    """Mint a local session atomically via `auth.session_mint`, sealing ONLY `kind == 'browser'` at `aal >= SEAL_MIN_AAL`
    (revision 5 §8.4, §8.5)."""
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    pending_ref = req.get("pending_ref")
    if not isinstance(pending_ref, str) or not pending_ref.strip():
        raise Refused(400, "pending_ref is required", field="pending_ref")
    ref_hash = _sha256_bytes(pending_ref.strip())
    kind = req.get("kind") or "browser"
    if kind not in ("browser", "client"):
        raise Refused(400, "kind must be browser or client", field="kind")
    client_type = str(req.get("client_type") or "")[:32]
    client_ip = _inet_or_none(req.get("client_ip") or req.get("client"))
    user_agent = str(req.get("user_agent") or "")[:512]
    toggles = _pg_get_toggles()
    if not toggles.get("local_accounts", True):
        raise Refused(403, "Local account authentication is disabled", code="forbidden")

    from .enterprise import sessions as ent_sessions
    raw_token = ent_sessions.new_session_token()
    token_hash = _sha256_bytes(raw_token)
    auth_time = _utc_now()
    with _helper_write_tx() as tx:
        proof = _repos().signin.proof_take(tx, ref_hash)
        if proof is None:
            raise Refused(401, "no verified sign-in proof", code="invalid_credentials")
        # the session's factor time is when the helper last checked a factor for this sign-in (the proof's time),
        # not when it is minted: the recent-proof window (`_session_proof_fresh`) counts from the factor
        if isinstance(proof.created_at, datetime):
            proof_at = proof.created_at
            proof_at = (proof_at if proof_at.tzinfo is not None else proof_at.replace(tzinfo=timezone.utc))
            auth_time = min(auth_time, proof_at.astimezone(timezone.utc))
        user = _repos().users.get_by_id(tx, proof.user_id)
        if user is None or not user.active or user.source != "local":
            raise Refused(401, "account is inactive or not local", code="invalid_credentials")
        active_creds = _repos().credentials.list_meta(tx, user.id, state="active")
        active_ids = {c.id for c in active_creds}
        # each credential the proof was verified with must still be active; a proof with none is good only when
        # every factor it holds is one with no credential of its own (`credential_type` None)
        if not set(proof.credential_ids) <= active_ids or (
            not proof.credential_ids and not _credential_free(proof.satisfied)
        ):
            raise Refused(401, "verified credential is no longer active", code="invalid_credentials")
        has_second = any(c.type != "password" for c in active_creds)
        aal = _compute_aal_from_satisfied(proof.satisfied)
        if has_second and aal < 2:
            raise Refused(403, "second factor verification required", code="mfa_required")
        # Seal ONLY browser sessions with aal >= SEAL_MIN_AAL (never client sessions). A seal holds only while its
        # recorded credentials stay active (§8.5), so a proof from factors with no credential of their own has
        # nothing to record: that session is minted unsealed, as a step-up with no credential leaves it.
        should_seal = (kind == "browser" and aal >= SEAL_MIN_AAL and bool(proof.credential_ids))
        session_id, is_sealed = _repos().sessions.mint_local(
            tx,
            user_id=user.id,
            token_hash=token_hash,
            kind=kind,
            client_type=client_type,
            amr=proof.amr,
            aal=aal,
            phishing_resistant=False,
            auth_time=auth_time,
            client_ip=client_ip,
            user_agent=user_agent,
            seal=should_seal,
            credential_ids=proof.credential_ids if should_seal else (),
        )
        is_sealed = bool(is_sealed and should_seal)
    return {
        "token": raw_token,
        "session_id": session_id,
        "sealed": is_sealed,
        "amr": list(proof.amr),
        "aal": aal,
        "auth_time": float(auth_time.timestamp()),
    }


def _enterprise_pkce_create_local(req: dict) -> dict:
    """Insert a helper-minted single-use PKCE authorization code from a valid, unrestricted local browser session."""
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    if row.source != "local" or row.kind != "browser":
        raise Refused(403, "a local browser session is required for local PKCE hand-off", code="forbidden")
    if row.restrictions:
        if "change_password" in row.restrictions:
            raise Refused(403, "password change required before client sign-in", code="password_change_required")
        raise Refused(403, "factor enrolment required before client sign-in", code="mfa_enroll_required")
    code_challenge = str(req.get("code_challenge") or "").strip()
    if not _PKCE_CHALLENGE_RE.fullmatch(code_challenge):
        raise Refused(400, "invalid code_challenge", field="code_challenge")
    redirect_uri = str(req.get("redirect_uri") or "").strip()
    if not _valid_pkce_redirect_uri(redirect_uri):
        raise Refused(400, "invalid redirect_uri", field="redirect_uri")
    client_type = str(req.get("client_type") or "client").strip()[:32] or "client"
    raw_code = secrets.token_urlsafe(32)
    code_hash = _sha256_bytes(raw_code)
    expires_at = _utc_now() + timedelta(seconds=_PKCE_CODE_TTL_S)
    with _helper_write_tx() as tx:
        _repos().sessions.pkce_put_local(
            tx,
            code_hash=code_hash,
            user_id=row.user_id,
            client_type=client_type,
            code_challenge=code_challenge,
            redirect_uri=redirect_uri,
            amr=row.amr,
            aal=row.aal,
            phishing_resistant=row.phishing_resistant,
            auth_time=row.auth_time,
            ttl_s=_PKCE_CODE_TTL_S,
        )
    return {"code": raw_code, "expires_at": float(expires_at.timestamp())}


def _enterprise_pkce_exchange(req: dict) -> dict:
    """Exchange a helper-minted local PKCE code for an unsealed client session via `auth.session_mint` (D-08, §8.5)."""
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    raw_code = req.get("code")
    if not isinstance(raw_code, str) or not raw_code.strip():
        raise Refused(400, "code is required", field="code")
    verifier = req.get("code_verifier")
    if not isinstance(verifier, str) or not _PKCE_VERIFIER_RE.fullmatch(verifier):
        raise Refused(400, "invalid code_verifier", field="code_verifier")
    raw_redirect = req.get("redirect_uri")
    # every code this helper mints carries its redirect_uri (`_enterprise_pkce_create_local`), so the exchange always
    # names it: none given is compared as "" and the code is spent unredeemed, as with a wrong one
    redirect_uri = raw_redirect.strip() if isinstance(raw_redirect, str) else ""
    client_ip = _inet_or_none(req.get("client_ip") or req.get("client"))
    user_agent = str(req.get("user_agent") or "")[:512]
    code_hash = _sha256_bytes(raw_code.strip())
    verifier_s256 = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    from .enterprise import sessions as ent_sessions
    raw_token = ent_sessions.new_session_token()
    token_hash = _sha256_bytes(raw_token)
    with _helper_write_tx() as tx:
        res = _repos().sessions.pkce_exchange_local(
            tx,
            code_hash=code_hash,
            verifier_s256=verifier_s256,
            redirect_uri=redirect_uri,
            token_hash=token_hash,
            client_ip=client_ip,
            user_agent=user_agent,
        )
    if res.status != "ok" or not res.session_id:
        raise Refused(401, "invalid or expired PKCE code", code="invalid_code")
    auth_time = res.auth_time or _utc_now()
    return {
        "token": raw_token,
        "session_id": res.session_id,
        "user_id": res.user_id,
        "auth_method": res.auth_method or "local",
        "amr": list(res.amr or ("pwd",)),
        "aal": int(res.aal or 1),
        "phishing_resistant": bool(res.phishing_resistant),
        "auth_time": float(auth_time.timestamp()),
    }


def _registered_factor_step_up(prov, row, req: dict, proof: dict) -> dict:
    """Step-up with a registered helper-verified provider (the built-in ones included): its own verify, as root.
    Assurance only rises: aal 2 needs two factor kinds (the session's and the provider's, from the registry)."""
    client = _helper_client_ctx(req)
    with _store().read.helper() as rtx:
        user = _pg_get_user(row.user_id, tx=rtx)
        if user is None or not user.active or user.source != "local":
            raise Refused(401, "enterprise session required")
        account = _helper_account_ref(rtx, user)
        pol = _pg_load_policy(rtx)
    if not prov.applicable(account, pol, client):
        raise Refused(400, f"provider {prov.id!r} is not applicable", code="factor_not_applicable", field="provider")
    attempt_id = _reserve_helper_attempt(row.user_id)
    result = _registered_factor_verify(prov, account, "step-up:" + row.session_id, proof, pol, client, attempt_id)
    factor_amr = tuple(str(a) for a in (result.amr or ()))
    factor_cred_id = str(result.credential_id or "")
    kind = _provider_kind(prov.id)
    kinds = {_AMR_KINDS[a] for a in row.amr if a in _AMR_KINDS} | ({kind} if kind else set())
    new_amr = tuple(dict.fromkeys((*row.amr, *factor_amr)))
    new_aal = max(int(row.aal), 2 if len(kinds) >= 2 else 1)
    new_phr = bool(row.phishing_resistant or (prov.phishing_resistant and result.phishing_resistant))
    # only a second-class factor moves auth_time: a password (knowledge) step-up never does, at any aal
    auth_time = max(row.auth_time, _utc_now()) if kind in ("possession", "inherence") else row.auth_time
    with _helper_write_tx() as tx:
        _refund_helper_attempt(tx, attempt_id)
        added: list[str] = []
        if row.kind == "browser" and not row.sealed and new_aal >= SEAL_MIN_AAL:
            pw_row = _repos().credentials.get_password_phc(tx, row.user_id)
            if pw_row is not None:
                added.append(pw_row[0])
        if factor_cred_id:
            added.append(factor_cred_id)
        is_sealed = _repos().sessions.step_up_local(
            tx,
            session_id=row.session_id,
            new_aal=new_aal,
            new_amr=new_amr,
            new_phishing_resistant=new_phr,
            auth_time=auth_time,
            added_credential_ids=tuple(dict.fromkeys(added)),
        )
        tx.event(
            "auth.step_up",
            {"type": "hub", "id": row.user_id, "name": row.username},
            {"type": "user", "id": row.user_id, "name": row.username},
            {"method": prov.id, "aal": str(new_aal), "ip": client.client_ip},
        )
    return {
        "session_id": row.session_id,
        "aal": new_aal,
        "amr": list(new_amr),
        "phishing_resistant": new_phr,
        "auth_time": float(auth_time.timestamp()),
        "sealed": bool(is_sealed),
    }


def _enterprise_factor_step_up(req: dict) -> dict:
    """Verify an additional/fresh local factor for a live session, raising assurance upward only and sealing ONLY
    browser sessions when `aal >= SEAL_MIN_AAL` (§8.4, §8.5). Every factor is its registered provider's own check."""
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    if row.source != "local":
        raise Refused(400, "MFA for this account is handled by its identity provider", code="factor_not_applicable")
    provider = (req.get("provider") or "").strip().lower()
    prov = _helper_provider(provider)
    proof = req.get("proof")
    if not isinstance(proof, dict):
        raise Refused(400, "proof must be an object", field="proof")
    if _provider_kind(provider) == "knowledge" and int(row.aal) >= 2:
        raise Refused(
            403,
            "knowledge-only step-up cannot refresh an AAL2 session",
            code="factor_not_applicable",
            field="provider",
        )
    return _registered_factor_step_up(prov, row, req, proof)


def _verify_step_up_proof_in_tx(tx, user_id: str, step_up_proof: dict | None) -> bool:
    """Verify an inline `step_up_proof` (`code`/`current_code`/`recovery_code`) against active TOTP or recovery codes."""
    from .enterprise import mfa
    if not isinstance(step_up_proof, dict):
        return False
    code = (
        step_up_proof.get("code")
        or step_up_proof.get("current_code")
        or step_up_proof.get("mfa_code")
        or step_up_proof.get("recovery_code")
    )
    if not isinstance(code, str) or not code.strip():
        return False
    totp_row = _repos().credentials.get_totp_for_update(tx, user_id)
    if totp_row is not None:
        cid, seed_enc, last_step = totp_row
        try:
            seed = _open_totp_seed(user_id, seed_enc, cid)
        except ValueError:
            seed = ""
        if seed:
            ok, matched_step = mfa.verify_totp(seed, code.strip(), last_step=last_step)
            if ok:
                _repos().credentials.update_totp_step(tx, cid, matched_step)
                return True
    cred_id = _repos().credentials.consume_recovery_code(
        tx, user_id, lambda stored: _verify_recovery_hash(code, stored),
    )
    return cred_id is not None


def _enterprise_factor_enrol_begin(req: dict) -> dict:
    """Begin local second-factor enrolment in PostgreSQL (replaces `enterprise_mfa_enrol_begin`)."""
    from .enterprise import mfa
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    uid = _text(req, "user_id", 128, word=True) if req.get("user_id") else row.user_id
    if uid != row.user_id:
        raise Refused(403, "valid enterprise session required for factor enrolment")
    provider = (req.get("provider") or "").strip().lower()
    _helper_provider(provider)
    if provider != "totp":
        raise Refused(400, f"provider {provider!r} does not support enrolment", code="factor_not_applicable", field="provider")
    name = str(req.get("name") or "").strip()[:64]
    with _store().read.helper() as rtx:
        user = _repos().users.get_by_id(rtx, uid)
        if user is None or not user.active or user.source != "local":
            raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
        active_creds = _repos().credentials.list_meta(rtx, uid, state="active")
        pol = _pg_load_policy(rtx)
    has_existing = any(c.type != "password" for c in active_creds)
    demo.stop()

    attempt_id = _reserve_helper_attempt(uid, _session_check_limit(pol))
    secret = mfa.generate_totp_secret()

    with _helper_write_tx() as tx:
        if has_existing:
            if not _verify_step_up_proof_in_tx(tx, uid, req.get("step_up_proof")):
                raise Refused(403, "current MFA code is required to re-enroll", field="step_up_proof")
        elif getattr(mfa, "FIRST_ENROL_NEEDS_CODE", True):
            enrol_code = str(req.get("enrol_code") or "").strip()
            if not enrol_code:
                raise Refused(
                    403, "an enrolment code from an administrator is required", field="enrol_code",
                    code="enrol_code_required",
                )
            stored_hash = _repos().credentials.consume_enrol_code(tx, uid)
            if not stored_hash or not _verify_enrol_code_hash(enrol_code, stored_hash):
                raise Refused(403, "invalid or expired enrolment code", field="enrol_code", code="invalid_enrol_code")
        _refund_helper_attempt(tx, attempt_id)
        credential_id, expires_at = _repos().credentials.begin_pending_totp(
            tx, uid, lambda cid: _seal_totp_seed(uid, secret, cid), name=name, ttl_s=_ENROL_PENDING_TTL_S,
        )
    plain_recovery = _derive_recovery_codes(uid, credential_id)
    uri = mfa.provisioning_uri(secret, user.username)
    return {
        "credential_id": credential_id,
        "data": {
            "secret": secret,
            "uri": uri,
            "qr_svg": mfa.qr_svg(uri),
            "recovery_codes": plain_recovery,
        },
        "expires_at": float(expires_at.timestamp()),
    }


def _enterprise_factor_enrol_confirm(req: dict) -> dict:
    """Confirm pending local second-factor enrolment (replaces `enterprise_mfa_enrol_confirm`, preserves F-064)."""
    from .enterprise import mfa
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    uid = _text(req, "user_id", 128, word=True) if req.get("user_id") else row.user_id
    if uid != row.user_id:
        raise Refused(403, "valid enterprise session required for factor enrolment")
    provider = (req.get("provider") or "").strip().lower()
    _helper_provider(provider)
    if provider != "totp":
        raise Refused(400, f"provider {provider!r} does not support enrolment", code="factor_not_applicable", field="provider")
    proof = req.get("proof")
    if not isinstance(proof, dict):
        raise Refused(400, "proof must be an object", field="proof")
    code = proof.get("code") or proof.get("totp")
    if not isinstance(code, str) or not code.strip():
        raise Refused(400, "code is required", field="proof")
    asked_cid = str(req.get("credential_id") or "").strip() or None
    with _store().read.helper() as rtx:
        user = _repos().users.get_by_id(rtx, uid)
        if user is None or not user.active or user.source != "local":
            raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
    demo.stop()
    attempt_id, fails = _reserve_helper_attempt_counted(uid)

    broken_exc: Exception | None = None
    wrong_exc: Refused | None = None
    with _helper_write_tx() as tx:
        pending = _get_pending_totp(tx, uid, credential_id=asked_cid)
        if pending is None:
            raise Refused(400, "no pending MFA enrollment")
        pending_cid, seed_enc = pending
        try:
            seed = _open_totp_seed(uid, seed_enc, pending_cid)
        except ValueError as e:
            _refund_helper_attempt(tx, attempt_id)
            broken_exc = e
        else:
            ok, matched_step = mfa.verify_totp(seed, code.strip(), last_step=0)
            if not ok:
                wrong_exc = Refused(400, "invalid TOTP verification code", field="proof", code="invalid_mfa_code")
                if fails < _ENROL_CONFIRM_MAX_FAILS:
                    raise wrong_exc
                # the fifth wrong code in the window drops the pending enrolment; it is begun again from a new secret
                _repos().credentials.revoke_credential(tx, uid, pending_cid)
            else:
                _refund_helper_attempt(tx, attempt_id)
                plain_recovery = _derive_recovery_codes(uid, pending_cid)
                recovery_hashes = [mfa._hash_recovery_code(c) for c in plain_recovery]
                totp_meta, _recovery_cid = _repos().credentials.confirm_pending_totp(
                    tx, uid, pending_cid, matched_step, recovery_hashes,
                )
                # Clear earlier seals, revoke other sessions, and promote the enrolling session to aal>=2 (F-064)
                _repos().sessions.clear_seals(tx, user_id=uid)
                keep_sid = row.session_id
                revoked_others = _delete_user_sessions_helper(tx, uid, except_session_id=keep_sid)
                new_amr = tuple(dict.fromkeys((*row.amr, "otp")))
                new_aal = max(int(row.aal), 2)
                added: list[str] = []
                pw_row = _repos().credentials.get_password_phc(tx, uid)
                if pw_row is not None:
                    added.append(pw_row[0])
                added.append(totp_meta.id)
                _repos().sessions.step_up_local(
                    tx,
                    session_id=keep_sid,
                    new_aal=new_aal,
                    new_amr=new_amr,
                    new_phishing_resistant=bool(row.phishing_resistant),
                    auth_time=max(row.auth_time, _utc_now()),
                    added_credential_ids=tuple(dict.fromkeys(added)),
                )
                tx.event(
                    "auth.mfa_enrolled",
                    {"type": "hub", "id": user.username},
                    {"type": "user", "id": user.id, "name": user.username},
                    {"username": user.username, "method": "totp"},
                )
    if wrong_exc is not None:
        raise wrong_exc
    if broken_exc is not None:
        _root_store_broken(broken_exc)
        raise Refused(409, _NO_ROOT_FACTOR)
    return {
        "credential": _cred_meta_dict(totp_meta),
        "revoked_others": int(revoked_others),
    }


def _enterprise_factor_revoke(req: dict) -> dict:
    """Revoke a local second-factor credential (replaces `enterprise_mfa_set` disable-only; refuses trusted tokens)."""
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    is_self = bool(_CALLER.get("self_revoke"))
    cred_id = _text(req, "credential_id", 128, word=True)
    with _store().read.helper() as rtx:
        if req.get("user_id") or req.get("username"):
            target = _resolve_enterprise_user_pg(req, tx=rtx)
        else:
            target = _pg_get_user(row.user_id, tx=rtx)
            if target is None:
                raise Refused(404, "user not found")
        active_creds = _repos().credentials.list_meta(rtx, target.id, state="active")
        second_required = _repos().credentials.second_factor_required(rtx, target.id)
    uid = target.id
    target_cred = next((c for c in active_creds if c.id == cred_id), None)
    if target_cred is None:
        raise Refused(404, f"credential {cred_id!r} not found", field="credential_id")
    if target_cred.type == "password":
        raise Refused(400, "password credential cannot be revoked", code="factor_not_applicable", field="credential_id")
    remaining_second = [c for c in active_creds if c.type not in ("password", "recovery_codes") and c.id != cred_id]
    if is_self and second_required and not remaining_second:
        raise Refused(
            409,
            "cannot remove the last second factor while required by policy",
            code="last_factor_required",
        )
    if is_self:
        if not row.sealed:
            raise Refused(
                403,
                "changing the second factor the Hub holds needs a sign-in on the Hub page with it",
                field="enterprise_session",
            )
        step_up_proof = req.get("step_up_proof")
        fresh_by_proof = False
        if step_up_proof is not None:
            proof_map = step_up_proof if isinstance(step_up_proof, dict) else {}
            pw_proof = proof_map.get("password")
            has_code = any(isinstance(proof_map.get(k), str) and proof_map.get(k).strip()
                           for k in ("code", "current_code", "mfa_code", "recovery_code"))
            attempt_id = _reserve_helper_attempt(uid)
            if isinstance(pw_proof, str) and pw_proof:
                with _store().read.helper() as rtx:
                    pw_row = _repos().credentials.get_password_phc(rtx, uid)
                if pw_row is None or not _verify_password_phc(pw_proof, pw_row[1])[0]:
                    raise Refused(401, "password is incorrect", field="step_up_proof")
            if has_code or not (isinstance(pw_proof, str) and pw_proof):
                with _helper_write_tx() as tx:      # a code given with the password is checked as well
                    if not _verify_step_up_proof_in_tx(tx, uid, step_up_proof):
                        raise Refused(401, "invalid MFA code", field="step_up_proof")
            with _helper_write_tx() as tx:
                _refund_helper_attempt(tx, attempt_id)
            fresh_by_proof = has_code
        # a second factor checked in this request, or a session whose own factor is fresh enough: the seal alone
        # (which the service relays with every Hub request) does not remove the factor behind it; a password does
        # not stand in for the factor it is removing
        if not fresh_by_proof:
            max_age = _root_op_max_age_s()
            if not _session_proof_fresh(row, max_age):
                raise _step_up_refused(max_age)
    demo.stop()
    # recovery codes stand in for the second factors: with the last one gone they go too, or they would be a second
    # factor of their own (and keep the account's MFA on)
    orphan_codes = [] if target_cred.type == "recovery_codes" or remaining_second else [
        c.id for c in active_creds if c.type == "recovery_codes"
    ]
    with _helper_write_tx() as tx:
        revoked = _repos().credentials.revoke_credential(tx, uid, cred_id)
        if revoked:
            for code_id in orphan_codes:
                _repos().credentials.revoke_credential(tx, uid, code_id)
            _repos().sessions.clear_seals(tx, user_id=uid)
            # the account's sessions go with the factor, in this transaction; one's own revoke keeps the session
            # asking (the factors left still meet the policy: the last required one is refused above)
            _delete_user_sessions_helper(tx, uid, except_session_id=row.session_id if is_self else None)
            tx.event(
                "auth.factor_revoked",
                {"type": "hub", "id": uid, "name": target.username},
                _caller_actor(),
                {"target": target.username, "credential_id": cred_id, "type": target_cred.type},
            )
    return {"revoked": bool(revoked)}


def _enterprise_enrol_code_issue(req: dict) -> dict:
    """Issue an administrator's single-use enrolment code for a local account (replaces `enterprise_mfa_enrol_code`)."""
    from .enterprise import mfa
    with _store().read.helper() as rtx:
        target = _resolve_enterprise_user_pg(req, tx=rtx)
    if target.source != "local":
        raise Refused(400, "MFA of an SSO account is handled by its identity provider", field="user_id")
    raw = secrets.token_hex(8).upper()
    code = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}"
    code_hash = mfa._hash_recovery_code(code)
    issued_by = _CALLER.get("username") or _CALLER.get("user_id") or "root"
    with _helper_write_tx() as tx:
        expires_at = _repos().credentials.issue_enrol_code(
            tx, target.id, code_hash, issued_by, ttl_s=_ENROL_CODE_TTL_S,
        )
        tx.event(
            "enterprise.user_changed",
            {"type": "hub", "id": target.id, "name": target.username},
            _caller_actor(),
            {"target": target.username, "action": "mfa_enrol_code_issued", "role": target.role_id,
             **({"delegated": "1"} if _delegated_caller() else {})},
        )
    return {"enrol_code": code, "expires_at": int(expires_at.timestamp()), "ttl_s": _ENROL_CODE_TTL_S}


def _enterprise_ldap_claim(req: dict) -> dict:
    """Re-key LDAP accounts from a renamed directory host to the currently configured LDAP issuer in one tx."""
    from .enterprise import ldap_auth
    old_host = _text(req, "old_host", 512)
    old_issuer = ldap_auth.server_identity({"url": old_host if "://" in old_host else f"ldap://{old_host}"})
    if not old_issuer:
        raise Refused(400, "Name the old directory host", field="old_host")
    with _store().read.helper() as rtx:
        pol = _pg_load_policy(rtx)
    new_issuer = ldap_auth.server_identity(pol.get("ldap") or {})
    if not new_issuer:
        raise Refused(400, "No LDAP server is configured", field="old_host")
    if old_issuer == new_issuer:
        raise Refused(400, "The old host is the directory configured now", field="old_host")
    demo.stop()
    with _helper_write_tx() as tx:
        claimed_ids = _repos().users.claim_ldap_issuer(tx, old_issuer, new_issuer)
        for uid in claimed_ids:
            tx.event(
                "enterprise.user_changed",
                {"type": "hub", "id": uid},
                _caller_actor(),
                {"target": uid, "action": "ldap_claimed", "role": ""},
            )
    return {"claimed_ids": list(claimed_ids)}


def _seal_ids(req: dict) -> list[str]:
    ids = req.get("session_ids")
    if not isinstance(ids, list) or not ids or len(ids) > 10000 or not all(isinstance(i, str) and i for i in ids):
        raise Refused(400, "session_ids must be a list of session ids, or all: true", field="session_ids")
    return ids


def _session_seals_drop(req: dict) -> dict:
    """The Hub page's session revocations, whole in one transaction: the seals of those sessions (F-002), the
    sessions themselves and one `enterprise.session_revoked` event each. `all`: every seal (revoke-all has its own
    op)."""
    with _helper_write_tx() as tx:
        if req.get("all") is True:
            return {"dropped": _repos().sessions.clear_seals(tx, all_seals=True)}
        ids = _seal_ids(req)
        dropped = _repos().sessions.clear_seals(tx, session_ids=ids)
        revoked = _repos().sessions.delete_sessions_by_id(tx, ids)
        for sid in revoked:
            tx.event(
                "enterprise.session_revoked",
                {"type": "hub", "id": sid},
                _caller_actor(),
                {"target": sid, "session_id": sid, "reason": "admin_revoke"},
            )
        return {"dropped": dropped, "revoked": len(revoked)}


def _session_seals_forget(req: dict) -> dict:
    """The kit server's own removals (sessions.py: revoke, cap, expiry): their seals go. Takes nothing but ids."""
    with _helper_write_tx() as tx:
        if req.get("all") is True:
            return {"dropped": _repos().sessions.clear_seals(tx, all_seals=True)}
        return {"dropped": _repos().sessions.clear_seals(tx, session_ids=_seal_ids(req))}


def _session_unseal(req: dict) -> dict:
    """The kit server's sign-out: the seal of the session `_access` resolved from the request's own token."""
    row = _CALLER.get("row")
    if row is not None and row.sealed:
        with _helper_write_tx() as tx:
            _repos().sessions.clear_seals(tx, session_ids=[row.session_id])
    return {}


def _enterprise_change_password(req: dict) -> dict:
    with _store().read.helper() as rtx:
        target = _resolve_enterprise_user_pg(req, tx=rtx)
        pol = _pg_load_policy(rtx)
    uid = target.id
    if target.source != "local":
        raise Refused(400, "password change is only supported for local accounts", field="user_id")
    ent_tok = req.get("enterprise_session")
    row = None
    need_factor_proof = False
    if isinstance(ent_tok, str) and ent_tok.strip():
        row = _validate_helper_session(ent_tok.strip(), renew_seal=False)
        if row is None or row.user_id != uid:
            raise Refused(403, "valid enterprise session required for password change")
        # a session of an account that holds a second factor, sealed or not (the Hub's, which the service relays, or
        # a client's), changes the password only with a recent factor: one the helper verified within the window,
        # or a second-factor code in this request (`step_up_proof`, checked below in the write). The current
        # password alone is no fresh proof against a service that saw it at sign-in.
        if (row.sealed or _pg_has_second_factor(uid)) and "enterprise_change_password" in _FRESH_PROOF_OPS:
            max_age = _root_op_max_age_s()
            if not _session_proof_fresh(row, max_age):
                if not isinstance(req.get("step_up_proof"), dict):
                    raise _step_up_refused(max_age)
                need_factor_proof = True
    else:
        if not _pg_setup_code_fallback_effective():
            raise Refused(401, "enterprise session required")
        _check_code(req.get("code"), req.get("client"))
        _emit_code_used("enterprise_change_password", req, reason="code_only")   # a reason, not a field
    current_pw = req.get("current_password")
    if not isinstance(current_pw, str) or not current_pw:
        raise Refused(400, "current_password is required", field="current_password")
    new_pw = req.get("new_password") if req.get("new_password") is not None else req.get("password")
    if not isinstance(new_pw, str) or not new_pw:
        raise Refused(400, "new_password is required", field="new_password")
    # F-090: only the session that asks may be kept, and its id comes from ctx.begin_user, never from the request
    asked = req.get("keep_session_id")
    own_id = row.session_id if row is not None else ""
    keep_session_id = asked if own_id and isinstance(asked, str) and hmac.compare_digest(asked, own_id) else None
    demo.stop()

    attempt_id = _reserve_helper_attempt(uid, _session_check_limit(pol))
    history_keep = int((pol.get("password") or {}).get("history_count", 5))
    with _store().read.helper() as rtx:
        pw_row = _repos().credentials.get_password_phc(rtx, uid)
        history_phcs = _repos().credentials.get_password_history(rtx, uid, limit=max(history_keep, 1)) if history_keep > 0 else []
    if pw_row is None or not _verify_password_phc(current_pw, pw_row[1])[0]:
        raise Refused(401, "current password is incorrect", field="current_password")
    _validate_new_password(new_pw, pol, history_phcs=history_phcs)
    new_phc = _hash_password_phc(new_pw)
    actor = {"type": "user", "id": uid, "name": target.username} if row is not None else {"type": "page"}
    with _helper_write_tx() as tx:
        if need_factor_proof and not _verify_step_up_proof_in_tx(tx, uid, req.get("step_up_proof")):
            raise _step_up_refused(_root_op_max_age_s())      # nothing changed; the try stays counted
        _refund_helper_attempt(tx, attempt_id)
        new_pw_cred_id = _repos().credentials.set_password(
            tx, uid, new_phc, history_keep=history_keep, clear_must_change=True,
        )
        _repos().sessions.clear_seals(tx, user_id=uid)
        _delete_user_sessions_helper(tx, uid, except_session_id=keep_session_id)
        # Re-seal only the caller's own previously sealed browser session with the new active password credential
        if keep_session_id and row is not None and row.sealed and row.kind == "browser" and row.aal >= SEAL_MIN_AAL:
            active_second = [c.id for c in _repos().credentials.list_meta(tx, uid, state="active") if c.type != "password"]
            if active_second:
                _repos().sessions.step_up_local(
                    tx,
                    session_id=row.session_id,
                    new_aal=row.aal,
                    new_amr=row.amr,
                    new_phishing_resistant=row.phishing_resistant,
                    auth_time=row.auth_time,             # a password never moves the factor time
                    added_credential_ids=(new_pw_cred_id, *active_second),
                )
        tx.event(
            "enterprise.user_changed",
            {"type": "hub", "id": uid, "name": target.username},
            actor,
            {"target": target.username, "action": "password_changed", "role": target.role_id},
        )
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


def _pg_get_decrypted_secret(name: str) -> str:
    from .enterprise import secrets_store
    with _store().read.helper() as tx:
        enc = _repos().secrets.get_config_secret(tx, name)
    if not enc:
        return ""
    try:
        return secrets_store.decrypt_secret(name, enc)
    except Exception:  # noqa: BLE001
        return ""


def _cert_ca_bundle(req: dict) -> dict:
    from .enterprise import certs, secrets_store
    if req.get("delete") is not True and req.get("bundle") is None:
        raise Refused(400, "bundle must be PEM text (or delete: true)", field="bundle")
    demo.stop()
    fresh = req.get("ldap_bind_password")
    if fresh is not None and (not isinstance(fresh, str) or not fresh or len(fresh) > 512):
        raise Refused(400, "ldap_bind_password must be a non-empty string", field="ldap_bind_password")
    before = _pg_get_decrypted_secret("ca_bundle")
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
    after = _pg_get_decrypted_secret("ca_bundle")
    with _store().read.helper() as rtx:
        has_ldap_pw = bool(_repos().secrets.get_config_secret(rtx, "ldap_bind_pw"))
    if after != before and has_ldap_pw:
        # F-071: the trust the LDAP server is checked against changed, a re-target: the stored bind password is not
        # sent under the new trust. A fresh one given with the change replaces it, else it is removed (type it again).
        updated_by = _CALLER.get("username") or _CALLER.get("user_id") or "root"
        with _helper_write_tx() as tx:
            if fresh:
                enc = secrets_store.encrypt_secret("ldap_bind_pw", fresh)
                _repos().secrets.set_config_secret(tx, "ldap_bind_pw", enc, updated_by)
            else:
                _repos().secrets.delete_config_secret(tx, "ldap_bind_pw")
                out["ldap_bind_password_cleared"] = True
                tx.event(
                    "enterprise.policy_changed",
                    {"type": "hub"},
                    _caller_actor(),
                    {"setting": "ldap", "state": "bind_password_cleared", "changes": "the CA bundle changed"},
                )
    _restart_kit()
    return out


def _cert_acme_renew(req: dict) -> dict:
    from .enterprise import acme_client
    pol = _pg_load_policy()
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
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    pol = _pg_load_policy()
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
    pems: list[bytes] = []
    try:
        bundle = _pg_get_decrypted_secret("ca_bundle")
    except Exception:  # noqa: BLE001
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
    _helper_event(
        "cert.changed",
        {"type": "hub", "id": "tls"},
        {
            "action": "acme_renewed",
            "subject": str(info.get("subject") or ""),
            "expires": str(info.get("not_after") or ""),
            "fingerprint": str(info.get("sha256_fingerprint") or ""),
        },
        {"type": "service", "name": "acme"},
    )
    _restart_kit()
    return {"cert": info}


def _enterprise_saml_sp_key(req: dict) -> dict:
    from .enterprise import saml_auth
    demo.stop()
    cert_pem, _ = saml_auth.ensure_sp_keypair()
    return {"ok": True, "sp_cert": cert_pem}


def _verify_scim_auth_pg(auth: str) -> bool:
    if not isinstance(auth, str):
        return False
    raw = auth.strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if not raw:
        return False
    with _store().read.helper() as tx:
        return _repos().federation.scim_token_matches(tx, _sha256_bytes(raw))


def _enterprise_scim_op(req: dict) -> dict:
    from .enterprise import scim, users
    if not _pg_get_toggles().get("scim_enabled"):
        raise Refused(403, "SCIM provisioning is disabled")
    auth = req.get("auth") or ""
    if not isinstance(auth, str) or not _verify_scim_auth_pg(auth):
        raise Refused(401, "invalid SCIM bearer token")
    action = _text(req, "action", 32, word=True)
    if action not in ("auth", "list", "get", "groups", "create", "delete", "patch"):
        raise Refused(400, f"unknown SCIM action {action!r}", field="action")
    # the kit server's /scim/v2 routes: account rows and the token hash are the helper's (design 4.2)
    if action == "auth":
        return {}
    try:
        if action == "list":
            start = req.get("start_index")
            count = req.get("count")
            flt = req.get("filter")
            return {"result": scim.list_users_response(
                start_index=start if isinstance(start, int) and start >= 1 else 1,
                count=min(count, 200) if isinstance(count, int) and count >= 0 else 100,     # SCIM maxResults
                filter_expr=flt if isinstance(flt, str) else None,
            )}
        if action == "groups":
            return {"result": scim.list_groups_response()}
        if action == "get":
            return {"user": scim.get_user_response(_text(req, "user_id", 128, word=True))}
        demo.stop()
        # the change and its enterprise.user_changed event are written here, in one transaction (scim._audit_change)
        client_ip = req["client"] if isinstance(req.get("client"), str) else ""
        if action == "create":
            payload = req.get("payload")
            if not isinstance(payload, dict):
                raise Refused(400, "payload must be an object", field="payload")
            return {"user": scim.create_user_from_scim(payload, client_ip=client_ip)}
        uid = _text(req, "user_id", 128, word=True)
        if action == "delete":
            return {"deleted": scim.delete_user_from_scim(uid, client_ip=client_ip)}
        payload = req.get("payload")
        if not isinstance(payload, dict):
            raise Refused(400, "payload must be an object", field="payload")
        before = scim.get_user_response(uid)
        updated = scim.patch_user_from_scim(uid, payload, client_ip=client_ip)
        role_changed = bool(before is not None and updated is not None
                            and before.get("roles") != updated.get("roles"))
        return {"user": updated, "role_changed": role_changed}
    except (scim.ScimError, users.UserError, ValueError) as e:
        raise Refused(400, str(e)) from e


def _approval_stamp(user_id: str, approved_at: float) -> str:
    """The helper's mark of one connector approval, `user_id` approving at `approved_at` (epoch seconds, to the
    millisecond): a MAC under the root-only key, which the web unit keeps with the grant and sends back with each
    re-check."""
    msg = f"sw:connector-approval:{user_id}:{float(approved_at):.3f}".encode("utf-8")
    return hmac.new(_mfa_key(create=True), msg, hashlib.sha256).hexdigest()


def _enterprise_approver_check(req: dict) -> dict:
    """For the kit server's web-unit approver check (F-069): whether one account is an active administrator. The
    account row is not the service's to read without that account's session (design 4.2); this answers one
    boolean and nothing else. At the approval itself the request carries the approval sign-in's session `token`:
    the helper reads that session through `ctx.begin_user` (never an assurance level sent by the web unit), and it
    must be the account's own, unrestricted, and meet the floor of an admin-class function write
    (`policy_eval.floor_ok`, `admin_min_aal`); an approval that passes with its `approved_at` is answered with the
    helper's `approval` stamp, which the grant keeps. A grant's later re-check (`recheck`) applies the approver rule
    without a floor, and only for an approval this account made: its `approval` must be the stamp the helper gave
    for this account and `approved_at`. Any other request is refused."""
    from .enterprise.auth import policy_eval
    uid = _text(req, "user_id", 128, word=True)
    token = req.get("token")
    recheck = req.get("recheck") is True
    approved_at = req.get("approved_at")
    if recheck:
        approval = req.get("approval")
        if (approved_at is None or not isinstance(approval, str)
                or not hmac.compare_digest(approval.encode("utf-8"),
                                           _approval_stamp(uid, approved_at).encode("utf-8"))):
            return {"approver": False}
    elif not (isinstance(token, str) and token.strip()):
        return {"approver": False}
    with _store().read.helper() as tx:
        rec = _repos().users.get_by_id(tx, uid)
        pol = _pg_load_policy(tx)
    ok = bool(rec is not None and rec.active and _connector_approver_role(rec.role_id, pol))
    if ok and not recheck:
        row = _validate_helper_session(token)
        ok = bool(row is not None and row.user_id == uid and not row.restrictions
                  and policy_eval.floor_ok(_row_principal(row), "admin_function", pol))
        if ok and approved_at is not None:
            return {"approver": True, "approval": _approval_stamp(uid, approved_at)}
    return {"approver": ok}


def _connector_approver_role(role_id: str, pol: dict) -> bool:
    """Who may approve a connector grant: plain RBAC, `devices.paired` RW (the function that governs device-level
    access), and the subset rule against what the grant will carry, the web unit's device role
    (`devices.web_role`): the approver must hold every permission the connector will act with."""
    web_role = str(((pol or {}).get("devices") or {}).get("web_role") or "").strip()
    return bool(
        isinstance(role_id, str) and role_id.strip() and web_role
        and _pg_role_allows(role_id, "devices.paired", _RW)
        and _pg_role_is_subset(web_role, role_id)
    )


# scim_managed: SCIM is the account's only role source, so the pass leaves its role alone
_LDAP_SYNC_FIELDS = ("id", "username", "role", "source", "active", "issuer", "subject", "external_id",
                     "disabled_by", "admin_class", "scim_managed")


def _enterprise_ldap_sync_op(req: dict) -> dict:
    """A Hub-started LDAP pass (the request's code or an administrator's session: `_access`): the kit server asked
    the directory; the helper reads the accounts (a page at a time) and makes the changes with root's own rules
    (`scheduler.apply_ldap_changes`: leavers deactivated, never refused; roles as `api.user_upsert_federated`
    computes them, administrator-class mappings refused, a Hub-given administrator role kept). The scheduled pass
    is root's own timer (filament-kit-ldap-sync.timer), not this op."""
    from .enterprise import policy as policy_mod, scheduler, users
    if not _pg_get_toggles().get("ldap_sso"):
        raise Refused(403, "LDAP sign-in is off")
    action = _text(req, "action", 32, word=True)
    if action == "accounts":
        offset = req.get("offset") if isinstance(req.get("offset"), int) and req["offset"] >= 0 else 0
        limit = req.get("limit") if isinstance(req.get("limit"), int) and 1 <= req["limit"] <= 500 else 500
        accounts = [u for u in users.list_users() if u.get("source") == "ldap"]
        page = accounts[offset:offset + limit]
        return {"accounts": [{k: u.get(k) for k in _LDAP_SYNC_FIELDS} for u in page],
                "more": offset + len(page) < len(accounts)}
    if action == "apply":
        demo.stop()
        changes = req.get("changes") or []
        for ch in changes:
            groups = ch.get("groups")
            if (not isinstance(ch.get("user_id"), str)
                    or ch.get("reason") not in (None, "disabled")
                    or (ch.get("deactivate") is not True and ch.get("reactivate") is not True
                        and not (isinstance(groups, list) and all(isinstance(g, str) for g in groups)))):
                raise Refused(400, "each change is {user_id, deactivate: true}, {user_id, reactivate: true} or "
                                   "{user_id, groups: [...]}", field="changes")
        # a session's caller is the built-in administrator only by its role; the code (or a grant from it) is the
        # administrator's credential
        role = _CALLER.get("role")
        caller_builtin = not role or _is_builtin_administrator(role)
        caller_user_id = str(_CALLER.get("user_id") or "")
        pol = policy_mod.load_policy()
        refused = _ldap_sync_refusals(pol, changes, role, caller_builtin, caller_user_id)
        allowed = [ch for ch in changes if ch["user_id"] not in refused]
        results = scheduler.apply_ldap_changes(pol, allowed, caller_builtin=caller_builtin,
                                               caller_role_id=str(role or ""),
                                               caller_user_id=caller_user_id) if allowed else {}
        results.update(refused)
        # every change refused to this caller (here, or by the scheduler's own check of it) is left out, named in
        # the reply and one security event; the last-administrator refusals are the scheduler's own events
        names = {uid: str((users.get_user(uid) or {}).get("username") or uid) for uid, res in results.items()
                 if _ldap_sync_caller_refused(res)}
        if names:
            with _helper_write_tx() as tx:
                for uid, name in names.items():
                    res = results[uid]
                    tx.event(
                        "enterprise.user_changed",
                        {"type": "hub", "id": uid, "name": name},
                        _caller_actor(),
                        {"target": name, "action": "ldap_sync_refused", "role": res.get("role") or "",
                         "reason": res.get("reason") or ""},
                    )
        return {"results": results}
    raise Refused(400, f"unknown LDAP sync action {action!r}", field="action")


def _ldap_sync_caller_refused(res: dict) -> bool:
    """A result of `scheduler.apply_ldap_changes` that refused the change to this caller (not to the rule of the last
    administrator, which is the scheduler's own event)."""
    return res.get("result") == "refused" or (res.get("result") == "admin_refused"
                                              and res.get("reason") == "caller_not_administrator")


def _ldap_sync_refusals(pol: dict, changes: list[dict], caller_role, caller_builtin: bool,
                        caller_user_id: str) -> dict[str, dict]:
    """The changes of a Hub-started LDAP pass its caller may not make, each on its own, as the results the scheduler
    gives them: `{user_id: {"result", "role", "reason"}}`. The caller's own account is never changed
    (`own_account`); an account holding `administrator` only by the built-in administrator (`admin_refused`,
    `caller_not_administrator`); for any other caller, a deactivation or reactivation needs its role to cover the
    account's current role, and a role change to cover the old and the new one (`not_subset`). The last-
    administrator rule is the scheduler's, in the transaction that deactivates. Root's own timer pass is not this
    op."""
    from .enterprise import users
    ldap_cfg = pol.get("ldap") or {}
    out: dict[str, dict] = {}
    for ch in changes:
        uid = ch["user_id"]
        target = users.get_user(uid)
        if target is None:
            continue                                    # the scheduler skips an account that is not there
        current = str(target.get("role") or "")
        why = ""
        if caller_user_id and uid == caller_user_id:
            why = "own_account"
        elif _is_builtin_administrator(current) and not caller_builtin:
            why = "caller_not_administrator"
        elif not caller_builtin and not _pg_role_is_subset(current, caller_role):
            why = "not_subset"
        elif not caller_builtin and isinstance(ch.get("groups"), list) and not target.get("scim_managed"):
            mapped = users.federated_role_for_groups(ldap_cfg, [g for g in ch["groups"] if isinstance(g, str)])
            if mapped != current and _pg_get_role(mapped) is not None and not _pg_role_is_subset(mapped, caller_role):
                why = "not_subset"
        if why:
            out[uid] = {"result": "admin_refused" if why == "caller_not_administrator" else "refused",
                        "role": current, "reason": why}
    return out


def _enterprise_sso_status(req: dict) -> dict:
    """What the Hub's SSO page shows about values only the helper may read: whether a SCIM token is set."""
    with _store().read.helper() as tx:
        token_hash = _repos().federation.scim_token_get_hash(tx)
    return {"scim_token_set": bool(token_hash)}


def _enterprise_admin_sign_in_check(req: dict) -> dict:
    """The kit server's start: the state check behind `enterprise.admin_login_lost` (`users.check_admin_sign_in`),
    which reads every account and so is the helper role's. Answers nothing about the accounts; the Checks row and
    the alert say what it found."""
    from .enterprise import users as ent_users

    ent_users.check_admin_sign_in("service_start")
    return {}


def _enterprise_sessions_revoke_all(req: dict) -> dict:
    """The Hub page's "revoke all sessions": every seal and every session, with the wildcard revocation note, in
    one helper transaction (deleting every session is the helper's, design 4.2)."""
    demo.stop()
    with _helper_write_tx() as tx:
        dropped = _repos().sessions.clear_seals(tx, all_seals=True)
        revoked = _repos().sessions.revoke_all(tx)
    return {"dropped": dropped, "revoked": revoked}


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
       "enterprise_secret_set": _enterprise_secret_set,
       "enterprise_factor_begin": _enterprise_factor_begin,
       "enterprise_factor_verify": _enterprise_factor_verify,
       "enterprise_session_create_local": _enterprise_session_create_local,
       "enterprise_pkce_create_local": _enterprise_pkce_create_local,
       "enterprise_pkce_exchange": _enterprise_pkce_exchange,
       "enterprise_factor_step_up": _enterprise_factor_step_up,
       "enterprise_factor_enrol_begin": _enterprise_factor_enrol_begin,
       "enterprise_factor_enrol_confirm": _enterprise_factor_enrol_confirm,
       "enterprise_factor_revoke": _enterprise_factor_revoke,
       "enterprise_enrol_code_issue": _enterprise_enrol_code_issue,
       "enterprise_ldap_claim": _enterprise_ldap_claim,
       "enterprise_saml_sp_key": _enterprise_saml_sp_key,
       "enterprise_change_password": _enterprise_change_password,
       "enterprise_mfa_reset": _enterprise_mfa_reset,
       "enterprise_service_account_op": _enterprise_service_account_op,
       "enterprise_scim_op": _enterprise_scim_op,
       "enterprise_approver_check": _enterprise_approver_check,
       "enterprise_sso_status": _enterprise_sso_status,
       "enterprise_admin_sign_in_check": _enterprise_admin_sign_in_check,
       "enterprise_ldap_sync_op": _enterprise_ldap_sync_op,
       "enterprise_sessions_revoke_all": _enterprise_sessions_revoke_all,
       "cert_info": _cert_info, "cert_renew_self": _cert_renew_self, "cert_csr": _cert_csr,
       "cert_upload": _cert_upload, "cert_ca_bundle": _cert_ca_bundle,
       "cert_acme_renew": _cert_acme_renew,
       "session_unseal": _session_unseal, "session_seals_drop": _session_seals_drop,
       "session_seals_forget": _session_seals_forget,
       "acme_csr": _acme_csr, "acme_install": _acme_install}


# what may save a setting and start a job: these run under _job_lock, whole
LOCKED_OPS = ("module", "setting", "general", "general_group", "spoolman_url", "mode", "backup_keep", "apply", "job", "reader_usb", "port_change")
NO_CODE_OPS = ("trust_status",                    # it answers only about the token it was given
               "backup_last",                     # the time of the newest backup, and nothing else (N12)
               "enterprise_factor_begin",         # local factor challenge (no secrets exposed)
               "enterprise_factor_verify",        # universal local factor verification (R1, F-066)
               "enterprise_session_create_local", # consumes helper-written signin_proof to mint via auth.session_mint
               "enterprise_pkce_exchange",        # exchanges helper-minted PKCE code via auth.session_mint
               "enterprise_change_password",      # authenticated user self-service password change without setup code
               "enterprise_scim_op",              # SCIM bearer-token authenticated user provisioning
               "enterprise_approver_check",       # one boolean: is this account an active administrator (F-069)
               "enterprise_sso_status",           # one boolean: is a SCIM token set (asked on every SSO page load)
               "enterprise_admin_sign_in_check",  # the kit server's start: the admin sign-in state check, no answer
               "acme_csr", "acme_install")        # scheduled ACME renewal: only a cert for root's own pending key
# the ones of the base install; every other one is Enterprise's and is refused while the module is off
BASE_NO_CODE_OPS = ("trust_status", "backup_last")


def _with_events(reply: dict) -> dict:
    """Attach `_REPLY_EVENTS` to `reply` on the Enterprise-OFF base-install path only.
    On Enterprise-ON, helper events are emitted directly via `tx.event` / `audit_spool` and no `"events"` key is returned."""
    if _is_enterprise_request():
        _REPLY_EVENTS.clear()
        return reply
    if _REPLY_EVENTS:
        reply["events"] = list(_REPLY_EVENTS)
        _REPLY_EVENTS.clear()
    return reply


def _request_actor(req) -> dict:
    """Who a request over the socket comes from, for its events: the user of a valid enterprise session, else the
    Hub page. A label only: what the request may do is _access's decision."""
    if _CALLER.get("user_id"):
        return _caller_actor()
    tok = req.get("enterprise_session") if isinstance(req, dict) else None
    if _is_enterprise_request() and isinstance(tok, str) and tok.strip():
        try:
            row = _validate_helper_session(tok.strip(), renew_seal=False)
            if row is not None:
                return {"type": "user", "id": row.user_id, "name": row.username}
        except Exception:  # noqa: BLE001 - the label falls back to the page
            pass
    return {"type": "page"}


def _make_pg_helper_sink(event_sink_mod, req):
    """Enterprise-ON sink: bypasses ReplySink and writes events directly via `tx.event` -> `api.event_append`
    (spooled via `audit_spool.spool_event(..., source='root')` when DB is unreachable)."""
    who: dict = {}

    class _PgHelperSink(event_sink_mod.NullSink):
        def write(self, kind, subject, actor=None, data=None, **kw):
            act = dict(actor or event_sink_mod.current_actor() or {"type": "page"})
            if act.get("type") == "page" and not act.get("id"):
                if "actor" not in who:
                    who["actor"] = {"type": "page"}
                    who["actor"] = _request_actor(req)
                act = who["actor"]
            subj = {"type": subject} if isinstance(subject, str) else dict(subject or {"type": "hub"})
            clean = {k: v for k, v in (data or {}).items() if v is not None}
            _helper_event(kind, subj, clean, act, severity=kw.get("severity"))
            return None

    return _PgHelperSink()


def handle(req) -> dict:
    """One request -> one reply {ok, status[, error][, ...]}. Never raises.
    - Enterprise-OFF (base install): wraps with `event_sink.ReplySink` so events return in `reply["events"]`
      (`filament-kit-setup@.service` has `ProtectSystem=strict`, Plan Review 2 change 1).
    - Enterprise-ON: bypasses `ReplySink` and emits directly via `tx.event(...)` -> `api.event_append`
      (spooled via `audit_spool.spool_event(..., source='root')` when DB is unreachable), returning NO `"events"` key."""
    from . import event_sink
    ent_on = _enterprise_enabled()
    ent_tok = _ENT_ON_REQ.set(ent_on)
    recheck_tok = _AUTHZ_RECHECK.set(None)
    try:
        if type(event_sink.sink()) is not event_sink.NullSink:      # the command line as root, a test: its own sink
            return _handle(req)
        if ent_on:
            event_sink.set_sink(_make_pg_helper_sink(event_sink, req))
            try:
                return _handle(req)
            finally:
                event_sink.set_sink(None)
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
    finally:
        _AUTHZ_RECHECK.reset(recheck_tok)
        _ENT_ON_REQ.reset(ent_tok)


def _translate_store_error(exc: Exception) -> Refused | None:
    """Map PostgreSQL store exceptions to HTTP-style helper refusals without eagerly importing `enterprise.store`."""
    mod = sys.modules.get("filament_kit.enterprise.store.errors")
    if mod is None:
        return None
    if isinstance(exc, mod.RestorePendingError):
        return Refused(503, str(exc) or "Enterprise database restore is incomplete", code="restore_incomplete")
    if isinstance(exc, mod.SchemaIncompatibleError):
        return Refused(503, str(exc) or "Enterprise database schema is incompatible", code="schema_incompatible")
    if isinstance(exc, (mod.StoreUnavailable, mod.RoleCheckError)):
        log.warning("setup helper: enterprise store unavailable: %s", exc)
        return Refused(503, "database unavailable", code="ent_db_unavailable")
    if isinstance(exc, mod.PermissionDenied):
        return Refused(403, str(exc) or "not permitted", code="forbidden")
    if isinstance(exc, mod.ConstraintViolation):
        return Refused(400, str(exc) or "invalid data")
    return None


# refusals of who is asking (no session, a role without the right, a wrong setup code or step-up, a lockout): with
# the Enterprise module on, each is a journal warning and an `auth.denied` event the helper writes itself
_DENIED_STATUSES = frozenset({401, 403, 429})


def _audit_refusal(op_label: str, req, e: Refused) -> None:
    """Never raises: the refusal goes back to the caller whatever happens here."""
    client = req.get("client") if isinstance(req, dict) else None
    ip = client if isinstance(client, str) and client else "?"
    try:
        # the session the request came with names the user, also when the refusal came before `_access` resolved it
        actor = _request_actor(req)
    except Exception:  # noqa: BLE001 - the page, then
        actor = {"type": "page"}
    user = str(actor.get("name") or actor.get("id") or "") if actor.get("type") == "user" else ""
    _SECURITY_LOG.warning("setup helper: op=%s refused status=%d reason=%s ip=%s user=%s",
                          op_label, e.status, e.message, ip, user)
    try:
        _helper_event(
            "auth.denied",
            {"type": "hub", "id": op_label},
            {"method": "setup_helper", "path": op_label, "required": f"{e.status} {e.message}"[:200], "ip": ip,
             "user": user},
            actor,
        )
    except Exception:  # noqa: BLE001 - the journal line above is written
        log.exception("setup helper: could not record the refusal of %s", op_label)


def _handle(req) -> dict:
    """`handle`; the reply never holds a value, except trust_add's new token and freshly minted session/PKCE/SA tokens."""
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
            elif op not in BASE_NO_CODE_OPS and not _is_enterprise_request():
                # an Enterprise op without the code: with the module off it never reaches the store
                raise Refused(409, "the Enterprise Feature is off")
            if op in LOCKED_OPS:
                with _job_lock():
                    reply = {"ok": True, "status": 200, **OPS[op](req)}
            else:
                reply = {"ok": True, "status": 200, **OPS[op](req)}
        log.debug("setup helper: op=%s status=200 elapsed_ms=%.1f", op_label, (time.monotonic() - t0) * 1000)
        return _with_events(reply)
    except Refused as e:
        if e.status in _DENIED_STATUSES and _is_enterprise_request():
            _audit_refusal(op_label, req, e)
        else:
            log.debug("setup helper: op=%s refused status=%d reason=%s elapsed_ms=%.1f",
                      op_label, e.status, e.message, (time.monotonic() - t0) * 1000)
        return _with_events({"ok": False, "status": e.status, "error": e.message, **e.extra})
    except Exception as exc:  # noqa: BLE001 - translate store errors or log (without values) to journal
        mapped = _translate_store_error(exc)
        if mapped is not None:
            log.warning("setup helper: op=%s store refusal status=%d code=%s", op_label, mapped.status, mapped.extra.get("code"))
            if mapped.status in _DENIED_STATUSES and _is_enterprise_request():
                _audit_refusal(op_label, req, mapped)       # the database refused who is asking: as any refusal
            return _with_events({"ok": False, "status": mapped.status, "error": mapped.message, **mapped.extra})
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
