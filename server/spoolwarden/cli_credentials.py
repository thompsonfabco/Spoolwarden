"""Give a command line run as the service user the keys the Hub's own unit gets (ENTERPRISE_PG, or LEGACY_SPLIT before the move).

The Hub's master key and its database certificates or password files are root's; systemd hands them to the unit
(`LoadCredential=`, `LoadCredentialEncrypted=`). `sudo spoolwarden` runs most commands as the same account outside
that unit, so install/spoolwarden-cli.sh starts them through this module, as root:

    python -I -m spoolwarden.cli_credentials <user> -- <command ...>

The list is read from the unit itself (`systemctl cat`, drop-ins included), so there is no second list to keep. The
process takes a mount namespace of its own, the files are written to a memory file system that only this namespace
sees, readable by <user> alone, and the command
takes this process's place. A file that is not there does not stop the command: it is named on stderr with its fix,
and the command gets the others. The kernel removes the file system when the last process in the namespace ends, however it
ends, so nothing is left to clean up and nothing about the command's terminal, environment or exit status changes."""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path

from defusedxml import ElementTree as DET

from . import config, hostlayout

RUN_DIR = Path("/run/spoolwarden-cli")      # the mount point; empty in every namespace but a command's own
UNIT_RUN_DIR = Path("/run/credentials")     # where systemd keeps what each running unit was given
STALE_ENV = "SPOOLWARDEN_STALE_UNITS"       # the units `stale_units` named, for a command that is not root's
_DB_SUFFIXES = (".pass", ".crt", ".key")    # a unit's database credentials, by the end of their names
_MS_NOSUID, _MS_NODEV, _MS_NOEXEC = 2, 4, 8     # mount(2) flags of the credential file system
_MS_REC, _MS_PRIVATE = 0x4000, 0x40000      # mount(2) flags that keep this namespace's mounts to itself
_MASTER_KEY = "enterprise_master_key"       # secrets_store.CREDENTIAL_NAME, not imported: it loads the cryptography
_MODE_ENV = "SPOOLWARDEN_KEY_MODE"          # secrets_store.MODE_ENV, not imported for the same reason
FILE_MISSING_ENV = "SPOOLWARDEN_DB_FILE_MISSING"   # set when a database file the unit is given is not there
_APPLY = "sudo spoolwarden modules apply"   # the fix when the unit is behind the Hub's settings
_LOADS = {"LoadCredential": False, "LoadCredentialEncrypted": True}     # directive -> the source is encrypted


class Refused(Exception):
    """The command cannot be given a key: what is wrong, and the one thing to do."""

    def __init__(self, what: str, fix: str):
        super().__init__(what)
        self.what, self.fix = what, fix     # the two printed sentences


def _key_file() -> Path:
    return config.paths().etc / "enterprise" / "master.key"


def _sign_in() -> str:
    """How database.xml says the Hub signs in to its database: "cert", "password" or "" when it does not say."""
    try:
        server = DET.parse(config.paths().etc / "enterprise" / "database.xml").getroot().find(".//server")
    except (OSError, ValueError, SyntaxError):
        return ""
    auth = "" if server is None else (server.get("auth") or "").strip().lower()
    return "cert" if auth == "cert" else "password" if auth.startswith("scram") else ""


def _refused_key(name: str, what: str, path: str = "") -> Refused:
    """The refusal of the file `name` with what helps: the key imported, the file put back, or the units written again
    when the Hub's settings no longer want that file."""
    if name == _MASTER_KEY:
        if _key_file().is_file() and Path(path) != _key_file():      # the key is kept as a file; the unit is behind
            return Refused(what, _APPLY)
        return Refused(what, "sudo spoolwarden enterprise key-import FILE (the file `enterprise key-export` wrote); if that key "
                             "is lost for good: sudo spoolwarden enterprise key-start-anew (what is sealed with it then "
                             "has to be entered again)")
    wanted = {"cert": (".crt", ".key"), "password": (".pass",)}.get(_sign_in())
    if wanted and name.startswith("db_") and not name.endswith(wanted):
        return Refused(what, _APPLY)
    return Refused(what, "put a good copy of the file back at that path, readable by root only, then run the command "
                         "again")


