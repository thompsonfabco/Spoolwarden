"""Install, upgrade and remove the local label reader (the `local_intake` module) from its own signed releases.

The reader source is in services/vision, but its signed packages remain in the spoolwarden-vision release
repository. The Hub ships none of its code: this
file downloads a release, checks it the way the kit checks its own (`release.py`: ed25519 over SHA256SUMS, the key
pinned here), unpacks it and runs that release's installer. The release layout this file expects:

    SHA256SUMS, SHA256SUMS.sig                         every asset below, signed with the module's own key
    manifest.json                                      {"version", "api_version": "1.x", "kit_min": "X.Y.Z",
                                                        "tiers": {"cpu": {"assets": [...], "disk_mb", "minutes",
                                                                          "download_mb"?}, "gpu": {...}, ...}}
    spoolwarden-vision-<version>.tar.gz                 the code; top folder spoolwarden-vision-<version>/ with
                                                        install/spoolwarden-vision.sh
    the tier's model assets (named in the manifest)    put next to the code, given to the installer by --assets

The installer runs as `bash install/spoolwarden-vision.sh --tier T --port P --host 127.0.0.1 --user
spoolwarden-vision --prefix <PREFIX> --assets <dir>` (and `--uninstall --prefix <PREFIX>`); it owns its systemd unit,
is idempotent (an upgrade is the newer release's installer over the old one), and exits 0 only when /v1/health
answers. The kit then switches the module on, points `local_intake.url` at it and checks its health.

Kept, all under STORE (root's: the kit's service user cannot write there, so nothing it writes ever reaches a root
step): the release folder of the installed version and of the one before (for its --uninstall), the install record
`installed.json`, and `plan.json`, what the last `local-intake plan` found. The kit's server cannot reach GitHub (its
unit allows the LAN and Anthropic only), so the plan runs as a root job, like the updater's check, and the page reads
plan.json; the install job installs exactly the version that plan showed (`--planned`).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import time
from pathlib import Path, PurePosixPath
from typing import Callable

from . import config, datastore_mode, local_reader, output, release
from .envnames import env_for_old
from .profiles import statexml

# The module's release key: ed25519, the raw 32 bytes in base64, as release.PUBKEY: the module's own key pair (never
# the kit's), published by its builder in KIT-INTEGRATION-STATUS.md on 2026-11-12 with the repository name. Empty
# would mean no release can be verified, so nothing is installed.
MODULE_PUBKEY = "adkFwUZin7sdhZJ1fdr9sOn8BtFIFuiFHrm2d5O0TPU="
MODULE_REPO = "thompsonfabco/spoolwarden-vision"
NAME = "spoolwarden-vision"
LEGACY_NAME = "filament-kit-vision"
SERVICE = f"{NAME}.service"
LEGACY_SERVICE = f"{LEGACY_NAME}.service"
MANIFEST = "manifest.json"
STORE = Path("/opt/filament-kit/local-intake")
PREFIX = "/opt/spoolwarden-vision"
LEGACY_PREFIX = "/opt/filament-kit-vision"
SERVICE_USER = "spoolwarden-vision"
LEGACY_SERVICE_USER = "filament-kit-vision"
DEFAULT_PORT = 7915
MIN_VERSION = "0.2.1"
LIMIT_MANIFEST = 256 << 10
LIMIT_ASSET = 8 << 30            # a model file: the GPU adapter is large
HEALTH_WAIT = 120                # seconds after the installer (cpu/auto > 90s)
HEALTH_WAIT_GPU = 270            # seconds after the installer (gpu > 240s)
API_MAJOR = local_reader.API_MAJOR


class InstallError(Exception):
    """The release could not be found, checked or installed; the message says which and what to do."""


def settings(cfg: dict) -> dict:
    li = cfg.get("local_intake") if isinstance(cfg.get("local_intake"), dict) else {}
    u = cfg.get("updates") if isinstance(cfg.get("updates"), dict) else {}
    return {"repo": li.get("repo") or MODULE_REPO, "api": li.get("api") or release.API,
            "token_file": li.get("token_file") or u.get("token_file") or None,
            "pubkey": MODULE_PUBKEY}                    # never from config.json: only the key pinned in the code


def default_fetcher(cfg: dict) -> release.Fetcher:
    s = settings(cfg)
    return release.Fetcher(s["api"], release.read_token(s["token_file"]))


def store() -> Path:
    return Path(env_for_old("FK_LOCAL_INTAKE_STORE") or os.environ.get("FK_LOCAL_INTAKE_STORE") or STORE)


RECORD = "installed.json"
PLAN = "plan.json"
PLAN_TTL = 3600                  # an install job takes the last plan only while it is this fresh


def _valid_version(v) -> bool:
    try:
        release.parse_version(v if isinstance(v, str) else "")
        return True
    except release.ReleaseError:
        return False


def _to_xml(d: dict) -> dict:
    """The record as the XML codec takes it: its `version` is a release number (X.Y.Z), and the root's `version` is the
    file format, so the record's is kept as `release`."""
    return {("release" if k == "version" else k): v for k, v in d.items()}


