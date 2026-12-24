#!/usr/bin/env python3
"""The checks and the printed lines of the update-time migration (install.sh --migrate), plan 2.7.

Standard library only: install.sh runs it with the system `python3 -I`, before any program is installed and while only
the installed (0.7.7) program exists. Every path comes in as an argument (install.sh knows the host layout); nothing
here imports the Hub's own code.

  refuse  --etc DIR                 install.sh with no arguments: exit 10 and print the line to run by hand when the saved
                                    settings name Spoolman; exit 0 otherwise (also when they cannot be read)
  check   --etc --state --opt --lib the preflight: one plain message per failed check, exit 1 if any failed, nothing changed
                                    (--after-install: the step 5 rerun, once the 0.8 program is in, without the version check)
  version --etc --opt               only the version check (install.sh --migrate runs it before starting the unit)
  unpack  --tarball FILE --lib DIR  only the space the unpacked copy of the kept release needs (before it is unpacked)
  outcome --etc --phase N --rc N [--failing UNITS]
                                    the last line of the run's log, read from the settings on disk (the failure rule);
                                    exit 0 when the run finished, 1 when it did not
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlsplit

REPO = "thompsonfabco/Spoolwarden"  # the GitHub repository the lines below point at (same as release.REPO)
MIGRATE_VERSION = "0.8.0"  # the release whose update moves the Hub to the built-in inventory
FROM_VERSION = "0.7.7"  # the only version the migration starts from, and the way back
OK_PREFIX = "Migration finished"  # the last log line of a run that worked; install.sh --migrate exits 0 on it
FAIL_PREFIX = "Migration failed"  # the last log line of a run that did not
MIGRATE_UNIT = "spoolwarden-migrate"  # the transient unit that runs the update (install.sh MIGRATE_UNIT); its journal holds the failed step's output
REPAIR_LINE = "sudo spoolwarden modules apply"  # what finishes a switch that was committed but not completed
# the line the 0.7.x updater cannot run for the owner: the 0.8.0 tag URL, never releases/latest (plan 2.7, F58)
MIGRATE_LINE = (f"curl -fsSL https://github.com/{REPO}/releases/download/v{MIGRATE_VERSION}/get.sh"
                f" | sudo bash -s -- --version {MIGRATE_VERSION} --migrate")
BACK_LINE = (f"curl -fsSL https://github.com/{REPO}/releases/download/v{FROM_VERSION}/get.sh"
             f" | sudo bash -s -- --version {FROM_VERSION}")  # the way back to 0.7.7, needing no kept copy (plan 2.4(1))
REFUSAL = ("This update moves the Hub from Spoolman to the built-in inventory. "
           f"Run it yourself: {MIGRATE_LINE}")  # printed by install.sh run with no arguments on a Spoolman config
# the same sentence as inventory_backends.RECOVERY_LINE (a test compares them when that module exists)
RECOVERY_LINE = ("This Hub has the 0.8 program, but its settings still name Spoolman. "
                 f"Go back to {FROM_VERSION} with: {BACK_LINE} ; then run the update again with --migrate.")
SUPPORTED_SOURCE_VERSIONS = ("0.27.0",)  # Spoolman versions the importers were tested against
SOURCE_URL = "http://127.0.0.1:7912"  # where the Hub-managed Spoolman answers (case A)
DEFAULT_SOURCE_DB = "/var/lib/spoolman/spoolman.db"  # the managed Spoolman's database file
DEFAULT_SOURCE_MARKER_DIR = "/opt/spoolman"  # the managed Spoolman's program folder
MARKER_NAME = ".fk-installed"  # the file the Hub writes there when it installed that Spoolman itself (inventory_migration.SOURCE_MARKER)
SPOOLMAN_USER = "spoolman"  # the user that owns the managed database file (backup.policy.SPOOLMAN_USER)
HUB_LISTENER_PORT = 7912  # the port the Hub's compatibility listener takes (and a Spoolman held before)
LEGACY_MODULES = frozenset({"server", "ai_intake", "library", "printers", "presets", "backup"})  # a config without `modules`
COMPARE_GAP = 10.0  # seconds between the two reads of a remote source (D4)
PAGE = 100  # rows asked of the source per request
MAX_ROWS = 100_000  # most rows read per record kind
MAX_BODY = 8 * 1024 * 1024  # most bytes read from one Moonraker answer
TIMEOUT = 8.0  # seconds a request may take
IDLE_STATES = frozenset({"standby", "complete", "cancelled", "error"})  # print_stats states that mean not printing
DISK_MARGIN = 64 * 1024 * 1024  # bytes kept free besides everything the update measures it needs
MIB = 2**20  # one mebibyte
UNKNOWN_PACKAGE_MIB = 128  # MiB budgeted for a package the table below does not know
NATIVE_URL = "http://127.0.0.1:7913"  # where the built-in inventory answers (a Hub that already moved)
MAX_PAGE_BYTES = 4 * MIB  # the largest page the capture reads (inventory_migration.MAX_PAGE_BYTES; a test compares them)
MAX_CAPTURE_BYTES = 128 * MIB  # the most one capture reads (inventory_migration.MAX_CAPTURE_BYTES)
SOURCE_UNIT = "spoolman.service"  # the managed Spoolman's unit: the capture needs it enabled
# Free space the whole update needs (F-06b-4), by what the run does in order. Everything is measured on this host or taken
# from the release artefacts; the factors are generous on purpose, a refusal costs a free-up and a run out of space costs a
# stopped Hub:
#   data     staging builds the new store and checks it (2 x the source database), the pre-update backup holds the Hub's
#            data folder and the source database (1 x each);
#   program  pip unpacks every wheel of the release three times (cache, build, installed) and keeps the old packages
#            beside the new ones while it upgrades in place (2 x the installed venv, which also covers the dependencies
#            it fetches);
#   packages the apt index is refreshed beside the old one (1 x the lists now), and each package that is not installed
#            yet needs its APT_PACKAGE_MIB (download, unpacked files and what it pulls in);
# and DISK_MARGIN on top. Data and packages are charged to the --lib folder, the program to the --opt folder; two folders
# on one filesystem add up.
APT_PACKAGE_MIB = {  # apt package -> MiB budgeted when it is not installed (a test lists them against the module registry)
    "python3-venv": 64, "curl": 16,                                          # install.sh, always
    "avahi-daemon": 32, "libnss-mdns": 8,                                    # server
    "nginx": 64, "certbot": 160,                                             # remote access
    "postgresql-common": 16, "postgresql": 512, "postgresql-client": 64, "libpq5": 8,   # enterprise; also -<version>
    "ffmpeg": 512,                                                           # printers (cameras), station
    "alsa-utils": 32, "espeak-ng": 64,                                       # station
}
BASE_PACKAGES = ("python3-venv", "curl")  # what install.sh installs on every run
MODULE_PACKAGES = {  # module -> the apt packages `modules apply` installs for it (a test compares this with the registry)
    "server": ("avahi-daemon", "libnss-mdns"), "remote": ("nginx", "certbot"),
    "enterprise": ("postgresql-common", "libpq5"),  # and the versioned ones (pg_packages)
    "printers": ("ffmpeg",), "station": ("alsa-utils", "libnss-mdns", "espeak-ng", "ffmpeg"),
}
PROGRAM_DISTS = ("spoolwarden", "filament_kit")  # dist-info names of the program: 0.7.6 and older were built as filament-kit
READ_ERRORS = (urllib.error.URLError, OSError, ValueError, RecursionError, http.client.HTTPException)  # what a read may raise
LOOPBACK_NAMES = frozenset({"", "127.0.0.1", "localhost", "::1"})  # hosts that mean this computer


@dataclass
class Settings:
    """The parts of the saved settings the checks read."""

    backend: str | None = None  # inventory_backend as saved (None: no such key)
    url: str = ""  # spoolman_url
    modules: dict = field(default_factory=dict)  # module name -> on, as saved ({} when the file has no modules)
    has_modules: bool = False  # False: a file from before modules (the server mode)
    empty: bool = False  # True: the file holds no settings at all (a new install)

    def enabled(self) -> set[str]:
        """Names switched on."""
        if not self.has_modules:
            return set(LEGACY_MODULES)
        return {n for n, v in self.modules.items() if v}

    def names_spoolman(self) -> bool:
        """True when this Hub's settings name Spoolman: the one rule of inventory_backends.names_spoolman, copied here
        because this file runs without the program (tests/test_update_migration.py pins both on one table of cases)."""
        if self.backend == "spoolman" or self.modules.get("spoolman") is True:
            return True
        return not self.empty and self.backend is None and "server" in self.enabled()


def _literal(v: str):
    """An XML attribute as the JSON value it was written from (true/false/number)."""
    if v in ("true", "false"):
        return v == "true"
    return v


def _json_settings(js: Path) -> Settings | None:
    """The settings in a config.json; None when it does not read as an object."""
    try:
        data = json.loads(js.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    mods = data.get("modules")
    backend = data.get("inventory_backend")
    return Settings(backend=None if backend is None else str(backend), url=str(data.get("spoolman_url") or ""),
                    modules=mods if isinstance(mods, dict) else {}, has_modules=isinstance(mods, dict), empty=not data)


def read_settings(etc: Path) -> Settings | None:
    """The Hub loader's order (config.load_raw): config.xml first; config.json only when it was changed after the XML was
    written (the hash the XML records as json-sha256 differs) or when the XML does not read; None when neither reads."""
    js = Path(etc) / "config.json"
    xf = Path(etc) / "config.xml"
    if xf.is_file():
        try:
            root = ET.fromstring(xf.read_bytes())
        except (OSError, ET.ParseError):
            root = None
        if root is not None:
            recorded = root.get("json-sha256")
            if recorded is not None and js.is_file():
                try:
                    same = hashlib.sha256(js.read_bytes()).hexdigest() == recorded
                except OSError:
                    same = True
                other = None if same else _json_settings(js)
                if other is not None:
                    return other
            mods = root.find("modules")
            return Settings(backend=root.get("inventory-backend"), url=str(root.get("spoolman-url") or ""),
                            modules={k.replace("-", "_"): _literal(v) for k, v in mods.attrib.items()} if mods is not None else {},
                            has_modules=mods is not None, empty=not set(root.attrib) - {"version", "json-sha256"} and len(root) == 0)
    return _json_settings(js) if js.is_file() else None


def parse_version(text: str) -> tuple[int, int, int] | None:
    """(major, minor, patch) of a plain release number, else None."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", text)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def installed_version(opt: Path) -> str | None:
    """The program version in the Hub's venv, from the dist-info folders (no import: this runs without the venv).
    Both program names count, so a 0.7.6 or older Hub is named by its number (F-06b-1)."""
    best: tuple[int, int, int] | None = None
    for name in PROGRAM_DISTS:
        for d in Path(opt).glob(f"venv/lib/python*/site-packages/{name}-*.dist-info"):
            m = re.fullmatch(name + r"-(\d+\.\d+\.\d+)\.dist-info", d.name)
            v = parse_version(m[1]) if m else None
            if v and (best is None or v > best):
                best = v
    return ".".join(map(str, best)) if best else None


