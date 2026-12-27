"""The catalogue of event kinds (the design, Hub page).

A published contract from the first release that has it: kinds and value names are added, never renamed or removed
(the Home Assistant integration and `--json` readers rely on it; test_event_kinds.py pins every name). The catalogue
holds no texts: titles and sentences are built by each interface from the kind and the values (EA3).

A kind may carry a condition: `raises` a lasting state, or `clears` one. The key of a condition is
its `base`, plus ":<subject id>" when the kind is `keyed` (print-paused:<printer id>, spool-low:<spool id>); the
`check` kinds take the row key instead of the subject id.
"""
from __future__ import annotations

from dataclasses import dataclass
import functools
import re

SEVERITIES = ("info", "ok", "warn", "bad")
SUBJECT_TYPES = ("printer", "spool", "device", "location", "hub")
ACTOR_TYPES = ("hub", "device", "page", "cli", "connector", "user", "service")
RAISES, CLEARS = "raises", "clears"


@dataclass(frozen=True)
class Kind:
    name: str
    severities: tuple[str, ...]          # the allowed ones; the first is the default
    values: tuple[str, ...] = ()         # the names a `data` value may have (all optional)
    condition: str | None = None         # RAISES, CLEARS or None
    base: str | None = None              # the condition key's base
    keyed: bool = True                   # the condition key ends in ":<subject id>"
    emitted: bool = True                 # False = "Later": the name is reserved, nothing may write it yet
    key_from_data: bool = False          # a clearing kind that names the condition it clears in its value `key`
    choices: tuple[tuple[str, tuple[str, ...]], ...] = ()    # (value name, the only values it may have)

    @property
    def severity(self) -> str:
        return self.severities[0]


# What a person or the Hub changes about a spool: the spool, and the before and after of what changed.
_SPOOL_CHANGE = ("spool", "before_location", "after_location", "before_grams", "after_grams",
                 "before_slot", "after_slot", "before_tag", "after_tag", "before_archived",
                 "before_since",      # when it was checked out, so an undo of an unload or return puts the time back
                 "before_home",       # its home then ("" when it came from no place), so that undo restores the mark exactly
                 "inventory_authority", "spool_registered",  # Identity of the observed inventory record.
                 "batch",      # batch: all spool events of one request
                 "save",       # "<save>:<number>" of a spool made by a save that is finished once (inventory.save_replay)
                 # what opening a spool by linking its tag changed, so an undo can put it back
                 "before_first_used", "before_comment", "took_tag_from")
# Every print.* event of one print run and its usage.recorded carry `run`; Klipper ones also `printer_job`.
_RUN = ("run", "printer_job")