def _from_xml(d: dict) -> dict:
    return {("version" if k == "release" else k): v for k, v in d.items()}


def _old_json(d: dict) -> bytes:
    """The record as v0.6.2 wrote it (installed.json, plan.json): indent 2, no newline, its own `version` key."""
    return json.dumps(_from_xml(d), indent=2).encode("utf-8")


def _sha_file(f: Path) -> Path:
    return f.with_name(f.name + ".sha256")


def _note_hash(f: Path, raw: bytes) -> None:
    """The hash of the JSON form as this code left it (what statexml.write records for its own writes)."""
    from .pairing import _write_atomic
    _write_atomic(_sha_file(f), (hashlib.sha256(raw).hexdigest() + "\n").encode("ascii"), 0o644, state_owned=False)


def _newer_json(f: Path, have: dict) -> dict | None:
    """The record an older release wrote to the JSON form after this code did (a rollback), or None. It wins once: the
    XML form is written from it (root's store; a reader with no write permission just returns it). The statexml rule,
    done here because the record's own `version` is the XML codec's `release`."""
    try:
        want = _sha_file(f).read_text(encoding="ascii").strip()
        raw = f.read_bytes()
    except (OSError, UnicodeDecodeError):
        return None
    if not want or hashlib.sha256(raw).hexdigest() == want:
        return None
    try:
        d = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    try:
        if not isinstance(d, dict):
            return None
        if d == have:
            _note_hash(f, raw)
            return None
        statexml.write(f, _to_xml(d), 0o644, state_owned=False, old_format=_old_json)      # XML, JSON again, its hash
    except (OSError, statexml.StateXmlError, TypeError, ValueError):
        pass                                # no write permission (the page's user) or an odd value: the data still wins
    return d if isinstance(d, dict) and d != have else None