@dataclass
class Refusal:
    """One failed check."""

    check: str  # short name of the check, for the log and the tests
    message: str  # the plain sentence printed for it


def check_version(st: Settings | None, opt: Path) -> list[Refusal]:
    """0.7.7 is required: older asks for it first (its own backup restores on the way back), a 0.8 program has no way to
    make that backup and gets the way back to 0.7.7."""
    have = installed_version(opt)
    v = parse_version(have) if have else None
    want = parse_version(FROM_VERSION)
    if v == want:
        return []
    if v is not None and v > want:
        if st is None or st.names_spoolman():
            return [Refusal("version", RECOVERY_LINE)]
        return [Refusal("version", "This Hub already uses the built-in inventory; there is nothing to move.")]
    return [Refusal("version", f"This Hub runs Spoolwarden {have or 'of an unknown version'}. Update to {FROM_VERSION} first "
                    f"with: {BACK_LINE} ; then run this line again.")]


# ---------------------------------------------------------------- the source (Spoolman) and its checks

CGNAT = ipaddress.ip_network("100.64.0.0/10")  # the shared range VPN overlays use; plain http is accepted there as on a private network (inventory_migration.CGNAT)


def _private(host: str) -> bool:
    """True when `host` resolves only to private, loopback or overlay (100.64.0.0/10) addresses (plain http is allowed there)."""
    if host in LOOPBACK_NAMES:
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    return bool(infos) and all((a := ipaddress.ip_address(i[4][0].split("%")[0])).is_private or a in CGNAT for i in infos)