def _kinds() -> dict[str, Kind]:
    out: dict[str, Kind] = {}

    def add(name, severities, values=(), condition=None, base=None, keyed=True, emitted=True, key_from_data=False,
            choices=()):
        out[name] = Kind(name, (severities,) if isinstance(severities, str) else tuple(severities), tuple(values),
                         condition, base, keyed, emitted, key_from_data, tuple(choices))

    add("print.started", "info", ("job", "printer") + _RUN)
    add("print.paused", "warn", ("job", "percent", "reason", "stage") + _RUN, RAISES, "print-paused")
    add("print.runout", "warn", ("job", "percent", "slot") + _RUN, RAISES, "print-paused")
    add("print.resumed", "ok", ("job",) + _RUN, CLEARS, "print-paused")
    add("print.finished", "ok", ("job", "minutes") + _RUN, CLEARS, "print-paused")
    add("print.failed", "bad", ("job", "percent", "reason", "error") + _RUN, CLEARS, "print-paused")
    add("printer.error", "bad", ("code", "text"))
    # an alert a saved rule sent; `event` is the number of the event that set it off, `held`: it reached a limit
    add("rule.alert", ("warn", "info", "bad"), ("rule", "message", "trigger", "event", "held"))
    add("printer.offline", "warn", (), RAISES, "printer-offline")
    add("printer.online", "ok", (), CLEARS, "printer-offline")
    add("usage.recorded", "info", ("printer", "job", "spool", "material", "grams", "entry",
                                  "inventory_authority", "spool_registered", "ended") + _RUN)
    add("spool.low", "warn", ("spool", "filament", "material", "grams", "in_stock"), RAISES, "spool-low")
    add("spool.ok", "ok", ("spool",), CLEARS, "spool-low")
    for name in ("added", "opened", "weighed", "moved", "emptied", "loaded", "unloaded", "returned"):
        add(f"spool.{name}", "info", _SPOOL_CHANGE + (("auto",) if name == "loaded" else ()))
    add("storage.low", ("warn", "bad"), ("free", "total", "percent", "direction"), RAISES, "storage-low", keyed=False)
    add("storage.ok", "ok", ("free", "total"), CLEARS, "storage-low", keyed=False)
    # a later raise replaces the stored condition; `direction` = down when the disk fell from bad to warn
    add("condition.cleared", "info", ("key", "reason"), CLEARS, None, keyed=False, key_from_data=True,
        choices=(("reason", ("reconciled", "subject_removed", "feature_off")),))
    add("location.renamed", "info", ("from", "to", "spools"))
    add("device.down", "warn", (), RAISES, "device-down")
    add("device.up", "ok", (), CLEARS, "device-down")
    add("humidity.high", "warn", ("rh", "threshold", "source", "unit"), RAISES, "humidity-high")
    add("humidity.ok", "ok", ("rh", "threshold", "source", "unit"), CLEARS, "humidity-high")
    add("check.failed", "warn", ("text",), RAISES, "check")
    add("check.ok", "ok", ("text",), CLEARS, "check")
    add("slot.cleared", "info", _SPOOL_CHANGE + ("slot",))
    add("hub.started", "info", ("version",))
    add("hub.updated", "info", ("from", "to", "rollback"))
    add("hub.restored", "info", ("backup", "made_at"))
    add("backup.finished", "ok", ("file", "bytes", "encrypted", "nightly"))
    add("backup.failed", "warn", ("reason", "nightly"))
    add("device.paired", "info", ("kind",))
    add("device.removed", "info", ("kind", "reason", "days"), choices=(("reason", ("idle",)),))
    add("settings.changed", "info", ("group", "names", "feature", "on", "changes"))
    add("printer.added", "info", ("family", "names"))
    add("printer.changed", "info", ("family", "names"))
    add("printer.removed", "info", ("family", "names"))
    add("catalog.changed", "info", ("what", "entry", "version"),
        choices=(("what", ("entry_added", "entry_removed", "updated", "rolled_back")),))
    add("usage.undone", "info", ("printer", "job", "spool", "grams", "entry", "ended", "inventory_authority", "spool_registered"))
    # a printer's usage report on the printer listener: an audit fact of the debit, never counted (its job's entry is)
    add("usage.reported", "info", ("printer", "spool", "grams", "entry"))
    add("record.changed", "info", ("record", "what"), choices=(("what", ("revised", "undone")),))
    add("auth.login", "info", ("method", "ip", "surface"))
    add("auth.login_failed", "warn", ("username", "method", "ip", "reason", "suppressed"))  # suppressed: RTA-X0176
    add("auth.logout", "info", ("surface",))
    add("auth.denied", "warn", ("method", "path", "required", "ip", "user"))     # user: whom the web unit names
    add("auth.mfa_enrolled", "info", ("username", "method"))
    add("auth.mfa_failed", "warn", ("username", "method", "ip", "reason"))
    # reason, directory: a change refused (ldap_disable_refused: why, and what the directory says of the account)
    add("enterprise.user_changed", "info", ("target", "action", "role", "old_role", "active", "ip", "reason",
                                            "directory", "delegated"))
    add("enterprise.policy_changed", "info", ("setting", "state", "changes"))
    add("enterprise.role_changed", "info", ("role", "action"))
    add("enterprise.session_revoked", "info", ("target", "session_id", "reason"))
    add("enterprise.sso_changed", "info", ("provider", "action"))
    add("enterprise.service_account_changed", "info", ("target", "action", "role", "delegated"))
    add("cert.changed", "ok", ("action", "subject", "expires", "fingerprint"))
    add("cert.expiring", ("warn", "bad"), ("subject", "expires", "days_left", "fingerprint"))
    # F-006 / I4: the setup code taken in place of (or to confirm) an enterprise login, and its break-glass switch
    add("auth.setup_code_used", "bad", ("op", "ip", "reason"))
    add("enterprise.setup_code_fallback", "warn", ("state",))
    # multi-user login is on and no administrator can sign in (raised with its Checks row `hub.admin-sign-in`; reason:
    # what found it). Events from before name the account whose removal left none (`target`).
    add("enterprise.admin_login_lost", "bad", ("target", "reason"))
    # the audit trail itself: an event the store refused, events the SIEM never got, the chain head sent to the SIEM
    add("enterprise.audit_rejected", "bad", ("rejected", "error"))
    # cursor_lost: the forwarding's cursor was missing or damaged, the range is sent again; quarantined: one event
    # (`kind`) the target kept refusing while it took the next one, set aside
    add("siem.gap", "warn", ("count", "first", "last", "reason", "kind"),
        choices=(("reason", ("pruned", "backlog", "cursor_lost", "quarantined")),))
    add("siem.anchor", "info", ("head_id", "head_hash"))
    add("auth.factor_enrolled", "info", ("username", "method", "provider", "credential_id", "name"))
    add("auth.factor_revoked", "info", ("username", "method", "provider", "credential_id", "target", "reason"))
    add("auth.step_up", ("info", "warn"), ("username", "method", "provider", "aal", "ip", "surface", "reason"))
    add("auth.passkey_cloned", "bad", ("username", "credential_id", "stored_count", "received_count", "ip", "rp_id"))
    add("auth.recovery_under_phr", "bad", ("username", "ip", "surface", "role"))
    add("audit.pruned", "info", ("partition", "below_id", "anchor_hash", "removed", "keep_days"))
    add("audit.restored", "info", ("restore_id", "mode", "dump_sha256", "removed_accounts", "role_changes", "allow_wider"))
    add("audit.spool_broken", ("bad", "warn"), ("source", "file", "reason", "count"))
    add("audit.chain_merge", ("warn", "info"),
        ("db_head_id", "db_head_hash", "file_base_id", "file_base_hash", "file_head_id", "file_head_hash", "imported"))
    add("enterprise.db_state", ("info", "warn", "bad", "ok"), ("state", "reason", "check", "major", "schema", "detail"))
    add("enterprise.db_drill", ("ok", "warn", "bad"), ("ok", "duration_s", "failures", "reason", "removed"))
    add("enterprise.db_upgraded", ("ok", "info"), ("from_major", "to_major", "cluster", "dropped_old"))
    # Enterprise is on and database.xml is missing: the store refused to open (fails closed), written to the spool
    add("enterprise.db_config_missing", "bad", ("process", "path", "reason"))
    # db_reachable: the command line's break-glass (cli.py); login: the break-glass file's state (store/break_glass.py)
    add("enterprise.break_glass", ("bad", "warn", "info"), ("action", "state", "reason", "actor", "db_reachable",
                                                             "login"))
    add("enterprise.context_key_rotated", "info", ("actor", "reason"))
    add("enterprise.removed", "warn", ("backup", "moved_database_xml", "mode"))
    return out