def _load(name: str) -> dict | None:
    """The record `name` (given by its JSON name): its XML form when there is one (a JSON form that an older release
    changed after the last write wins once), else the JSON form, moved to XML on the way when this process may write the
    store (root); a reader with no write permission (the setup page runs as the service user) reads the old form,
    records nothing and raises nothing. None when neither form holds an object."""
    f = store() / name
    xp = statexml.xml_path(f)
    try:
        raw = xp.read_bytes()
    except OSError:
        raw = None
    else:
        try:
            d = _from_xml(statexml.loads(raw, statexml.tag_of(f)))
            statexml.clear_problem(xp)
            newer = _newer_json(f, d)
            return d if newer is None else newer
        except statexml.StateXmlError as e:
            statexml.note_problem(xp, str(e))
    try:
        have = f.read_bytes()
        d = json.loads(have.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    if raw is None:
        # root's store: not handed to the service user. The JSON form stays as it is; its hash is recorded
        statexml.migrate(f, _to_xml(d), 0o644, state_owned=False, old_format=_old_json)
        if xp.is_file() and not _sha_file(f).exists():
            try:
                _note_hash(f, have)
            except OSError:
                pass
    return d


def installed() -> dict | None:
    """{version, tier, port, at, previous} of the installed reader, or None (also for a record that is not one: a
    version that is not X.Y.Z, a tier that is not one of TIERS)."""
    d = _load(RECORD)
    if d is None or not _valid_version(d.get("version")) or d.get("tier") not in local_reader.TIERS:
        return None
    if d.get("previous") is not None and not _valid_version(d["previous"]):
        d["previous"] = None
    return d


def installed_identity(have: dict | None = None) -> tuple[str, str, str, str]:
    """Return `(name, prefix, service_user, unit)` for the active install (legacy or renamed)."""
    have = installed() if have is None else have
    if have:
        home = store().resolve()
        ver = have["version"]
        legacy_script = (home / ver / f"{LEGACY_NAME}-{ver}" / "install" / f"{LEGACY_NAME}.sh").resolve()
        new_script = (home / ver / f"{NAME}-{ver}" / "install" / f"{NAME}.sh").resolve()
        if legacy_script.is_relative_to(home) and legacy_script.is_file() and not new_script.is_file():
            return LEGACY_NAME, LEGACY_PREFIX, LEGACY_SERVICE_USER, LEGACY_SERVICE
    return NAME, PREFIX, SERVICE_USER, SERVICE


def _write_json(name: str, d: dict | None) -> None:
    f = store() / name
    if d is None:
        statexml.unlink(f)          # both forms
        return
    # XML, then the JSON form (indent 2 as v0.6.2 wrote it: the uninstaller script and `update --rollback` read it) and
    # its hash. The page reads it as the service user; only root writes the store.
    statexml.write(f, _to_xml(d), 0o644, state_owned=False, old_format=_old_json)


def _write_state(d: dict | None) -> None:
    _write_json(RECORD, d)


def save_plan(p: dict) -> None:
    """What a plan found, for the page (best effort: only root can write the store)."""
    try:
        _write_json(PLAN, {"at": time.time(), "plan": p, "text": plan_text(p)})
    except OSError:
        pass


def saved_plan(now: float | None = None) -> dict | None:
    """{at, plan, text, fresh} the last plan job saved, or None."""
    d = _load(PLAN)
    p = d.get("plan") if isinstance(d, dict) else None
    if not isinstance(p, dict) or not _valid_version(p.get("version")) or not isinstance(d.get("at"), (int, float)):
        return None
    now = time.time() if now is None else now
    return {"at": d["at"], "plan": p, "text": [str(t) for t in d.get("text") or []],
            "fresh": 0 <= now - d["at"] <= PLAN_TTL}


def reader_update_view() -> dict | None:
    """Installed Label Reader version and latest saved plan state for the Hub Updates tab, or None."""
    have = installed()
    if have is None:
        return None
    sp = saved_plan()
    p = sp["plan"] if sp else None
    return {
        "installed": have["version"],
        "tier": have.get("tier"),
        "latest": p.get("version") if p else None,
        "checked_at": sp["at"] if sp else None,
        "newer": bool(p and p.get("upgrade") and p.get("version")),
        "fresh": bool(sp and sp.get("fresh")),
        "downgrade": bool(p and p.get("downgrade")),
        "conflict": p.get("conflict") if p else None,
        "notes": (p.get("notes") or "") if p else "",
    }


def code_name(version: str) -> str:
    return f"{NAME}-{version}.tar.gz"


def _kit_version() -> tuple[int, int, int]:
    from . import __version__
    return release.parse_version(__version__.split("-")[0])


def _manifest(raw: bytes, version: str) -> dict:
    try:
        m = json.loads(raw)
    except ValueError:
        raise InstallError("the release's manifest.json is not JSON") from None
    if not isinstance(m, dict) or m.get("version") != version or not isinstance(m.get("tiers"), dict):
        raise InstallError("the release's manifest.json does not describe this release")
    if release.parse_version(version) < release.parse_version(MIN_VERSION):
        raise InstallError(f"reader release {version} is older than {MIN_VERSION}: use {MIN_VERSION} or later")
    major = local_reader._major(m.get("api_version"))
    if major != API_MAJOR:
        raise InstallError(f"this reader release speaks API {m.get('api_version')!r}; this kit speaks {API_MAJOR}.x: "
                           + ("update the kit first" if major and major > API_MAJOR else "use a newer reader release"))
    kit_min = m.get("kit_min")
    if kit_min is not None:
        try:
            need = release.parse_version(str(kit_min))
        except release.ReleaseError:
            raise InstallError(f"the release's kit_min {kit_min!r} is not a version") from None
        try:
            have = _kit_version()
        except release.ReleaseError:
            raise InstallError("the installed Spoolwarden version is not a release version") from None
        if have < need:
            raise InstallError(f"this reader release needs Spoolwarden {kit_min} or later: update the kit first")
    for t, d in m["tiers"].items():
        if not isinstance(d, dict) or not isinstance(d.get("assets"), list) or \
                not all(isinstance(a, str) and _plain_name(a) for a in d["assets"]):
            raise InstallError(f"the release's manifest.json has a bad entry for tier {t!r}")
    return m


def _plain_name(name: str) -> bool:
    return bool(name) and "/" not in name and "\\" not in name and not name.startswith(".") and len(name) < 200


def resolve_tier(tiers, tier: str) -> str:
    """The tier to install: the one asked for; "auto" on a release without an auto tier is its cpu tier (the
    module's own default), so the installer is never handed a tier its release does not describe."""
    if tier in tiers:
        return tier
    if tier == "auto" and "cpu" in tiers:
        return "cpu"
    raise InstallError(f"this release has no {tier} tier (it has: {', '.join(sorted(tiers))})")


def _tier_entry(m: dict, tier: str) -> dict:
    return m["tiers"][resolve_tier(m["tiers"], tier)]


def _mb(v) -> int | None:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def _sizes(d: dict) -> dict:
    """The three figures the owner is shown, as the manifest states them and nothing more. `required_mb`: the
    tier's `download_mb` (the signed assets). `optional`: its `fetched_at_install` text (what the installer fetches
    itself, e.g. the base model): the manifest gives it as prose, not as a number, so no figure is made up from it.
    `total_mb`: its `disk_mb`. `missing`: the manifest fields this tier lacks."""
    required, total = _mb(d.get("download_mb")), _mb(d.get("disk_mb"))
    stated = isinstance(d.get("fetched_at_install"), str)
    missing = [k for k, v in (("download_mb", required), ("disk_mb", total)) if v is None]
    if not stated:
        missing.append("fetched_at_install")
    return {"required_mb": required, "optional": str(d.get("fetched_at_install") or "")[:200] if stated else "",
            "optional_stated": stated, "total_mb": total, "missing": missing}


def _conflicting_server_install() -> str | None:
    """Return a description if standalone filament-vision-server is present, else None."""
    raw = (env_for_old("FK_VISION_SERVER_PATHS") or os.environ.get("FK_VISION_SERVER_PATHS") or "").strip()
    if raw:
        paths = [Path(p) for p in raw.split(os.pathsep) if p]
    else:
        paths = [Path("/etc/systemd/system/filament-vision-server.service"), Path("/opt/filament-vision-server")]
    for p in paths:
        if p.exists():
            return f"filament-vision-server is installed at {p}"
    return None


def plan(cfg: dict, *, tier: str | None = None, version: str | None = None,
         fetcher: release.Fetcher | None = None) -> dict:
    """What an install would do, before anything is downloaded beyond the signed list and the manifest: the
    version, the installed one, and per tier the download, disk and time the release states. Raises InstallError."""
    fetcher = fetcher or default_fetcher(cfg)
    s = settings(cfg)
    rel, table, sums, sig = _signed(fetcher, s, version)
    m = _manifest(_get_listed(fetcher, rel, table, MANIFEST, LIMIT_MANIFEST), rel["version"])
    tiers, sizes = {}, {}
    for t, d in sorted(m["tiers"].items()):
        sizes[t] = _sizes(d)
        tiers[t] = {"download_mb": _mb(d.get("download_mb")), "disk_mb": _mb(d.get("disk_mb")),
                    "minutes": _mb(d.get("minutes")), "assets": list(d["assets"]),
                    "fetched_at_install": str(d.get("fetched_at_install") or "")[:200]}
    asked = tier or local_reader.settings(cfg)["tier"]
    try:
        tier = resolve_tier(tiers, asked)
    except InstallError:
        tier = asked                    # plan_text says the release has no such tier
    have = installed()
    newer = bool(have) and release.parse_version(rel["version"]) > release.parse_version(have["version"])
    older = bool(have) and release.parse_version(rel["version"]) < release.parse_version(have["version"])
    return {"version": rel["version"], "installed": have["version"] if have else None,
            "installed_tier": have.get("tier") if have else None, "tier": tier, "asked_tier": asked, "tiers": tiers, "sizes": sizes,
            "upgrade": newer, "downgrade": older,
            "same": bool(have) and have["version"] == rel["version"] and have.get("tier") == tier,
            "conflict": _conflicting_server_install(),
            "notes": rel.get("notes", "")[:2000]}


def plan_text(p: dict) -> list[str]:
    """The lines the CLI and the page show before the owner confirms."""
    lines = []
    if p.get("conflict"):
        lines.append(f"Blocked: {p['conflict']}. Remove filament-vision-server first; this installer will not remove it.")
    if p["installed"]:
        lines.append(f"Installed: version {p['installed']} ({p['installed_tier'] or '?'} tier).")
    t = p["tiers"].get(p["tier"])
    if t is None:
        return lines + [f"Release {p['version']} has no {p['tier']} tier (it has: {', '.join(p['tiers'])})."]
    what = ("Upgrade to" if p["upgrade"] else "Go back (downgrade) to" if p.get("downgrade")
            else "Reinstall" if p["same"] else "Install")
    head = f"{what} the local label reader {p['version']}, {p['tier']} tier"
    lines.append(head + (f", about {t['minutes']} min." if t["minutes"] is not None else "."))
    if p.get("asked_tier") and p["asked_tier"] != p["tier"]:
        lines.append(f"This release has no {p['asked_tier']} tier: its {p['tier']} tier is used.")
    if p.get("downgrade"):
        lines.append(f"That is older than the installed {p['installed']}: it is installed only when that version is "
                     "asked for by name (spoolwarden local-intake install --version " + p["version"]
                     + ").")
    lines += size_lines(p, p["tier"])
    others = [f"{k}: {v['download_mb'] or '?'} MB download, {v['disk_mb'] or '?'} MB disk"
              for k, v in p["tiers"].items() if k != p["tier"]]
    if others:
        lines.append("Other tiers: " + "; ".join(others) + ".")
    return lines


def size_lines(p: dict, tier: str) -> list[str]:
    """Mandatory download, optional download for the tier, then total disk: the one function behind the CLI and the
    page (both show plan_text). A field the manifest lacks is named, never filled in with a guess."""
    z = (p.get("sizes") or {}).get(tier) or _sizes({**p["tiers"][tier], "fetched_at_install": p["tiers"][tier].get("fetched_at_install") or None})
    # (a plan saved before `sizes` existed: an empty text there may be a missing field)
    out = [f"Download now: {z['required_mb']} MB (required)." if z["required_mb"] is not None
           else "Download now: not stated by this release (missing: download_mb)."]
    if not z["optional_stated"]:
        out.append(f"Also downloaded for the {tier} tier: not stated by this release (missing: fetched_at_install).")
    elif z["optional"]:
        out.append(f"Also downloaded for the {tier} tier (optional): {z['optional']}. The release gives no size in MB "
                   "for it, so it is not added to the figures here.")
    else:
        out.append(f"Also downloaded for the {tier} tier (optional): nothing.")
    out.append(f"Disk used in total: {z['total_mb']} MB." if z["total_mb"] is not None
               else "Disk used in total: not stated by this release (missing: disk_mb).")
    return out


def _signed(fetcher: release.Fetcher, s: dict, version: str | None):
    if not s["pubkey"]:
        raise InstallError("this kit has no release key for the local reader yet (it comes with the reader's first "
                           "signed release): nothing can be installed")
    try:
        release.public_key(s["pubkey"])
        rel = fetcher.release(s["repo"], version)
        if code_name(rel["version"]) not in rel["assets"] and f"{LEGACY_NAME}-{rel['version']}.tar.gz" in rel["assets"]:
            raise InstallError(f"reader release {rel['version']} uses the old {LEGACY_NAME} layout and cannot be "
                               f"installed by name: use 0.2.2 or later")
        for need in (release.SUMS, release.SIG, MANIFEST, code_name(rel["version"])):
            if need not in rel["assets"]:
                raise InstallError(f"reader release {rel['version']} has no {need}")
        sums = fetcher.get(rel["assets"][release.SUMS], release.LIMIT_SUMS)
        sig = fetcher.get(rel["assets"][release.SIG], release.LIMIT_SIG)
        table = release.verify_sums(sums, sig, s["pubkey"])
    except release.ReleaseError as e:
        raise InstallError(str(e).replace("Spoolwarden release", "reader release")) from None
    return rel, table, sums, sig


def _get_listed(fetcher, rel: dict, table: dict, name: str, limit: int) -> bytes:
    import hashlib
    if name not in table:
        raise InstallError(f"the signed {release.SUMS} does not list {name}")
    try:
        data = fetcher.get(rel["assets"][name], limit)
    except release.ReleaseError as e:
        raise InstallError(str(e)) from None
    if hashlib.sha256(data).hexdigest() != table[name]:
        raise InstallError(f"{name} does not match its hash in the signed {release.SUMS}: nothing was installed")
    return data


def _save_listed(fetcher, rel: dict, table: dict, name: str, dest: Path) -> None:
    if name not in table:
        raise InstallError(f"the signed {release.SUMS} does not list {name}")
    if name not in rel["assets"]:
        raise InstallError(f"reader release {rel['version']} has no {name}")
    try:
        fetcher.save(rel["assets"][name], dest / name, LIMIT_ASSET)
        release.check_hash(dest / name, table)
    except release.ReleaseError as e:
        (dest / name).unlink(missing_ok=True)
        raise InstallError(str(e)) from None


def _extract_code(tarball: Path, version: str, dest: Path) -> Path:
    """Unpack the verified code tarball: plain files and folders under spoolwarden-vision-<version>/ only."""
    top = f"{NAME}-{version}"
    with tarfile.open(tarball, "r:gz") as tf:
        members = tf.getmembers()
        for mbr in members:
            p = PurePosixPath(mbr.name)
            if (p.is_absolute() or ".." in p.parts or not p.parts or p.parts[0] != top or mbr.issym()
                    or mbr.islnk() or not (mbr.isfile() or mbr.isdir())):
                raise InstallError(f"the reader's tarball holds an unexpected entry {mbr.name!r}; nothing was installed")
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, members=members, filter="data")
        else:
            tf.extractall(dest, members=members)
    root = dest / top
    if not (root / "install" / f"{NAME}.sh").is_file():
        raise InstallError(f"the reader's tarball has no {top}/install/{NAME}.sh")
    return root