def fingerprint(host: str, port: int) -> str | None:
    """SHA-256 of the DER certificate `host:port` presents (lower-case hex), without verifying it."""
    try:
        pem = ssl.get_server_certificate((host, port), timeout=TIMEOUT)
    except (OSError, ssl.SSLError):
        return None
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def clean_fingerprint(text: str | None) -> str:
    """A pasted SHA-256 fingerprint as 64 lower-case hex digits ('' when it is not one)."""
    t = (text or "").replace(":", "").strip().lower()
    return t if re.fullmatch(r"[0-9a-f]{64}", t) else ""


class _PinnedConnection(http.client.HTTPSConnection):
    """An HTTPS connection that, once the TLS handshake is done, checks the certificate the server presented against the
    one fingerprint the owner confirmed with --trust-cert, on every connection (the capture does the same per request)."""

    pin = ""  # the confirmed SHA-256 fingerprint, lower-case hex

    def connect(self):
        super().connect()
        der = self.sock.getpeercert(binary_form=True)
        if not der or hashlib.sha256(der).hexdigest() != self.pin:
            self.close()
            raise ssl.SSLCertVerificationError("the certificate is not the one confirmed with --trust-cert")


class _PinnedHandler(urllib.request.HTTPSHandler):
    """HTTPS through `_PinnedConnection`: the context does not verify the chain, the fingerprint is checked instead."""

    def __init__(self, context: ssl.SSLContext, pin: str):
        super().__init__(context=context)
        self._pin = pin  # the fingerprint every connection must present

    def https_open(self, req):
        pin = self._pin

        def connection(host, **kw):
            conn = _PinnedConnection(host, **kw)
            conn.pin = pin
            return conn

        return self.do_open(connection, req, context=self._context)


class Source:
    """A Spoolman reached by address: reads only, one request at a time."""

    def __init__(self, url: str, trust_cert: str = ""):
        self.url = url.rstrip("/")  # base address, no trailing slash
        self.trust = clean_fingerprint(trust_cert)  # the one certificate the owner accepted, or ''
        self.ctx: ssl.SSLContext | None = None  # set to a pinned context once the certificate is accepted
        self.last_length = 0  # bytes of the last answer (the capture adds these up against its limit)

    def get(self, path: str):
        """(parsed JSON, headers) of GET path, read as the capture reads: no redirect is followed and only a 200 counts
        (inventory_migration._Origin.get). Other urllib errors propagate."""
        req = urllib.request.Request(self.url + path, headers={"Accept": "application/json"})
        handlers = []
        if self.ctx is not None:      # an accepted certificate: the chain is not verified, so its fingerprint is
            handlers = [_PinnedHandler(self.ctx, self.trust) if self.trust else urllib.request.HTTPSHandler(context=self.ctx)]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(), *handlers)
        try:
            resp = opener.open(req, timeout=TIMEOUT)
        except urllib.error.HTTPError as exc:
            raise SourceAnswer(f"answered {exc.code} to {path.split('?')[0]}, not a plain 200 read") from None
        with resp:
            if resp.status != 200:
                raise SourceAnswer(f"answered {resp.status} to {path.split('?')[0]}, not a plain 200 read")
            body = resp.read(MAX_PAGE_BYTES + 1)
            if len(body) > MAX_PAGE_BYTES:
                raise SourceAnswer("sent a page that is too large to import")
            self.last_length = len(body)
            return json.loads(body), resp.headers


class SourceAnswer(ValueError):
    """The source answered, but not in a way the capture accepts (the message says how)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect: the capture's connection does not either, so a 3xx is a refusal here too."""

    def redirect_request(self, *args, **kwargs):
        return None


def _printable(text: str, limit: int = 40) -> str:
    """`text` for a message: printable characters only, cut short (a source on a loopback port may send anything)."""
    return "".join(c for c in str(text) if c.isprintable())[:limit]


def _cert_error(exc: BaseException) -> bool:
    """True when `exc` is (or wraps) a failed certificate check."""
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, ssl.SSLCertVerificationError) or isinstance(exc, ssl.SSLCertVerificationError)


def probe(src: Source) -> tuple[dict | None, list[Refusal]]:
    """GET /api/v1/info; (the info, []) or (None, the refusals). A certificate that does not verify is accepted only when
    its fingerprint is the one given with --trust-cert."""
    parts = urlsplit(src.url)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host:
        return None, [Refusal("source", f"The Spoolman address {src.url!r} is not an http or https address.")]
    if parts.scheme == "http" and not _private(host):
        return None, [Refusal("source", f"{src.url} is plain http to a public address. Use an https address, or run the "
                              "update from a Spoolman on your own network.")]
    try:
        info, _ = src.get("/api/v1/info")
    except SourceAnswer as exc:
        return None, [Refusal("source", f"Spoolman at {src.url} {_printable(exc, 120)}. The update reads it without following "
                              "redirects: give the address that answers directly.")]
    except READ_ERRORS as exc:
        if parts.scheme == "https" and _cert_error(exc):
            fp = fingerprint(host, parts.port or 443)
            if fp and src.trust == fp:
                src.ctx = ssl.create_default_context()
                src.ctx.check_hostname = False
                src.ctx.verify_mode = ssl.CERT_NONE
                try:
                    info, _ = src.get("/api/v1/info")
                except READ_ERRORS:
                    return None, [Refusal("source", f"Spoolman at {src.url} did not answer.")]
            else:
                return None, [Refusal("certificate", f"The certificate of {host} is not trusted (SHA-256 {fp or 'unreadable'}). "
                                      f"If it is yours, run the same line again with --trust-cert {fp or '<sha256>'}.")]
        else:
            return None, [Refusal("source", f"Spoolman at {src.url} is not answering. Start it, then run the line again.")]
    version = str(info.get("version", "")) if isinstance(info, dict) else ""
    if isinstance(info, dict) and str(info.get("name", "")).startswith("Spoolwarden"):  # the capture refuses it too
        return None, [Refusal("source", f"{src.url} is this Hub's own inventory, not a Spoolman. Set the address of the "
                              "Spoolman, then run the line again.")]
    if version not in SUPPORTED_SOURCE_VERSIONS:
        return None, [Refusal("version-source", f"Spoolman at {src.url} is version {_printable(version) or 'unknown'}; the update reads "
                              f"only {', '.join(SUPPORTED_SOURCE_VERSIONS)}. Nothing was changed.")]
    return info, []


