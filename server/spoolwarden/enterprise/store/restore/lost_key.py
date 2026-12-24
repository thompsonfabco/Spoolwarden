"""A restore without the sealed secrets (D541), the master key being lost for good. A sign-in provider that cannot
work without its secret is switched off with its settings kept; sign-in stays required and roles stay. No second
factor is removed, so an account whose factor this Hub cannot read stays refused until an administrator resets it.
`report` says all of this from the dump before the confirmation; `remove` does it in the scratch database."""
from __future__ import annotations

import re
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace

from ... import policy as policy_mod, root_mfa
from ..types import DumpManifest
from . import stall, steps
from .journal import Refused
from .load import _as_owner
from .pg_dump_restore import find_pg_binary

Rows = Callable[[str], list[dict[str, str]]]   # the rows of one "schema.table" of the dump, by column name

# the sign-in providers that need a sealed secret: the policy toggle, the secret's name, what to enter again
_PROVIDERS = (
    ("ldap_sso", "ldap_bind_pw", "LDAP sign-in: the bind password"),
    ("oidc_sso", "oidc_client_secret", "OpenID sign-in: the client secret"),
    ("saml_sso", "saml_sp_key", "SAML sign-in: a new key and certificate, registered at the identity provider again"),
)
# the authenticator seeds: each opens only with this Hub's root MFA key, which is in no backup
_TOTP_SEEDS = ("SELECT c.user_id, c.id, t.seed_enc FROM identity.credential_totp t JOIN identity.credential c "
               "ON c.id = t.credential_id WHERE c.state = 'active'")
_READ_TIMEOUT_S = 600   # reading one table of the dump
# how the line of the accounts whose authenticator codes cannot work begins; the system log is found by it
CODES_LOST = "Authenticator codes cannot work on this machine"
# the same seeds with the account's name, for the line that names them
_TOTP_NAMES = ("SELECT u.username, c.user_id, c.id, t.seed_enc FROM identity.credential_totp t JOIN identity.credential c "
               "ON c.id = t.credential_id JOIN identity.app_user u ON u.id = c.user_id WHERE c.state = 'active'")


def _unreadable(seeds: Iterable[tuple[str, str, str]]) -> set[str]:
    """The accounts among (user id, credential id, sealed seed) whose second factor cannot be read here."""
    out: set[str] = set()      # user ids
    for user_id, credential_id, seed_enc in seeds:
        try:
            root_mfa.decrypt_seed(user_id, seed_enc, credential_id=credential_id)
        except root_mfa.RootMfaError:
            out.add(user_id)
    return out


def codes_lost(cur) -> list[str]:
    """One line naming each account whose authenticator seed this Hub's key does not open, with what sets its codes
    anew; no line when every seed opens. No seed or code is in it."""
    cur.execute(_TOTP_NAMES)
    rows = [tuple(str(value) for value in row) for row in cur.fetchall()]
    broken = _unreadable((user_id, credential_id, seed) for _name, user_id, credential_id, seed in rows)
    names = sorted({name for name, user_id, _credential, _seed in rows if user_id in broken})
    if not names:
        return []
    return [f"{CODES_LOST} (their key is in no backup) for: {', '.join(names)}. For each, run `sudo spoolwarden "
            "enterprise reset-mfa USERNAME`; if sign-in then asks for an enrolment code, `sudo spoolwarden enterprise "
            "mfa-enrol-code USERNAME`."]


def log_codes_lost(lines: Iterable[str]) -> None:
    """The same line into the system log, which outlasts the terminal of the restore."""
    try:
        import syslog
    except ImportError:     # Windows has no system log of this kind, and no database restore
        return
    for line in lines:
        if line.startswith(CODES_LOST):
            syslog.openlog("spoolwarden-restore")
            syslog.syslog(syslog.LOG_WARNING, line)
            syslog.closelog()


def dump_rows(dump_file: Path, manifest: DumpManifest) -> Rows:
    """Read one table of the dump as text, without loading it."""
    def read(table: str) -> list[dict[str, str]]:
        schema, name = table.split(".", 1)
        program = find_pg_binary("pg_restore", preferred_major=manifest.pg_major)
        unreadable = "the database dump of the backup cannot be read. Nothing was changed."  # the refusal's text
        with tempfile.TemporaryDirectory(dir=dump_file.parent) as work:
            script = Path(work) / "table.sql"  # the table as text, removed with its folder
            try:
                code, _said = stall.run_watched(
                    [str(program), "--data-only", f"--schema={schema}", f"--table={name}", "-f", str(script),
                     str(dump_file)], marks=lambda: stall.file_size(script), what="reading the dump's accounts")
            except stall.Stalled as exc:
                raise Refused("archive", f"{exc}. Nothing was changed.") from exc
            if code != 0:
                raise Refused("archive", unreadable)
            text = script.read_text(encoding="utf-8")  # COPY statements and their rows
        columns: list[str] = []
        rows: list[dict[str, str]] = []
        for line in text.split("\n"):
            if not columns:
                head = re.match(rf"COPY {re.escape(table)} \((.*)\) FROM stdin;", line)
                columns = [column.strip() for column in head.group(1).split(",")] if head else []
                continue
            if line.rstrip("\r") == "\\.":
                break
            rows.append(dict(zip(columns, line.rstrip("\r").split("\t"))))
        return rows

    return read