IDLE_LIMIT = 15 * 60          # the installer printed nothing for this long: it is stuck (a download or a wait hung)
TOTAL_LIMIT = 4 * 60 * 60     # a GPU tier downloads gigabytes; past this the run is stopped all the same
TIMED_OUT = 124               # the exit code of a stopped run (as timeout(1) gives)


def default_run(cmd: list[str], log: Callable[[str], None], *, idle: float = IDLE_LIMIT,
                total: float = TOTAL_LIMIT) -> int:
    """Run the installer with its output going to `log`, line by line (the page's job log, the terminal). A run that
    prints nothing for `idle` seconds, or runs longer than `total`, is stopped with its whole process group (the
    installer's own children, such as a hung curl, go with it) and gives TIMED_OUT, so a job never waits forever."""
    import queue
    import signal
    import threading

    posix = os.name == "posix"
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         errors="replace", start_new_session=posix)
    assert p.stdout is not None
    lines: queue.Queue = queue.Queue()

    def pump():
        for line in p.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    start = last = time.monotonic()
    while True:
        now = time.monotonic()
        wait = max(0.0, min(idle - (now - last), total - (now - start)))
        try:
            line = lines.get(timeout=wait if wait > 0 else 0.001)
        except queue.Empty:
            line = ""
        now = time.monotonic()
        if line is None:
            return p.wait()
        if line:
            log(line.rstrip("\n"))
            last = now
            continue
        if now - last >= idle or now - start >= total:
            why = (f"printed nothing for {int(idle // 60)} minutes" if now - last >= idle else
                   f"ran longer than {int(total // 60)} minutes")
            log(f"error: the reader's installer {why}; the kit stopped it")
            try:
                if posix:
                    os.killpg(p.pid, signal.SIGTERM)
                else:
                    p.terminate()
                p.wait(timeout=20)
            except Exception:  # noqa: BLE001 - it did not go: make sure
                try:
                    if posix:
                        os.killpg(p.pid, signal.SIGKILL)
                    else:
                        p.kill()
                except Exception:  # noqa: BLE001
                    pass
                p.wait()
            return TIMED_OUT