def listing_path(kind: str, query: dict) -> str:
    """The path of one page of `kind` records."""
    return f"/api/v1/{kind}?{urlencode(query)}"


def read_all(src: Source) -> dict:
    """Every vendor, filament and spool (archived included) as the source lists them: {kind: [rows]}, read as
    `inventory_migration._capture` reads them (same query, same stops): a record count on every page that does not
    change, a page no longer than asked, whole integer ids that only grow, the row and byte limits. Any stop raises
    ValueError, so a source the capture would stop on is refused before anything changes."""
    out: dict[str, list] = {}
    size = 0
    for kind in ("vendor", "filament", "spool"):
        rows: list = []
        total = None
        previous = 0
        while total is None or len(rows) < total:
            query = {"sort": "id:asc", "limit": PAGE, "offset": len(rows)}
            if kind == "spool":
                query["allow_archived"] = "true"
            page, headers = src.get(listing_path(kind, query))
            size += src.last_length
            count = int(headers.get("X-Total-Count") or "-1")
            if size > MAX_CAPTURE_BYTES or not 0 <= count <= MAX_ROWS:
                raise SourceAnswer("is over the size or row limits of the update, or gives no reliable record count")
            if total is not None and count != total:
                raise SourceAnswer("changed its record count while it was read")
            total = count
            remaining = total - len(rows)
            if not isinstance(page, list) or len(page) > min(PAGE, remaining) or (remaining and not page):
                raise SourceAnswer(f"sent an incomplete or over-long {kind} page")
            for row in page:
                key = row.get("id") if isinstance(row, dict) else None
                if type(key) is not int or key <= previous:
                    raise SourceAnswer(f"sent {kind} ids that are duplicated or out of order")
                previous = key
            rows.extend(page)
        out[kind] = rows
    return out


def read_extras(src: Source) -> dict:
    """The field definitions and settings, read and shape-checked as `inventory_migration._read_api` reads them."""
    fields: list = []
    for entity in ("vendor", "filament", "spool"):
        defs, _ = src.get(f"/api/v1/field/{entity}")
        if not isinstance(defs, list) or any(not isinstance(d, dict) for d in defs):
            raise SourceAnswer("sent field definitions that cannot be read")
        fields.append([entity, defs])
    listing, _ = src.get("/api/v1/setting/")
    if not isinstance(listing, dict):
        raise SourceAnswer("sent settings that cannot be read")
    settings = {k: v["value"] for k, v in sorted(listing.items())
                if isinstance(v, dict) and v.get("is_set") and isinstance(v.get("value"), str) and not k.startswith("extra_fields_")}
    return {"fields": fields, "settings": settings}


def read_snapshot(src: Source) -> dict:
    """One whole read of an address source: records, field definitions and settings (the capture's `_read_api`)."""
    data = read_all(src)
    data["extras"] = read_extras(src)
    return data


