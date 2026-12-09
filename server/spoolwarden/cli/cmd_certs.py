"""Certificate and remote-access CLI commands."""
from __future__ import annotations

import socket

from .. import config, modules, output, pairing
from . import context
from .registry import ArgSpec, CommandSpec

_RENEW_PROMPT = (
    "Make a new certificate for this Hub? Every paired phone, PC and Weigh Station will see a changed "
    "certificate and must trust it again or be paired again. Tag Readers set up for this Hub must be set up again."
)


def _fingerprint_lines(fp: str) -> list[str]:
    """The certificate fingerprint in groups of four, eight groups to a line."""
    groups = [fp[i : i + 4] for i in range(0, len(fp), 4)]
    return ["  " + " ".join(groups[i : i + 8]) for i in range(0, len(groups), 8)]


def _make_hub_cert(cert_dir) -> str:
    cert_dir.mkdir(parents=True, exist_ok=True)
    full, short = socket.gethostname(), pairing.short_hostname()
    return pairing.make_cert(short, pairing.local_ips(), cert_dir, extra_dns=[full] if full != short else [])


def cmd_cert(renew: bool = False, yes: bool = False) -> int:
    """``certificate [--renew]``: make the Hub's certificate or renew it, printing its fingerprint."""
    cert = config.paths().etc / "cert.pem"
    restarted = True
    if renew:
        if not context._no_systemd() and not context._is_root():
            return output.need_sudo(context._sudo_command("sudo spoolwarden certificate --renew"))
        stop = context._confirm(_RENEW_PROMPT, "making a new certificate", yes=yes)
        if stop is not None:
            return stop
        fp = _make_hub_cert(cert.parent)
        restarted = context._restart_service()
        if restarted:
            output.emit({"ok": True, "made": True, "renewed": True, "fingerprint": fp})
        else:
            output.emit({"ok": False, "made": True, "renewed": True, "fingerprint": fp,
                         "error": "could not restart Spoolwarden"})
        output.out("Made a new certificate.")
        output.out("Tag Readers set up for this Hub must be set up again.")
    else:
        made = not cert.exists()
        fp = _make_hub_cert(cert.parent) if made else pairing.fingerprint(cert.read_bytes())
        output.emit({"ok": True, "made": made, "fingerprint": fp})
        output.out("Made a new certificate." if made else "Certificate present.")
        if made:
            output.out("Tag Readers set up for this Hub must be set up again.")
    output.out("Fingerprint:")
    output.out_lines(_fingerprint_lines(fp))
    return 0 if restarted else output.FAILED


def _handle_cert(args, **_kw) -> int:
    return cmd_cert(renew=args.renew, yes=args.yes) if getattr(args, "renew", False) else cmd_cert()


def _handle_remote_get_cert(args, **_kw) -> int:
    from .. import remote

    cfg = config.load()
    if "remote" in modules.enabled(cfg) and (context._no_systemd() or context._is_root()):
        stop = context._confirm(
            "Get the certificate now? Port 80 on your router must reach this Hub while it runs. "
            "Spoolwarden never changes your firewall or router.",
            "getting the certificate",
            yes=args.yes,
        )
        if stop is not None:
            return stop
    return remote.issue(cfg)


def _handle_remote_firewall(_args, **_kw) -> int:
    from .. import remote

    return remote.firewall(config.load())


_CERT_ARGS = (
    ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"}),
    ArgSpec(("--renew",), {"action": "store_true", "help": "make a new certificate for this Hub and restart it (root)"}),
)

COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(
        path=("certificate",),
        help="make the Hub's certificate if missing; print its fingerprint",
        args=_CERT_ARGS,
        handler=_handle_cert,
    ),
    CommandSpec(
        path=("cert",),
        help="the old spelling of certificate",
        args=_CERT_ARGS,
        handler=_handle_cert,
    ),
    CommandSpec(
        path=("remote",),
        help="remote access: get the certificate, show the firewall rules",
    ),
    CommandSpec(
        path=("remote", "get-certificate"),
        help="get the certificate with certbot (standalone on port 80) (root)",
        aliases=("issue",),
        args=(ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"}),),
        requires_root=True,
        handler=_handle_remote_get_cert,
    ),
    CommandSpec(
        path=("remote", "firewall"),
        help="print the firewall and port-forward rules to set up by hand",
        handler=_handle_remote_firewall,
    ),
)