def _port(cfg: dict) -> int:
    from urllib.parse import urlparse
    u = urlparse(local_reader.settings(cfg)["url"])
    if u.hostname in ("127.0.0.1", "localhost", "::1") and u.port:
        return u.port
    return DEFAULT_PORT


def _guard_reader_token() -> None:
    datastore_mode.guard_store("S09", config.paths().etc / local_reader.TOKEN_FILE)


def install(cfg: dict, *, tier: str | None = None, version: str | None = None,
            fetcher: release.Fetcher | None = None, run: Callable[..., int] | None = None,
            say: Callable[[str], None] = print, allow_downgrade: bool = False) -> dict:
    """Download, verify, unpack and install the reader on this machine; returns the new installed record. The
    caller switches the module on and applies (cli.cmd_local_intake_install). Raises InstallError; on a failure
    before the installer ran nothing on the machine changed."""
    conflict = _conflicting_server_install()
    if conflict:
        raise InstallError(f"cannot install Spoolwarden Vision while {conflict}: remove filament-vision-server first")
    _guard_reader_token()
    fetcher = fetcher or default_fetcher(cfg)
    run = run or default_run
    s = settings(cfg)
    tier = tier or local_reader.settings(cfg)["tier"]
    if tier not in local_reader.TIERS:
        raise InstallError(f"tier must be one of {', '.join(local_reader.TIERS)}")
    rel, table, sums, sig = _signed(fetcher, s, version)
    ver = rel["version"]
    have = installed()
    # checked against what is installed now, not when a plan was made; only an owner who named the version at the
    # terminal (`--version`) may go back
    if have and not allow_downgrade and release.parse_version(ver) < release.parse_version(have["version"]):
        raise InstallError(f"release {ver} is older than the installed {have['version']}: nothing was installed "
                           f"(to go back, name it: spoolwarden local-intake install --version {ver})")
    m = _manifest(_get_listed(fetcher, rel, table, MANIFEST, LIMIT_MANIFEST), ver)
    tier = resolve_tier(m["tiers"], tier)
    entry = m["tiers"][tier]
    _guard_reader_token()
    home = store()
    work = home / f".{ver}.partial"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        assets = work / "assets"
        assets.mkdir()
        say(f"Downloading the local label reader {ver} ({tier} tier) and checking each file against the signed list...")
        _save_listed(fetcher, rel, table, code_name(ver), work)
        for name in entry["assets"]:
            if name != code_name(ver):
                _save_listed(fetcher, rel, table, name, assets)
        root = _extract_code(work / code_name(ver), ver, work)
        (work / release.SUMS).write_bytes(sums)
        (work / release.SIG).write_bytes(sig)
        (work / MANIFEST).write_text(json.dumps(m), encoding="utf-8")
        _guard_reader_token()  # Recheck after the download before replacing an existing installation.
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    final = home / ver
    shutil.rmtree(final, ignore_errors=True)
    os.replace(work, final)
    root = final / root.name
    if have:
        legacy_script = (home / have["version"] / f"{LEGACY_NAME}-{have['version']}" / "install" / f"{LEGACY_NAME}.sh").resolve()
        if legacy_script.is_relative_to(home.resolve()) and legacy_script.is_file():
            say("Removing previous filament-kit-vision service before installing Spoolwarden Vision (preserving state)...")
            _guard_reader_token()
            rc_old = run(["bash", str(legacy_script), "--uninstall", "--prefix", LEGACY_PREFIX], say)
            if rc_old != 0:
                raise InstallError(f"the previous reader's uninstaller failed (exit {rc_old}); its output is above. "
                                   "The kit's settings were not changed")
    port = _port(cfg)
    cmd = ["bash", str(root / "install" / f"{NAME}.sh"), "--tier", tier, "--port", str(port), "--host", "127.0.0.1",
           "--user", SERVICE_USER, "--prefix", PREFIX, "--assets", str(final / "assets")]
    say("Running the reader's own installer (this can take a while)...")
    _guard_reader_token()
    rc = run(cmd, say)
    if rc == TIMED_OUT:
        raise InstallError("the reader's installer stopped answering and the kit stopped it; its output is above. The "
                           "kit's settings were not changed")
    if rc != 0:
        raise InstallError(f"the reader's installer failed (exit {rc}); its output is above. The kit's settings were "
                           "not changed")
    _sync_reader_token()
    before = have
    rec = {"version": ver, "tier": tier, "port": port, "at": int(time.time()),
           "previous": before["version"] if before and before["version"] != ver else
           (before or {}).get("previous")}
    _write_state(rec)
    _prune(keep={ver, rec.get("previous"), RECORD, PLAN})
    return rec