def digest(data: dict) -> dict:
    """What the two reads are compared by (counts, highest ids, canonical-JSON hash), plus the bytes read."""
    result: dict = {}
    size = 0
    for kind in ("vendor", "filament", "spool"):
        rows = data[kind]
        ids = [r.get("id") for r in rows if isinstance(r, dict) and isinstance(r.get("id"), int)]
        blob = json.dumps(sorted(rows, key=lambda r: r.get("id", 0) if isinstance(r, dict) else 0), sort_keys=True,
                          separators=(",", ":")).encode("utf-8")
        size += len(blob)
        result[kind] = {"count": len(rows), "max_id": max(ids) if ids else 0, "sha256": hashlib.sha256(blob).hexdigest()}
    result["extras"] = hashlib.sha256(json.dumps(data.get("extras"), sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    result["bytes"] = size
    return result


def difference(a: dict, b: dict) -> str | None:
    """A sentence naming what changed between two digests, or None when they agree."""
    parts = []
    for kind in ("vendor", "filament", "spool"):
        x, y = a[kind], b[kind]
        if x["count"] != y["count"]:
            parts.append(f"{kind} count {x['count']} -> {y['count']}")
        elif x["max_id"] != y["max_id"]:
            parts.append(f"{kind} highest id {x['max_id']} -> {y['max_id']}")
        elif x["sha256"] != y["sha256"]:
            parts.append(f"{kind} contents changed")
    if not parts and a["extras"] != b["extras"]:
        parts.append("fields or settings changed")
    return "; ".join(parts) or None


def check_pinned(src: Source) -> list[Refusal]:
    """With --trust-cert the capture compares the certificate that answers with the one confirmed, on every request; here
    once after the reads (also for a certificate the system trusts)."""
    parts = urlsplit(src.url)
    if parts.scheme != "https" or not src.trust:
        return []
    fp = fingerprint(parts.hostname or "", parts.port or 443)
    if fp != src.trust:
        return [Refusal("certificate", f"The certificate of {parts.hostname} is not the one confirmed with --trust-cert "
                        f"(it presents SHA-256 {fp or 'unreadable'}). Nothing was changed.")]
    return []


def compare_reads(src: Source, *, anyway: bool, gap: float = COMPARE_GAP, sleep=time.sleep) -> tuple[int, list[Refusal]]:
    """D4: two reads `gap` seconds apart. (bytes read, refusals); a difference refuses unless `anyway`."""
    try:
        first = digest(read_snapshot(src))
        sleep(gap)
        second = digest(read_snapshot(src))
    except READ_ERRORS as exc:
        if src.trust and _cert_error(exc):
            host = urlsplit(src.url).hostname
            return 0, [Refusal("certificate", f"The certificate of {host} changed during the reads: it is not the one "
                               "confirmed with --trust-cert. Nothing was changed.")]
        why = _printable(exc, 120) if isinstance(exc, SourceAnswer) else type(exc).__name__
        return 0, [Refusal("read", f"Spoolman at {src.url} could not be read in full ({why}). "
                           "Nothing was changed; check it and run the line again.")]
    bad = check_pinned(src)
    if bad:
        return second["bytes"], bad
    diff = difference(first, second)
    if diff and not anyway:
        return second["bytes"], [Refusal("writers", f"Spoolman at {src.url} changed while it was read twice, {gap:g} seconds apart "
                                         f"({diff}). Something is still writing to it. Pause that, then run the line again; "
                                         "or add --import-anyway to import the second read and record the difference.")]
    return second["bytes"], []


# ---------------------------------------------------------------- printers

@dataclass
class KlipperPrinter:
    """A registered Klipper printer, as the registry file lists it."""

    pid: str  # registry id
    name: str  # shown name ('' falls back to pid)
    host: str  # Moonraker host or address
    port: int  # Moonraker port
    api_key: str  # Moonraker API key, '' when none

    def label(self) -> str:
        """The name the owner knows it by."""
        return self.name or self.pid


def read_printers(state: Path) -> list[KlipperPrinter]:
    """The registered Klipper printers (printers.xml, mode 600, read as root)."""
    f = Path(state) / "printers.xml"
    try:
        root = ET.fromstring(f.read_bytes())
    except (OSError, ET.ParseError):
        return []
    out = []
    for el in root.findall("printer"):
        if el.get("family") != "klipper":
            continue
        try:
            port = int(el.get("port", "7125"))
        except ValueError:
            port = 7125
        key = el.find("api-key")
        out.append(KlipperPrinter(el.get("id", ""), el.get("name", ""), el.get("host") or el.get("ip", ""), port,
                                  (key.text or "").strip() if key is not None else ""))
    return out


def moonraker(p: KlipperPrinter, path: str):
    """The `result` of GET path on the printer's Moonraker; OSError-family exceptions propagate."""
    req = urllib.request.Request(f"http://{p.host}:{p.port}{path}", headers={"X-Api-Key": p.api_key} if p.api_key else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=4) as resp:
        return json.loads(resp.read(MAX_BODY))["result"]


def hub_addresses(toward: str | None = None) -> set[str]:
    """Addresses that mean this computer: loopback, what its name resolves to and, when `toward` is a host, the address
    the system would use to reach it."""
    found = {"127.0.0.1", "::1"}
    try:
        found.update(i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None))
    except OSError:
        pass
    if toward:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((toward, 9))
                found.add(s.getsockname()[0])
        except OSError:
            pass
    return found


def points_at_hub(server: str, printer: KlipperPrinter) -> bool:
    """True when the printer's `[spoolman] server` is this computer's port 7912."""
    parts = urlsplit(server if "://" in server else "http://" + server)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if port != HUB_LISTENER_PORT:
        return False
    if host in LOOPBACK_NAMES:
        return True
    try:
        resolved = {i[4][0] for i in socket.getaddrinfo(host, None)}
    except OSError:
        return False
    return bool(resolved & hub_addresses(printer.host))


def printer_checks(printers: list[KlipperPrinter], *, case: str, repoint: bool, get=moonraker) -> list[Refusal]:
    """Klipper printers idle, and none on a separate Spoolman (unless --repoint-printers; never in case B)."""
    refusals: list[Refusal] = []
    busy, silent, separate, on_hub = [], [], [], []
    for p in printers:
        try:
            state = (get(p, "/printer/objects/query?print_stats")["status"]["print_stats"] or {}).get("state")
            server = ((get(p, "/server/config").get("config") or {}).get("spoolman") or {}).get("server")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, urllib.error.URLError):
            silent.append(p.label())
            continue
        if state not in IDLE_STATES:
            busy.append(p.label())
        if isinstance(server, str) and server:
            here = points_at_hub(server, p)
            if case == "B" and here:
                on_hub.append(p.label())
            elif not here:
                separate.append(p.label())
    if busy:
        refusals.append(Refusal("printers-idle", f"{', '.join(busy)} {'is' if len(busy) == 1 else 'are'} printing or paused. "
                                "Wait until every Klipper printer is idle, then run the line again."))
    if silent:
        refusals.append(Refusal("printers-reachable", f"{', '.join(silent)} did not answer, so it cannot be shown to be idle. "
                                "Switch it on, or remove it from the Hub's printers, then run the line again."))
    if on_hub:
        n = len(on_hub)
        refusals.append(Refusal("port-7912", f"Another Spoolman on this computer holds port {HUB_LISTENER_PORT} and {n} Klipper "
                                f"printer{'s' if n != 1 else ''} report to it ({', '.join(on_hub)}). Free port {HUB_LISTENER_PORT} (move the other "
                                "Spoolman to another port and point this Hub at its new address), then run the update again."))
    if separate and not repoint:
        refusals.append(Refusal("printers-spoolman", f"{', '.join(separate)} report to a Spoolman that is not this Hub's. "
                                "Point them at this Hub yourself after the update, or add --repoint-printers to have the "
                                "update do it."))
    return refusals


# ---------------------------------------------------------------- the whole preflight

def has_marker(folder: Path) -> bool:
    """True when the Hub's own install marker is in the Spoolman program folder (so the Hub installed that Spoolman)."""
    try:
        return (Path(folder) / MARKER_NAME).is_file()
    except OSError:
        return False


@dataclass(frozen=True)
class SourceChoice:
    """Which Spoolman the update reads, decided once from the saved settings."""

    kind: str  # managed (the Hub's own, read under the writer freeze), url (read through its API) or none
    url: str  # the address to read ('' for none)
    why: str  # for none: the sentence that says what is wrong