def report(read: Rows) -> list[str]:
    """What the owner is told before the confirmation: the providers switched off, the accounts whose second factor
    cannot be read, and, when no local administrator can sign in afterwards, the root commands that see to it."""
    secrets = {row["name"] for row in read("policy.config_secret")}
    latest = max(read("policy.document"), key=lambda row: int(row["version"]), default=None)
    on = set(latest["toggles_on"].strip("{}").split(",")) if latest else set()
    credentials = {c["id"]: c for c in read("identity.credential") if c["state"] == "active"}   # by credential id
    broken = _unreadable((credentials[t["credential_id"]]["user_id"], t["credential_id"], t["seed_enc"])
                         for t in read("identity.credential_totp") if t["credential_id"] in credentials)
    with_password = {c["user_id"] for c in credentials.values() if c["type"] == "password"}
    admins = [u for u in read("identity.app_user")
              if u["role_id"] == "administrator" and u["source"] == "local" and u["active"] == "t"
              and u["id"] in with_password and u["id"] not in broken]
    lines: list[str] = []
    off = [text for toggle, secret, text in _PROVIDERS if toggle in on and secret in secrets]
    if off:
        lines.append("These ways to sign in are switched off, their settings kept. Enter again, then switch on:")
        lines.extend(f"  {text}" for text in off)
    if broken:
        lines.append(f"{len(broken)} account(s) have a second factor this Hub cannot read. Each is refused until an "
                     "administrator resets it: sudo spoolwarden enterprise reset-mfa USERNAME")
    if "local_accounts" not in on or not admins:
        text = ("No local administrator with a password can sign in after this restore. Once it is done, make one: "
                "sudo spoolwarden enterprise create-admin USERNAME")
        if "local_accounts" not in on:
            text += " and switch local sign-in on: sudo spoolwarden enterprise enable-local-accounts"
        lines.append(text)
    return lines


def _switch_off(cur, secrets: set[str], *, actor: str = "restore",
                reason: str = "restored without sealed secrets: sign-in providers off") -> list[str]:
    """The providers that lost their secret, switched off."""
    return switch_off(cur, [toggle for toggle, secret, _text in _PROVIDERS if secret in secrets], actor=actor,
                      reason=reason, what="the sign-in providers")


def switch_off(cur, wanted: list[str], *, actor: str, reason: str, what: str) -> list[str]:
    """The toggles of `wanted` that were on, switched off in a new policy version; nothing else of the policy is
    changed."""
    if not wanted:
        return []
    tx = SimpleNamespace(cur=cur)
    policy = policy_mod.load_policy(tx=tx, apply_break_glass=False)
    off = [toggle for toggle in wanted if policy["toggles"].get(toggle)]
    if off:
        for toggle in off:
            policy["toggles"][toggle] = False
        try:
            policy_mod.save_policy(policy, actor_type=actor, actor_id=actor, actor_name=actor, reason=reason, tx=tx)
        except policy_mod.PolicyError as e:
            raise Refused("policy", f"{what} could not be switched off ({e}); the Hub was not changed.") from None
    return off


def remove(cur, tables: Iterable[str]) -> None:
    """Empty `tables`, switch off the providers that lost their secret and write one audit event, all in the caller's
    transaction on the scratch database."""
    from psycopg import sql

    cur.execute("SELECT name FROM policy.config_secret")
    secrets = {str(row[0]) for row in cur.fetchall()}
    cur.execute(_TOTP_SEEDS)
    broken = _unreadable((str(u), str(c), str(seed)) for u, c, seed in cur.fetchall())
    for table in tables:        # as the superuser: row security would hide rows from the owner
        cur.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(*table.split("."))))
    _as_owner(cur)
    off = _switch_off(cur, secrets)
    steps._append_owner_security_event(
        cur,
        kind="enterprise.sso_changed",
        severity="high",
        subject=("database", "restore", "enterprise"),
        actor=("cli", "restore", "restore"),
        values={
            "change": "restored without sealed secrets",
            "providers_off": ",".join(off),
            "secrets_removed": ",".join(sorted(secrets)),
            "second_factors_unreadable": str(len(broken)),
        },
    )