def _read_reader_config(path: Path) -> bytes | None:
    """The reader's service_config.xml, read by root from the reader user's folder: opened without following a
    symlink and only when it is a regular file (a small one), else None."""
    import stat
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
            return None
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read(65537)
    except OSError:
        return None
    finally:
        os.close(fd)


def _sync_reader_token() -> None:
    """Save the installed reader's bearer token into `<etc>/local_intake_token` so health/read calls authenticate.
    A token that cannot be saved ends in an InstallError that says what to do; the kit's settings stay unchanged."""
    from defusedxml import DefusedXmlException, ElementTree as ET
    state_dir = Path(env_for_old("FK_LOCAL_INTAKE_STATE_DIR") or os.environ.get("FK_LOCAL_INTAKE_STATE_DIR") or f"/var/lib/{NAME}")
    _guard_reader_token()
    raw = _read_reader_config(state_dir / "service_config.xml")
    if raw is None:
        return
    try:
        root = ET.fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True)
        token = (root.attrib.get("token") or "").strip()
    except (ET.ParseError, DefusedXmlException):
        return
    if not token:
        return
    try:
        local_reader.write_token(token)
    except (ValueError, OSError) as e:
        why = "it is not a usable token" if isinstance(e, ValueError) else f"{e.__class__.__name__}: {e.strerror or e}"
        raise InstallError("the reader is installed, but the kit could not save its token "
                           f"({why}). The kit's settings were not changed. Set the token on the setup page "
                           "(Settings, Local label reader) or with sudo spoolwarden local-intake token") from e