def choose_source(url: str, modules: dict, has_modules: bool, marker: bool) -> SourceChoice:
    """The one decision on which Spoolman is read and whether it can be: this preflight and `update-migrate run` both take
    it (inventory_migration.choose_source is its copy for the program, which does not exist yet while this runs; one table
    of cases in tests/test_update_migration.py runs both). The Hub's own Spoolman is managed when it sits at the default
    local address, the Hub installed it (marker), its module is on (a file from before modules always ran it) and the Hub
    service is on. Any other address, a foreign Spoolman on this computer included, is read through its API."""
    text = (url or "").strip() or SOURCE_URL  # a file without the key means the default address
    norm = text.rstrip("/")
    parts = urlsplit(norm)
    try:
        parts.port  # a bad port raises
        bad = False
    except ValueError:
        bad = True
    if (bad or parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment
            or parts.username is not None or parts.password is not None):
        return SourceChoice("none", "", f"The Spoolman address {text!r} is not an http or https address of the form "
                            "http://host:port. Correct it in the Hub's settings, then run the line again.")
    if norm == NATIVE_URL:
        return SourceChoice("none", "", "The settings point at the built-in inventory's own address, so there is no Spoolman to "
                            "read. Set the address of the Spoolman, then run the line again.")
    on = (lambda name: not has_modules or bool(modules.get(name)))  # a pre-modules file has both on
    if norm == SOURCE_URL and marker and on("spoolman") and on("server"):
        return SourceChoice("managed", SOURCE_URL, "")
    return SourceChoice("url", norm, "")


def classify(st: Settings, marker_dir: Path) -> str:
    """A (the Hub's own managed Spoolman), B (another Spoolman on this computer), C (one reached by address) or '' (no
    Spoolman can be read)."""
    choice = choose_source(st.url, st.modules, st.has_modules, has_marker(marker_dir))
    if choice.kind == "none":
        return ""
    if choice.kind == "managed":
        return "A"
    return "B" if (urlsplit(choice.url).hostname or "") in LOOPBACK_NAMES else "C"


def default_source_db() -> str:
    """The managed Spoolman's database file as the Hub's own backup code names it (backup.policy.spoolman_db): the
    environment (the new variable name, then the old one), else the default path."""
    for name in ("SPOOLWARDEN_SPOOLMAN_DB", "FK_SPOOLMAN_DB"):
        if os.environ.get(name) is not None:
            return os.environ[name]
    return DEFAULT_SOURCE_DB