KINDS: dict[str, Kind] = _kinds()

# Event kinds shown in the activity log and accepted by the event store.
ACTIVITY_KINDS: frozenset[str] = frozenset({
    "spool.added", "spool.opened", "spool.weighed", "spool.moved", "spool.emptied", "spool.loaded", "spool.unloaded",
    "spool.returned", "slot.cleared",
    "usage.recorded", "usage.undone",
    "location.renamed",
    "hub.started", "hub.updated", "hub.restored",
    "backup.finished", "backup.failed",
    "device.paired", "device.removed",
    "settings.changed",
    "printer.added", "printer.changed", "printer.removed",
    "catalog.changed",
    "record.changed",
    "auth.login", "auth.login_failed", "auth.logout", "auth.denied", "auth.mfa_enrolled", "auth.mfa_failed",
    "auth.factor_enrolled", "auth.factor_revoked", "auth.step_up", "auth.passkey_cloned", "auth.recovery_under_phr",
    "enterprise.user_changed", "enterprise.policy_changed", "enterprise.role_changed",
    "enterprise.session_revoked", "enterprise.sso_changed", "enterprise.service_account_changed",
    "cert.changed", "cert.expiring",
    "auth.setup_code_used", "enterprise.setup_code_fallback",
    "enterprise.admin_login_lost",
    "enterprise.audit_rejected", "siem.gap", "siem.anchor",
    "audit.pruned", "audit.restored", "audit.spool_broken", "audit.chain_merge",
    "enterprise.db_state", "enterprise.db_drill", "enterprise.db_upgraded", "enterprise.db_config_missing",
    "enterprise.break_glass", "enterprise.context_key_rotated", "enterprise.removed",
})