def _prune(keep: set) -> None:
    home = store()
    if not home.is_dir():
        return
    for d in home.iterdir():
        if d.is_dir() and d.name not in keep:      # files (the record, the plan) are never pruned
            shutil.rmtree(d, ignore_errors=True)


def wait_healthy(cfg: dict, seconds: float | None = None, sleep: Callable[[float], None] = time.sleep) -> dict:
    """The reader's health, asked until usable, refused by the datastore or out of time."""
    if seconds is None:
        seconds = HEALTH_WAIT_GPU if local_reader.settings(cfg)["tier"] == "gpu" else HEALTH_WAIT
    end = time.monotonic() + seconds
    while True:
        h = local_reader.health(cfg)
        if h["ok"] or h.get("code") == datastore_mode.REFUSAL_CODE or time.monotonic() >= end:
            return h
        sleep(3)


def remove(*, run: Callable[..., int] | None = None, say: Callable[[str], None] = print) -> bool:
    """Run the installed release's installer with --uninstall and forget the release folders. True when something
    was installed. The caller switches the module off and applies."""
    run = run or default_run
    have = installed()                  # root's file, its version checked as X.Y.Z (installed())
    if have is None:
        return False
    home = store().resolve()
    ver = have["version"]
    candidates = [
        ((home / ver / f"{NAME}-{ver}" / "install" / f"{NAME}.sh").resolve(), PREFIX),
        ((home / ver / f"{LEGACY_NAME}-{ver}" / "install" / f"{LEGACY_NAME}.sh").resolve(), LEGACY_PREFIX),
    ]
    script, prefix = next(((s, p) for s, p in candidates if s.is_relative_to(home) and s.is_file()), (None, PREFIX))
    if script is None:
        raise InstallError(f"the installed release's uninstaller is not in {home}; remove the reader by hand: "
                           f"{NAME}'s own uninstaller, then delete {home / RECORD}")
    say("Running the reader's own uninstaller...")
    rc = run(["bash", str(script), "--uninstall", "--prefix", prefix], say)   # the prefix is fixed, never read
    if rc != 0:
        raise InstallError(f"the reader's uninstaller failed (exit {rc}); its output is above. Nothing was changed")
    _write_state(None)
    shutil.rmtree(store(), ignore_errors=True)
    return True
