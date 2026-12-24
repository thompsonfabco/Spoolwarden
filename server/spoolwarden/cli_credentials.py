"""Give a command line run as the service user the keys the Hub's own unit gets (ENTERPRISE_PG).

The Hub's master key and its database certificates or password files are root's; systemd hands them to the unit
(`LoadCredential=`, `LoadCredentialEncrypted=`). `sudo spoolwarden` runs most commands as the same account outside
that unit, so install/spoolwarden-cli.sh starts them through this module, as root:

    python -I -m spoolwarden.cli_credentials <user> -- <command ...>

The list is read from the unit itself (`systemctl cat`, drop-ins included), so there is no second list to keep. The
process takes a mount namespace of its own, the files are written to a memory file system that only this namespace
sees, readable by <user> alone, and the command
takes this process's place. The kernel removes the file system when the last process in the namespace ends, however it
ends, so nothing is left to clean up and nothing about the command's terminal, environment or exit status changes."""
from __future__ import annotations

import ctypes
import json
import os
import pwd
import subprocess
import sys
from pathlib import Path

from . import hostlayout

RUN_DIR = Path("/run/spoolwarden-cli")      # the mount point; empty in every namespace but a command's own
_MS_NOSUID, _MS_NODEV, _MS_NOEXEC = 2, 4, 8     # mount(2) flags of the credential file system
_MS_REC, _MS_PRIVATE = 0x4000, 0x40000      # mount(2) flags that keep this namespace's mounts to itself
_MASTER_KEY = "enterprise_master_key"       # secrets_store.CREDENTIAL_NAME, not imported: it loads the cryptography
_LOADS = {"LoadCredential": False, "LoadCredentialEncrypted": True}     # directive -> the source is encrypted


class Refused(Exception):
    """The command cannot be given a key: what is wrong, and the one thing to do."""

    def __init__(self, what: str, fix: str):
        super().__init__(what)
        self.what, self.fix = what, fix     # the two printed sentences


def _refused_key(name: str, what: str) -> Refused:
    if name == _MASTER_KEY:
        return Refused(what, "sudo spoolwarden enterprise key-import FILE (the file `enterprise key-export` wrote)")
    return Refused(what, "put a good copy of the file back at that path, readable by root only, then run the command again")


def parse_unit(text: str) -> tuple[dict[str, tuple[str, bool]], dict[str, str]]:
    """What `systemctl cat` says the unit is given: {name: (source path, encrypted)} and the {name: value} defaults of
    `SetCredential=`. A later line of a name wins and an empty assignment clears the list, as systemd reads them.
    Refused for any other directive that hands over a credential, so none is left out without a word."""
    loads: dict[str, tuple[str, bool]] = {}
    defaults: dict[str, str] = {}
    for line in text.splitlines():
        key, eq, value = line.strip().partition("=")
        key, value = key.strip(), value.strip()
        if not eq or key.startswith(("#", ";")) or "Credential" not in key:
            continue
        name, colon, rest = value.partition(":")
        if key in _LOADS and not value:
            loads.clear()
        elif key == "SetCredential" and not value:
            defaults.clear()
        elif colon and name not in ("", ".", "..") and "/" not in name and key in _LOADS and rest.startswith("/"):
            loads[name] = (rest, _LOADS[key])
        elif colon and name not in ("", ".", "..") and "/" not in name and key == "SetCredential":
            defaults[name] = rest
        else:
            raise Refused(f"{hostlayout.HUB_UNIT} is given a credential in a way this command does not know: {key}={value}",
                          "sudo spoolwarden modules apply")
    return loads, defaults


def unit_text() -> str:
    """The Hub's unit with its drop-ins, as systemd has it on disk."""
    unit = hostlayout.HUB_UNIT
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
        raise _refused_key(name, f"a key the Hub is given does not decrypt: {path} ({reason})") from exc


def read_credentials(text: str) -> dict[str, bytes]:
    """{name: content} of every credential the unit text hands over, read as root before anything is mounted."""
    loads, defaults = parse_unit(text)
    out = {name: value.encode("utf-8") for name, value in defaults.items()}
    for name, (path, encrypted) in loads.items():
        if not os.path.exists(path):
            if name in defaults:
                continue
            what = "the Hub's encryption key" if name == _MASTER_KEY else "a key the Hub is given"
            raise _refused_key(name, f"{what} is not there: {path}")
        if encrypted:
            out[name] = _decrypt(name, path)
            continue
        try:
            out[name] = Path(path).read_bytes()
        except OSError as exc:
            raise _refused_key(name, f"a key the Hub is given cannot be read: {path} ({exc.strerror})") from exc
    return out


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
    try:
        files = read_credentials(unit_text())
        if files:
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