def parse_unit(text: str) -> tuple[dict[str, tuple[str, bool]], dict[str, str], list[Refused]]:
    """What `systemctl cat` says the unit is given: {name: (source path, encrypted)}, the {name: value} defaults of
    `SetCredential=`, and one refusal, naming its file, for each other line that hands over a credential. A later line
    of a name wins and an empty assignment clears the list, as systemd reads them."""
    loads: dict[str, tuple[str, bool]] = {}
    defaults: dict[str, str] = {}
    unknown: list[Refused] = []
    source = hostlayout.HUB_UNIT        # the file the lines are from, by the headers `systemctl cat` writes
    for line in text.splitlines():
        if line.startswith("# /"):
            source = line[2:].strip()
        key, eq, value = line.strip().partition("=")
        key, value = key.strip(), value.strip()
        # Condition...= and Assert...= only ask whether a credential is there; they hand nothing over
        if not eq or key.startswith(("#", ";", "Condition", "Assert")) or "Credential" not in key:
            continue
        name, colon, rest = value.partition(":")
        named = bool(colon) and name not in ("", ".", "..") and "/" not in name and not value.endswith("\\")
        if key in _LOADS and not value:
            loads.clear()
        elif key == "SetCredential" and not value:
            defaults.clear()
        elif named and key in _LOADS and rest.startswith("/"):
            loads[name] = (rest, _LOADS[key])
        elif named and key == "SetCredential":
            defaults[name] = rest
        else:       # a Set...= line holds the value itself: only its name is shown
            shown = f"{name}:..." if key.startswith("Set") and colon else "..." if key.startswith("Set") else value
            unknown.append(Refused(
                f"{source} gives the Hub a credential in a way this command does not know: {key}={shown}",
                f"correct or remove that line in {source}, then run: sudo systemctl daemon-reload"))
    return loads, defaults, unknown


