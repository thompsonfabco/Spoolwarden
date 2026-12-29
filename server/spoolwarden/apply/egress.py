"""Enterprise egress drop-ins and network policy integration."""
from __future__ import annotations

import importlib.metadata
import ipaddress
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

from .. import config, datastore_mode, modules
from ..core.constants import FileMode
from ..core.hooks import get_providers
from .station_sync import default_resolve
from .systemd_units import (
    ENTERPRISE_DB_REMOTE_DROPIN,
    ENTERPRISE_EGRESS_DROPIN,
    LDAP_SYNC_EGRESS_DROPIN,
    _ENTERPRISE_EGRESS_TOGGLES,
    _UNIT_LINE,
    ApplyError,
    _Exec,
    _check_unit_text,
    _read_text,
    _under,
    _uniq,
    run_checked,
)

# The [enterprise] extra and all it needs, == pinned with sha256 hashes: package data, so it is inside the signed
# release (the wheel in the tarball). Nothing else is installed for the module, and nothing is built from source.
ENTERPRISE_REQUIREMENTS = Path(__file__).resolve().parent.parent / "enterprise-requirements.txt"


def enterprise_pip_command(requirements: Path = ENTERPRISE_REQUIREMENTS) -> list[str]:
    """The one pip command that installs the Enterprise dependencies: hashes required, wheels only, from the file."""
    return [sys.executable, "-m", "pip", "install", "-q", "--require-hashes", "--only-binary", ":all:",
            "-r", str(requirements)]


_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")


def _version_key(text: str) -> tuple:
    """A release number as a comparable tuple (50.0.2 -> (50, 0, 2)); packaging's ordering when it is there."""
    try:
        from packaging.version import Version
        return (Version(text),)
    except Exception:  # noqa: BLE001 - no packaging, or a number it cannot read: compare the leading numbers
        return tuple(int(p) for p in re.findall(r"\d+", text.split("+")[0])[:4])