# Security kinds: always stored and forwarded, whatever the activity-audit switch says (only the other kinds follow
# it), hash-chained when written, checked so a shape the store refuses is itself reported, and shown only to callers
# with the audit right (audit_read.py). Every kind of the catalogue is in exactly one of SECURITY_KINDS and
# NON_SECURITY_KINDS (test_enterprise_c2_d_audit fails on a kind in neither): sign-ins, users, roles, policy,
# sessions, SSO, certificates and the audit trail (the prefixes), and what hands out a credential or rewinds or
# changes the Hub's state: pairing and removing a device, a restore, a settings change (F-095).
SECURITY_PREFIXES: tuple[str, ...] = ("auth.", "enterprise.", "cert.", "siem.", "audit.")
SECURITY_KINDS: frozenset[str] = frozenset(
    {n for n in KINDS if n.startswith(SECURITY_PREFIXES)}
    | {"device.paired", "device.removed", "hub.restored", "settings.changed"})
NON_SECURITY_KINDS: frozenset[str] = frozenset({  # the kinds the activity-audit switch governs
    "print.started", "print.paused", "print.runout", "print.resumed", "print.finished", "print.failed",
    "printer.error", "printer.offline", "printer.online", "printer.added", "printer.changed", "printer.removed",
    "rule.alert", "usage.recorded", "usage.undone", "usage.reported", "spool.low", "spool.ok",
    "spool.added", "spool.opened", "spool.weighed", "spool.moved", "spool.emptied", "spool.loaded", "spool.unloaded",
    "spool.returned", "slot.cleared", "storage.low", "storage.ok", "condition.cleared", "location.renamed",
    "device.down", "device.up", "humidity.high", "humidity.ok", "check.failed", "check.ok",
    "hub.started", "hub.updated", "backup.finished", "backup.failed", "catalog.changed", "record.changed",
})
# The security kinds chained only since F-095 made them security kinds (no security prefix): the only kinds whose
# events from before an upgrade may be outside the hash chain (DECISIONS E10, event_sink.record_chain_start). The
# prefixed kinds were always chained, so a missing hash on one of them is always a failure.
LATE_SECURITY_KINDS: frozenset[str] = frozenset(n for n in SECURITY_KINDS if not n.startswith(SECURITY_PREFIXES))
# What the store's `kinds` filter (prefixes) takes to match every security kind and no other
SECURITY_MATCH: tuple[str, ...] = SECURITY_PREFIXES + tuple(sorted(n for n in SECURITY_KINDS
                                                                   if not n.startswith(SECURITY_PREFIXES)))