def unit_text(unit: str = hostlayout.HUB_UNIT) -> str:
    """The Hub's unit (or `unit`) with its drop-ins, as systemd has it on disk."""
    try:
        done = subprocess.run(["systemctl", "cat", "--no-pager", unit], capture_output=True, text=True, timeout=30,
                              check=True, env={**os.environ, "SYSTEMD_COLORS": "0"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused(f"the Hub's unit {unit} cannot be read, so this command cannot be given the Hub's keys",
                      "sudo spoolwarden modules apply") from exc
    return done.stdout


def _decrypt(name: str, path: str) -> bytes:
    try:
        return subprocess.run(["systemd-creds", "decrypt", f"--name={name}", path, "-"], capture_output=True,
                              timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        said = (getattr(exc, "stderr", b"") or b"").decode("utf-8", "replace").strip().splitlines()
        reason = said[-1] if said else type(exc).__name__
        raise _refused_key(name, f"a key the Hub is given does not decrypt: {path} ({reason})", path) from exc


def read_credentials(text: str) -> tuple[dict[str, bytes], list[Refused]]:
    """{name: content} of every credential the unit text hands over that can be read, read as root before anything is
    mounted, and a refusal for each one that cannot be given."""
    loads, defaults, problems = parse_unit(text)
    out = {name: value.encode("utf-8") for name, value in defaults.items()}
    for name, (path, encrypted) in loads.items():
        what = "the Hub's encryption key" if name == _MASTER_KEY else "a key the Hub is given"
        try:
            if not os.path.exists(path):
                if name not in defaults:
                    problems.append(_refused_key(name, f"{what} is not there: {path}", path))
                continue
            out[name] = _decrypt(name, path) if encrypted else Path(path).read_bytes()
        except OSError as exc:
            problems.append(_refused_key(name, f"a key the Hub is given cannot be read: {path} ({exc.strerror})", path))
        except Refused as exc:
            problems.append(exc)
    return out, problems


def stale_units() -> list[str]:
    """The units still running with a database password, certificate or key that is no longer the one in its file: a
    unit reads them when it starts. Root's to ask; a unit that is not running, or cannot be read, is passed over."""
    found = []
    for unit in (hostlayout.HUB_UNIT, hostlayout.WEB_UNIT,
                 hostlayout.INVENTORY_UNIT, hostlayout.MOONRAKER_INVENTORY_UNIT):
        try:
            files, _problems = read_credentials(unit_text(unit))
            for name, content in files.items():
                held = UNIT_RUN_DIR / unit / name
                if name.endswith(_DB_SUFFIXES) and held.is_file() and held.read_bytes() != content:
                    found.append(unit)
                    break
        except (OSError, Refused):
            continue
    return found


def warn(problems: list[Refused]) -> None:
    """On stderr, once: what the command is not given, each group of them with the one thing that helps."""
    for fix in dict.fromkeys(p.fix for p in problems):
        for problem in (p for p in problems if p.fix == fix):
            print(f"Warning: {problem.what}.", file=sys.stderr)
        print(f"Fix: {fix}", file=sys.stderr)


def mount_credentials(files: dict[str, bytes], uid: int, gid: int) -> Path:
    """The files on a ramfs (never swapped) over RUN_DIR, owned by uid, in this process's own mount namespace."""
    try:
        RUN_DIR.mkdir(mode=0o755, exist_ok=True)
        libc = ctypes.CDLL(None, use_errno=True)
        os.unshare(os.CLONE_NEWNS)      # nothing is mounted unless this worked: a failure raises
        if (libc.mount(b"none", b"/", None, _MS_REC | _MS_PRIVATE, None)
                or libc.mount(b"ramfs", os.fsencode(RUN_DIR), b"ramfs", _MS_NOSUID | _MS_NODEV | _MS_NOEXEC,
                              b"mode=0700")):
            raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
        for name, content in files.items():
            fd = os.open(RUN_DIR / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), 0o400)
                os.fchown(handle.fileno(), uid, gid)
                handle.write(content)
        os.chown(RUN_DIR, uid, gid)
        os.chmod(RUN_DIR, 0o500)
    except OSError as exc:
        raise Refused(f"the Hub's keys could not be set up for this command ({exc.strerror or exc})",
                      "run it on the Hub's own system, not in a container that may not mount") from exc
    return RUN_DIR


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    user, command = argv[0], argv[argv.index("--") + 1:]
    env = dict(os.environ)
    env.pop("CREDENTIALS_DIRECTORY", None)      # the caller's own, if any, is not the Hub's
    env.pop(STALE_ENV, None)                    # only this command's own finding is passed on
    stale = stale_units() if "status" in command else []      # root's to see; the command runs as the service account
    if stale:
        env[STALE_ENV] = " ".join(stale)
    try:
        text = unit_text()
        files, problems = read_credentials(text)
        warn(problems)
        # a master key the unit would get as a credential and this command does not: it must not look for a key file
        if _MASTER_KEY not in files and parse_unit(text)[0].get(_MASTER_KEY, ("", False))[1] \
                and not _key_file().is_file():
            env[_MODE_ENV] = "credential"
        env.pop(FILE_MISSING_ENV, None)
        wanted = {"cert": (".crt", ".key"), "password": (".pass",)}.get(_sign_in(), "")
        if any(name.startswith("db_") and name.endswith(wanted) and name not in files
               for name in parse_unit(text)[0]):
            env[FILE_MISSING_ENV] = "1"
        if files:
            import pwd    # Linux only; here so that the module can be imported on Windows (the tests of it)
            account = pwd.getpwnam(user)
            env["CREDENTIALS_DIRECTORY"] = str(mount_credentials(files, account.pw_uid, account.pw_gid))
    except Refused as exc:
        if "--json" in command:
            print(json.dumps({"ok": False, "error": exc.what, "fix": exc.fix}))
        print(f"Error: {exc.what}.\nFix: {exc.fix}", file=sys.stderr)
        return 1
    os.execvpe(command[0], command, env)


if __name__ == "__main__":
    raise SystemExit(main())