def enterprise_downgrades(requirements: Path = ENTERPRISE_REQUIREMENTS,
                          installed: Callable[[str], str] = importlib.metadata.version) -> list[tuple[str, str, str]]:
    """(name, installed version, pinned version) for each package the enterprise lock pins older than the copy this
    venv already has (F-118): cryptography, cffi and certifi are shared with the base install, which takes the newest
    its own ranges allow, so `pip install -r` would downgrade them. A package not installed yet is no conflict."""
    out = []
    for line in requirements.read_text(encoding="utf-8").splitlines():
        m = _PIN.match(line.strip())
        if not m:
            continue
        name, pin = m[1], m[2]
        try:
            have = installed(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        try:
            if _version_key(have) > _version_key(pin):
                out.append((name, have, pin))
        except TypeError:
            continue
    return out


def _enterprise_deps(ex: _Exec) -> None:
    """Install the [enterprise] dependencies into this venv from the hashed requirements file of the installed release
    (pip leaves a package that already has the pinned version as it is)."""
    print("\n==> Enterprise dependencies")
    if not ENTERPRISE_REQUIREMENTS.is_file():
        print(f"warning: {ENTERPRISE_REQUIREMENTS} is missing (reinstall the kit); LDAP and SAML need ldap3, signxml, "
              "lxml, and nothing was installed")
        return
    import sys

    pkg = sys.modules.get(__package__)
    downgrades = (pkg.enterprise_downgrades if pkg is not None else enterprise_downgrades)()
    if downgrades:
        # Stops apply (the executor lets ApplyError through): Enterprise cannot work without these packages, and the
        # usual cause is a base install that could not read the lock's pins (install.sh warned) and took the newest.
        raise ApplyError(
            "the Enterprise dependencies were not installed: their pinned versions are older than what the base "
            "install already has, and installing them would downgrade it: "
            + ", ".join(f"{name} {have} (pinned {pin})" for name, have, pin in downgrades)
            + ". Nothing was changed; install a release whose enterprise-requirements.txt pins these versions or "
            "newer, or run the install command again so the base install is held to the pins, then: "
            "sudo spoolwarden modules apply")
    from . import packages    # packages imports this module's requirements file

    # a step that fails over a package cut in two works once that package is laid new
    if not ex.ok(enterprise_pip_command()) and not (not ex.dry and packages.repair()
                                                    and ex.ok(enterprise_pip_command())):
        print("warning: could not install [enterprise] dependencies (offline, or a file did not match its pinned "
              "hash); LDAP and SAML will be unavailable until installed")


def _oidc_discover(pol: dict) -> Callable[[str], dict]:
    """The OIDC discovery fetch for egress: apply runs as root, outside the service's firewall, and trusts what the
    service trusts (the enterprise CA bundle, as the OIDC sign-in does)."""
    def discover(issuer: str) -> dict:
        from ..enterprise import oidc_auth, users
        return oidc_auth.discover(issuer, users.get_secret("ca_bundle") or "",
                                  allow_private_ip=bool((pol.get("oidc") or {}).get("allow_private_ip")))
    return discover


def enterprise_egress_text(pol: dict, *, resolve: Callable[[str], list[str]] = default_resolve,
                           discover: Callable[[str], dict] | None = None, keep: list[str] | None = None,
                           failed: list[str] | None = None) -> tuple[str | None, list[str]]:
    """The egress drop-in for `pol` and the notes about it: (None, notes) when no drop-in is needed. It allows the
    resolved addresses of the configured endpoints (enterprise/egress.py), or with network.egress_proxy set only the
    proxy's (and LDAP's: ldap3 cannot use the proxy); never every address. A name that does not resolve gets no
    address and a note, and is added to `failed`; then the addresses of `keep` (the drop-in as it is) stay allowed
    beside the new ones, so a DNS failure never takes away egress that worked (F-096). The list is sorted: the order
    a resolver answers in is no change."""
    from ..enterprise import egress
    toggles = pol.get("toggles") or {}
    if not any(bool(toggles.get(k)) for k in _ENTERPRISE_EGRESS_TOGGLES):
        return None, []
    proxy = egress.proxy_from_policy(pol)
    notes: list[str] = []
    targets = egress.endpoints(pol, discover=None if proxy else discover, notes=notes, failed=failed)
    if proxy:
        targets = [("network.egress_proxy", proxy[0]), *[t for t in targets if t[0] == "ldap.url"]]
    addrs: list[str] = []
    for what, host in targets:
        try:
            found = resolve(host)
        except (OSError, UnicodeError) as e:
            found, why = [], str(e)
        else:
            why = "no address"
        good, dropped = [], []
        for a in found:
            try:
                ip = ipaddress.ip_address(str(a).split("%")[0])
            except ValueError:
                continue
            # the one egress filter (egress.refused_address): never every address, loopback, link-local, metadata
            refused = egress.refused_address(ip)
            if refused is None:
                good.append(str(ip))
            else:
                dropped.append(f"{ip} ({refused})")
        if dropped:
            notes.append(f"{what} {host}: left out {', '.join(dropped)[:200]}, an address class enterprise egress "
                         "may not reach")
        if not good:
            notes.append(f"{what} {host} could not be resolved ({why}): the kit service cannot reach it; fix the "
                         "name, then: sudo spoolwarden enterprise egress")
            if failed is not None:
                failed.append(f"{what} {host}")
        addrs += good
    if failed and keep:
        notes.append("a name did not resolve: the addresses allowed before stay allowed until it does")
        addrs += [a for a in keep if _egress_ip(a) is not None and egress.refused_address(_egress_ip(a)) is None]
    policy_provider = get_providers().network_policy
    for rule in policy_provider.egress_rules():
        if isinstance(rule, str):
            ip = _egress_ip(rule.split("/")[0])
            if ip is not None and egress.refused_address(ip) is None:
                addrs.append(rule)
    addrs = sorted(_uniq(addrs), key=lambda a: (_egress_ip(a.split("/")[0]).version, int(_egress_ip(a.split("/")[0]))))
    if not addrs:
        return None, notes
    # only parsed addresses and fixed words reach the unit file: no host name from a policy or a discovery document
    said = ", ".join(_uniq(w.split()[0] for w, _ in targets))
    text = ("[Service]\n"
            f"# Written from the enterprise policy ({said}). An address that changes needs: "
            "sudo spoolwarden enterprise egress\n"
            f"IPAddressAllow={' '.join(addrs)}\n")
    _check_unit_text(text)
    return text, notes


def _egress_ip(text: str):
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _write_enterprise_egress(ex: _Exec, enterprise_on: bool, *, resolve: Callable[[str], list[str]] = default_resolve,
                             discover: bool = True) -> bool:
    """Write or remove the egress drop-in; True when the file changed. An unreadable policy removes it (fail closed:
    the unit's own rules stay)."""
    text: str | None = None
    f = _under(ex.root, ENTERPRISE_EGRESS_DROPIN)
    old = _read_text(f)
    failed: list[str] = []
    if enterprise_on:
        from ..enterprise import policy
        try:
            pol = policy.load_policy()
        except policy.PolicyError as e:
            print(f"warning: the enterprise policy could not be read ({e}); the kit service gets no enterprise egress")
            pol = None
        if pol is not None:
            text, notes = enterprise_egress_text(pol, resolve=resolve,
                                                 discover=_oidc_discover(pol) if discover and not ex.dry else None,
                                                 keep=egress_allowed(old), failed=failed)
            for n in notes:
                print(f"warning: {n}")
            if failed and not ex.dry:
                _egress_lookup_event(failed, old)
    if text is not None:
        if old == text or (old is not None and set(egress_allowed(old)) == set(egress_allowed(text))):
            return False                # the same addresses (in any order): nothing to rewrite or restart
        ex.write(ENTERPRISE_EGRESS_DROPIN, text.encode("utf-8"), int(FileMode.PUBLIC_FILE))
        if not ex.dry:
            _egress_addresses_event(old, text)
        return True
    if old is not None and not ex.dry:
        f.unlink()
        _egress_addresses_event(old, None)
        return True
    return False


def egress_allowed(text: str | None) -> list[str]:
    """The addresses an egress drop-in's IPAddressAllow line names ([] for no drop-in)."""
    m = re.search(r"^IPAddressAllow=(.*)$", text or "", re.M)
    return m[1].split() if m else []


def _egress_addresses_event(old: str | None, new: str | None) -> None:
    """An audit event when the addresses the kit service may reach change (at apply, `enterprise egress` and its
    hourly timer, filament-kit-egress.timer): an endpoint that moved, or a DNS answer that changed."""
    before, after = egress_allowed(old), egress_allowed(new)
    if set(before) == set(after):
        return
    from .. import event_sink
    event_sink.emit_stored("enterprise.policy_changed", {"type": "hub", "id": "enterprise"},
                           {"setting": "egress_addresses", "state": "changed" if after else "removed",
                            "changes": f"IPAddressAllow: {' '.join(before) or 'none'} -> {' '.join(after) or 'none'}"})


def _egress_lookup_event(failed: list[str], old: str | None) -> None:
    """An audit event when an endpoint's name did not resolve: its last addresses stay allowed (F-096)."""
    from .. import event_sink
    event_sink.emit_stored("enterprise.policy_changed", {"type": "hub", "id": "enterprise"},
                           {"setting": "egress_addresses", "state": "lookup_failed",
                            "changes": f"{', '.join(failed)[:200]} did not resolve; still allowed: "
                                       f"{' '.join(egress_allowed(old)) or 'none'}"})


def _enterprise_egress_dropin(ex: _Exec, enterprise_on: str | bool) -> None:
    """Write or remove the filament-kit.service outbound egress drop-in from the enterprise policy (apply restarts
    the service after it), and the LDAP sync unit's."""
    _write_enterprise_egress(ex, enterprise_on == "on" or enterprise_on is True)
    _write_ldap_sync_egress(ex, enterprise_on == "on" or enterprise_on is True)


def refresh_enterprise_egress(*, run: Callable[[list[str]], None] = run_checked, root: Path = Path("/"),
                              resolve: Callable[[str], list[str]] = default_resolve, restart: bool = True,
                              discover: bool = True) -> bool:
    """After a policy change or an endpoint's new address: rewrite the egress drop-in and, when it changed, reload
    systemd and restart the kit service (`restart` False: the caller restarts it). True when it changed."""
    ex = _Exec(run, Path("."), Path(root))
    on = datastore_mode.postgres_bound() or "enterprise" in modules.enabled(config.load())
    changed = _write_enterprise_egress(ex, on, resolve=resolve, discover=discover)
    if _write_ldap_sync_egress(ex, on, resolve=resolve) and not changed:
        try:
            ex.cmd(["systemctl", "daemon-reload"])     # the LDAP sync unit is a oneshot: its next run reads it
        except (subprocess.CalledProcessError, OSError) as e:
            raise ApplyError(f"LDAP sync egress drop-in: {e}") from e
    if changed:
        try:
            ex.cmd(["systemctl", "daemon-reload"])
            if restart:
                ex.cmd(["systemctl", "try-restart", "filament-kit.service"])
        except (subprocess.CalledProcessError, OSError) as e:
            raise ApplyError(f"enterprise egress drop-in: {e}") from e
    return changed


def ldap_sync_egress_text(pol: dict, *, resolve: Callable[[str], list[str]] = default_resolve,
                          keep: list[str] | None = None, extra: list[str] | tuple[str, ...] = ()) -> str | None:
    """The LDAP sync unit's egress drop-in (I8): the directory's resolved addresses, filtered as the kit service's
    (`enterprise_egress_text`; ldap3 never uses the proxy), and `extra` (the remote database's pinned address, which
    root reaches from this unit as from the helper's). None when there is nothing to allow: the unit's own rules stay
    (loopback and the home network)."""
    toggles = pol.get("toggles") or {}
    ldap_only = {"toggles": {"ldap_sso": bool(toggles.get("ldap_sso"))}, "ldap": pol.get("ldap") or {}}
    failed: list[str] = []
    text, _notes = enterprise_egress_text(ldap_only, resolve=resolve, keep=keep, failed=failed)
    addrs = egress_allowed(text)
    for a in extra:
        try:
            net = ipaddress.ip_network(str(a), strict=False)
        except ValueError:
            continue
        if str(net) not in addrs:
            addrs.append(str(net))
    if not addrs:
        return None
    text = ("[Service]\n"
            "# Written from the enterprise policy (ldap.url) and the remote database's address. An address that "
            "changes needs: sudo spoolwarden enterprise egress\n"
            f"IPAddressAllow={' '.join(addrs)}\n")
    _check_unit_text(text)
    return text


def _write_ldap_sync_egress(ex: _Exec, enterprise_on: bool, *,
                            resolve: Callable[[str], list[str]] = default_resolve) -> bool:
    """Write or remove the LDAP sync unit's egress drop-in; True when the file changed. Enterprise off, or a policy
    that cannot be read, removes it (fail closed: the unit's own rules stay). The kit service's drop-in already
    reports lookups and address changes; this one says nothing of its own."""
    f = _under(ex.root, LDAP_SYNC_EGRESS_DROPIN)
    old = _read_text(f)
    text: str | None = None
    if enterprise_on:
        from ..enterprise import policy
        try:
            pol = policy.load_policy()
        except policy.PolicyError:
            pol = None
        if pol is not None:
            remote = _read_text(_under(ex.root, ENTERPRISE_DB_REMOTE_DROPIN.format(unit="filament-kit-setup@.service")))
            text = ldap_sync_egress_text(pol, resolve=resolve, keep=egress_allowed(old), extra=egress_allowed(remote))
    if text is not None:
        if old == text:
            return False
        ex.write(LDAP_SYNC_EGRESS_DROPIN, text.encode("utf-8"), int(FileMode.PUBLIC_FILE))
        return True
    if old is not None and not ex.dry:
        f.unlink()
        return True
    return False