# The security kinds the web unit raises itself (the phone web app's role denials) and hands over to the Hub with its
# spool events (web/event_outbox.py, POST api/events/web); the Hub sets their actor to the unit (F-093)
WEB_HANDOVER_SECURITY_KINDS: frozenset[str] = frozenset({"auth.denied"})

# The kinds the command line hands to the running Hub when it runs as the service user (cli/event_handover.py, POST
# api/events/cli): the changes the commands make to printers, records and the catalog. No security kind (D432): the
# Hub records them under its own paired device, never as the command line's actor (which only the root helper may write),
# so a security event of a command run as the service user (device.removed) is named in the command's Warning instead.
CLI_HANDOVER_KINDS: frozenset[str] = frozenset({
    "printer.added", "printer.changed", "printer.removed", "record.changed", "catalog.changed",
    "extension.presets.export_failed",
})


def is_security(name: str) -> bool:
    """A kind of SECURITY_KINDS; a name the catalogue does not hold counts by its prefix (fails closed for auth.* ...)."""
    name = str(name)
    return name in SECURITY_KINDS or name.startswith(SECURITY_PREFIXES)


_plugins_as_of = object()  # replaced by forget_contributed_kinds


def contributed_kinds() -> dict[str, Kind]:
    """Installed trusted schema contributions, including disabled modules for historical reads.

    Only namespaced momentary operational events are accepted here. Security events,
    built-in kinds and condition transitions remain centrally governed. The plugin folder
    is read once and again after `forget_contributed_kinds`.
    """
    from .core import plugins

    return dict(_contributed(plugins.discover_plugins, _plugins_as_of))


def forget_contributed_kinds() -> None:
    """Read the plugins again at the next question: they were loaded, turned on or off, installed or removed."""
    global _plugins_as_of
    _plugins_as_of = object()     # a scan already running keeps its answer under the old one


@functools.lru_cache(maxsize=1)
def _contributed(discover_plugins, as_of) -> dict[str, Kind]:
    """`contributed_kinds` from the plugins `discover_plugins` finds; another finder or `as_of` is another answer."""
    out: dict[str, Kind] = {}
    for owner, plugin in sorted(discover_plugins(include_entry_points=False).items()):
        if not plugin.trusted:
            continue
        for spec in plugin.event_specs:
            if type(spec) is not Kind or not isinstance(spec.name, str):
                raise TypeError("expected named Kind")
            prefix = f"extension.{owner}."
            if (not spec.name.startswith(prefix)
                    or not re.fullmatch(r"[a-z][a-z0-9_.]{0,63}", spec.name)
                    or not re.fullmatch(r"[a-z0-9_]+(?:\.[a-z0-9_]+)+", spec.name)
                    or spec.name in KINDS or spec.name in out
                    or is_security(spec.name)):
                raise ValueError("invalid or duplicate contributed event name")
            if (not spec.severities or any(sev not in SEVERITIES for sev in spec.severities)
                    or spec.condition is not None or spec.base is not None or spec.key_from_data
                    or len(spec.name) > 64 or len(spec.values) > 32
                    or len(set(spec.values)) != len(spec.values)
                    or any(not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", key) for key in spec.values)
                    or any(key not in spec.values or not allowed for key, allowed in spec.choices)):
                raise ValueError("invalid contributed event schema")
            out[spec.name] = spec
    return out


def catalogue_names() -> tuple[str, ...]:
    """Names accepted by the catalogue, including installed extension schemas."""
    return (*KINDS, *contributed_kinds())


def get(name: str) -> Kind | None:
    if name in KINDS:
        return KINDS[name]
    if isinstance(name, str) and name.startswith("extension."):
        return contributed_kinds().get(name)
    return None


def condition_key(kind: Kind, subject_id: str = "", key: str | None = None) -> str | None:
    """The key of the condition a kind raises or clears, None for a moment. `key` (the check row's key) stands in
    for the subject id."""
    if kind.condition is None:
        return None
    if not kind.keyed:
        return kind.base
    return f"{kind.base}:{key if key is not None else subject_id}"