def main_pid(unit: str) -> int:
    """The main process id systemd holds for `unit` (0 when it does not run or systemd cannot say)."""
    try:
        out = subprocess.run(["systemctl", "show", "--property=MainPID", "--value", unit], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return int(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def owns_file(pid: int, info: os.stat_result) -> bool:
    """True when process `pid` holds the file described by `info` open (what `_owns_source` checks, from /proc)."""
    try:
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                if os.path.samestat(info, fd.stat()):
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


HOLD_CHECKS = 5  # how many times the preflight looks again for the open database file after its one read request
HOLD_GAP = 0.5  # seconds between those looks (at most 2.5 s in all)


def holds_database(pid: int, info: os.stat_result, src: Source | None, sleep=time.sleep) -> bool:
    """`owns_file`, for a source that opens its database file only at its first request: when the file is not open yet, make
    ONE read-only request to the local source (one vendor), then look again up to HOLD_CHECKS times, HOLD_GAP apart. A
    source that does not answer, or never opens the file, stays refused. Without `src` there is no request."""
    if owns_file(pid, info):
        return True
    if src is None:
        return False
    try:
        src.get(listing_path("vendor", {"limit": 1}))
    except READ_ERRORS:
        return False
    for _ in range(HOLD_CHECKS):
        sleep(HOLD_GAP)
        if owns_file(pid, info):
            return True
    return False


def managed_checks(db: Path, src: Source | None = None, sleep=time.sleep) -> tuple[int, list[Refusal]]:
    """Everything `_capture_managed` demands of the managed Spoolman before it freezes it: its unit enabled, its database
    a regular file that is not a link, owned by root, the Spoolman user or this process, the process systemd holds for the
    unit running and holding that very file (a second Spoolman, or a database path that is not the Hub's, is refused here),
    and the file openable. The owner's database is never opened as a writer: the open comes last, only when the checks
    before it passed, and is read-only and `immutable=1` (SQLite takes no lock and makes no -wal, -shm or journal file;
    safe here because only the table list is read, never the rows). (the database size, the refusals); the name is `freeze`."""
    out: list[Refusal] = []
    size = 0
    if not unit_is_enabled(SOURCE_UNIT):
        out.append(Refusal("freeze", f"The managed Spoolman service ({SOURCE_UNIT}) is not enabled, which the update needs for "
                           "its recovery. Enable it (sudo systemctl enable spoolman), then run the line again."))
    info = None
    try:
        fd = os.open(db, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        size = info.st_size
        try:
            size += os.stat(f"{db}-wal").st_size  # a copy or a backup carries what the write-ahead log holds
        except OSError:
            pass
        owners = {0, os.getuid() if hasattr(os, "getuid") else 0}
        try:
            import pwd
            owners.add(pwd.getpwnam(SPOOLMAN_USER).pw_uid)
        except (ImportError, KeyError):
            pass
        if info.st_uid not in owners:
            raise OSError("owned by another user")
    except OSError:
        info = None
        out.append(Refusal("freeze", f"The managed Spoolman's database file {db} cannot be opened safely, so its writers "
                           "cannot be paused for the copy. Nothing was changed."))
    pid = main_pid(SOURCE_UNIT)
    if not pid:
        out.append(Refusal("freeze", f"The managed Spoolman service ({SOURCE_UNIT}) is not running. Start it, then run the line again."))
    elif info is not None and not holds_database(pid, info, src, sleep):
        out.append(Refusal("freeze", f"The Spoolman that runs ({SOURCE_UNIT}, process {pid}) does not hold {db}, so that file is not "
                           "the one it serves. Nothing was changed."))
    if info is not None and not out:
        try:
            with closing(sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True, timeout=5)) as con:
                con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.Error:
            out.append(Refusal("freeze", f"The managed Spoolman's database file {db} cannot be opened safely, so its writers "
                               "cannot be paused for the copy. Nothing was changed."))
    return size, out


def tree_bytes(path: Path) -> int:
    """Bytes of every file under `path` (0 when it is not a folder); a file that goes away or cannot be read while the
    tree is walked is skipped, never the whole tree."""
    total = 0
    try:
        files = list(Path(path).rglob("*")) if Path(path).is_dir() else []
    except OSError:
        return 0
    for f in files:
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            continue
    return total


def wheel_bytes(release_dir: Path | None) -> int:
    """Bytes of the program wheels of the unpacked release (0 without one)."""
    try:
        return sum(f.stat().st_size for f in Path(release_dir).rglob("*.whl")) if release_dir and Path(release_dir).is_dir() else 0
    except OSError:
        return 0


def unit_is_enabled(unit: str) -> bool:
    """True when systemd says `unit` is enabled (a host without systemctl says no)."""
    try:
        return subprocess.run(["systemctl", "is-enabled", "--quiet", unit], stdin=subprocess.DEVNULL,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def pkg_installed(name: str) -> bool:
    """True when dpkg says the package is installed (a host without dpkg says no, so it is budgeted)."""
    try:
        out = subprocess.run(["dpkg-query", "-W", "-f=${Status}", name], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return out.strip().endswith("installed") and "not-installed" not in out and "deinstall" not in out


def pg_release():
    """The program's one place for this system's PostgreSQL (spoolwarden/pg_release.py), loaded by path: the release
    carries a copy beside this file, a source tree has it under server/."""
    here = Path(__file__).resolve().parent  # the install folder
    path = here / "pg_release.py"  # the release's copy
    if not path.is_file():
        path = here.parent / "server" / "spoolwarden" / "pg_release.py"
    spec = importlib.util.spec_from_file_location("sw_pg_release", path)  # how Python loads a file
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pg_packages() -> tuple[str, ...]:
    """The versioned PostgreSQL packages Enterprise needs here; unversioned names, for the budget, when unknown."""
    release = pg_release()
    major = release.package_major()  # the cluster's, else the system's default
    if major is None:
        return ("postgresql", "postgresql-client")
    return tuple(n for n in release.packages(major) if n not in release.BASE_PACKAGES)


def missing_packages(enabled: set[str], installed=None) -> list[str]:
    """The apt packages the update's `install.sh` and `modules apply` would install that are not installed now."""
    installed = installed or pkg_installed
    wanted = list(BASE_PACKAGES)
    for module in sorted(enabled - {"spoolman"}):
        wanted += MODULE_PACKAGES.get(module, ())
        if module == "enterprise":
            wanted += pg_packages()
    return [n for n in dict.fromkeys(wanted) if not installed(n)]


def disk_needs(*, lib: Path, opt: Path, state: Path, db_bytes: int, release_dir: Path | None, packages: list[str],
               program: bool) -> list[tuple[str, Path, int]]:
    """(what, the folder whose filesystem holds it, bytes) for everything the whole update writes; the basis is the
    comment beside APT_PACKAGE_MIB. `program` False leaves out the program and the packages (they are in already)."""
    needs = [("the new inventory and the backup", Path(lib), 3 * db_bytes + tree_bytes(state))]
    if program:
        needs.append(("the program install", Path(opt), 3 * wheel_bytes(release_dir) + 2 * tree_bytes(Path(opt) / "venv")))
        needs.append(("the packages", Path(lib), tree_bytes(Path(lib) / "apt" / "lists")
                      + sum(APT_PACKAGE_MIB.get(re.sub(r"-\d+$", "", n), UNKNOWN_PACKAGE_MIB) for n in packages) * MIB))
    return needs


def _filesystem(path: Path) -> tuple[int, Path]:
    """(device id, the nearest folder that exists) of `path`."""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    return os.stat(p).st_dev, p


def disk_check(needs: list[tuple[str, Path, int]]) -> list[Refusal]:
    """One refusal per filesystem that cannot hold what the update writes there, plus DISK_MARGIN."""
    groups: dict[int, tuple[Path, list[str], int]] = {}
    for what, path, size in needs:
        dev, near = _filesystem(path)
        _, names, total = groups.get(dev, (near, [], 0))
        groups[dev] = (near, names + [what], total + size)
    out = []
    for near, names, total in groups.values():
        need = total + DISK_MARGIN
        free = shutil.disk_usage(near).free
        if free < need:
            out.append(Refusal("disk", f"There is not enough free space under {near}: {free // MIB} MiB free, about "
                               f"{-(-need // MIB)} MiB needed for {' and '.join(names)}. Free some space, then run the line again."))
    return out


def preflight(args, *, get=moonraker, sleep=time.sleep) -> list[Refusal]:
    """Every check of plan 2.7 step 1; the refusals, in order. Nothing is changed."""
    etc, state, opt, lib = (Path(getattr(args, k)) for k in ("etc", "state", "opt", "lib"))
    st = read_settings(etc)
    refusals = [] if args.after_install else check_version(st, opt)
    if refusals:
        return refusals
    if st is None or not st.names_spoolman():
        return [Refusal("settings", "This Hub's settings do not name Spoolman, so there is nothing to move. Run a normal update.")]
    choice = choose_source(st.url, st.modules, st.has_modules, has_marker(Path(args.source_marker_dir)))
    case = classify(st, Path(args.source_marker_dir))
    if "enterprise" in st.enabled():
        pw = Path(etc) / "backup_password"
        try:
            ok = bool(pw.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeDecodeError):
            ok = False
        if not ok:
            refusals.append(Refusal("enterprise", "Enterprise needs a backup password before the update: set one in the Hub's "
                                    "settings (sudo spoolwarden backup password), then run the line again."))
    src = Source(choice.url, args.trust_cert or "")
    db_bytes = 0
    if choice.kind == "none":
        refusals.append(Refusal("source", choice.why))
    elif case == "B" and urlsplit(choice.url).port == HUB_LISTENER_PORT and not _held_by_other(HUB_LISTENER_PORT):
        refusals.append(Refusal("source", f"No Spoolman answers on this computer's port {HUB_LISTENER_PORT} and the settings point "
                                "there. Start it, then run the line again."))
    else:
        info, bad = probe(src)
        refusals += bad
        if info is not None and case == "A":
            db_bytes, bad = managed_checks(Path(args.source_db or default_source_db()), src, sleep)
            refusals += bad
            try:  # the capture reads the managed Spoolman's pages through its port too, under the freeze
                read_snapshot(src)
            except READ_ERRORS as exc:
                why = _printable(exc, 120) if isinstance(exc, SourceAnswer) else type(exc).__name__
                refusals.append(Refusal("read", f"Spoolman at {src.url} could not be read in full ({why}). Nothing was changed."))
        elif info is not None:
            db_bytes, bad = compare_reads(src, anyway=bool(args.import_anyway), sleep=sleep)
            refusals += bad
    holds = case == "B" and urlsplit(choice.url).port == HUB_LISTENER_PORT  # a foreign Spoolman on the Hub's own 7912
    refusals += printer_checks(read_printers(state), case="B" if holds else case, repoint=bool(args.repoint_printers), get=get)
    if Path(lib).is_dir():
        program = not args.after_install
        release_dir = getattr(args, "release_dir", None)
        packages = missing_packages(st.enabled()) if program else []
        refusals += disk_check(disk_needs(lib=lib, opt=opt, state=state, db_bytes=db_bytes, release_dir=release_dir,
                                          packages=packages, program=program))
    return refusals


def unpack_check(tarball: Path, lib: Path) -> list[Refusal]:
    """The space the run's own unpacked copy of the kept release needs under `lib` (before it is unpacked)."""
    try:
        with tarfile.open(tarball) as tf:
            size = sum(m.size for m in tf)
    except (OSError, tarfile.TarError):
        return [Refusal("release", f"The kept copy of this release ({tarball}) cannot be read; run the update line again.")]
    return disk_check([("unpacking the release", Path(lib), size)])


def _held_by_other(port: int) -> bool:
    """True when something accepts connections on 127.0.0.1:port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------- the failure rule

def outcome(st: Settings | None, phase: int, rc: int, failing: str = "") -> tuple[bool, str]:
    """(finished, the last log line): decided from the settings on disk, never from the step reached. `phase` is the last
    step started (4 and above: the 0.8.0 program install was started). `failing` names the units that did not start (the program says which)."""
    if rc == 0:
        return True, f"{OK_PREFIX}. The Hub runs the built-in inventory now; the old Spoolman data was left in place. Nothing to run next."
    if st is not None and not st.names_spoolman():
        which = f" {failing} did not start." if failing else ""
        # a unit the run stopped and never started again says nothing in its own journal: only one that was tried is named
        tried = next((u.split(" ")[0] for u in failing.split(", ") if u and not u.endswith("(inactive)")), "")
        where = f"journalctl -u {tried}" if tried else (f"journalctl -u {MIGRATE_UNIT}" if failing else "journalctl -xe")
        # after the settings were saved there is no way back (owner decision): the data is whole, the switch is finished
        return False, (f"{FAIL_PREFIX}: the Hub's settings already use the built-in inventory, but the switch did not finish.{which} "
                       "Your data is intact and is not reverted; the old Spoolman data was left in place. "
                       f"Fix the cause ({where}), then run: {REPAIR_LINE}")
    if phase >= 4:
        return False, f"{FAIL_PREFIX}. {RECOVERY_LINE}"
    return False, (f"{FAIL_PREFIX}: nothing was changed; the Hub is on {FROM_VERSION} with Spoolman and its services were started "
                   f"again. Fix the cause above, then run again: {MIGRATE_LINE}")


# ---------------------------------------------------------------- command line

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="migrate_preflight")
    sub = ap.add_subparsers(dest="cmd", required=True)
    up = sub.add_parser("unpack")
    up.add_argument("--tarball", required=True)  # the kept release
    up.add_argument("--lib", required=True)  # the folder whose free space is checked
    for name in ("refuse", "check", "version", "outcome"):
        p = sub.add_parser(name)
        p.add_argument("--etc", required=True)  # the settings folder
        if name in ("check", "version"):
            p.add_argument("--opt", required=True)  # the program folder (its venv holds the version)
        if name == "check":
            p.add_argument("--state", required=True)  # the Hub's data folder
            p.add_argument("--lib", required=True)  # the folder whose free space is checked
            p.add_argument("--source-db", default="")  # the managed database file ('' = the Hub's own rule, default_source_db)
            p.add_argument("--source-marker-dir", default=DEFAULT_SOURCE_MARKER_DIR)
            p.add_argument("--import-anyway", action="store_true")
            p.add_argument("--repoint-printers", action="store_true")
            p.add_argument("--trust-cert", default="")
            p.add_argument("--release-dir", default=None)  # the unpacked release (its wheels size the program install)
            p.add_argument("--after-install", action="store_true")  # the 0.8 program is in: skip the version check
        if name == "outcome":
            p.add_argument("--phase", type=int, required=True)  # the last step the run started
            p.add_argument("--rc", type=int, required=True)  # the exit status of the run's steps
            p.add_argument("--failing", default="")  # the units that did not start, `unit (state)` comma separated
    args = ap.parse_args(argv)
    if args.cmd == "unpack":
        found = unpack_check(Path(args.tarball), Path(args.lib))
        for r in found:
            print(f"error: {r.message}", file=sys.stderr)
        return 1 if found else 0
    st = read_settings(Path(args.etc))
    if args.cmd == "refuse":
        if st is not None and st.names_spoolman():
            print(REFUSAL, file=sys.stderr)
            return 10
        return 0
    if args.cmd == "outcome":
        finished, line = outcome(st, args.phase, args.rc, args.failing)
        print(line)
        return 0 if finished else 1
    if args.cmd == "version":
        found = check_version(st, Path(args.opt))
    else:
        if args.trust_cert and not clean_fingerprint(args.trust_cert):
            print("error: --trust-cert takes the 64 hex digits of the certificate's SHA-256 fingerprint", file=sys.stderr)
            return 1
        found = preflight(args)
    for r in found:
        print(f"error: {r.message}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
