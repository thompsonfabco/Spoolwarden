"""The way out after a run that was cut while pip was writing: package files left empty or not as recorded are found
and their packages laid new. A run holds a mark while it works; only a mark that nobody holds makes the next run look."""
from __future__ import annotations

import base64
import contextlib
import csv
import hashlib
import importlib
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from .. import config, safe_fs
from .egress import ENTERPRISE_REQUIREMENTS
from .systemd_units import ApplyError

try:
    import fcntl
except ImportError:    # Windows: no Hub runs there
    fcntl = None

MARK = ".packages-open"    # in the program folder: an apply is at work, or one ended without finishing
AGAIN = "sudo spoolwarden features apply"    # the command that looks at the packages again
_OWN = ("spoolwarden", "filament-kit")    # the program itself: only the install command lays it new


def _name(text: str) -> str:
    return re.sub(r"[-_.]+", "-", text).lower()


def left_open(mark: Path) -> bool:
    """True when the mark is there and no run holds it: the last one was cut or failed."""
    if fcntl is None:
        return False
    try:
        fd = os.open(mark, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    else:
        return True
    finally:
        os.close(fd)


@contextlib.contextmanager
def marked(mark: Path):
    """Hold the mark for the block; it is removed only when the block ends without an error."""
    fd = None
    if fcntl is not None:
        with contextlib.suppress(OSError):    # no program folder, or not root: nothing here could be laid new
            fd = os.open(mark, os.O_RDONLY | os.O_CREAT, 0o644)
            fcntl.flock(fd, fcntl.LOCK_SH)
            os.fsync(fd)
            safe_fs.fsync_dir(mark.parent)
    try:
        yield
        if fd is not None:
            mark.unlink(missing_ok=True)
    finally:
        if fd is not None:
            os.close(fd)


def _whole(info: Path) -> bool:
    """True when every file the package's RECORD gives a hash for is there with that content."""
    try:
        rows = list(csv.reader((info / "RECORD").read_text(encoding="utf-8").splitlines()))
    except (OSError, UnicodeDecodeError, csv.Error):
        return False
    if not rows:
        return False
    for row in rows:
        if len(row) < 2 or "=" not in row[1]:    # RECORD itself and compiled files carry no hash
            continue
        kind, want = row[1].split("=", 1)
        try:
            data = (info.parent / row[0]).read_bytes()
            have = base64.urlsafe_b64encode(hashlib.new(kind, data).digest()).rstrip(b"=").decode()
        except (OSError, ValueError):
            return False
        if have != want:
            return False
    return True


def damaged(site: Path) -> list[tuple[str, str]]:
    """(name, version) of every package in `site`, the program's own apart, that is not as it was installed."""
    out = []
    for info in sorted(site.glob("*.dist-info")):
        name, _, version = info.name.removesuffix(".dist-info").partition("-")
        if _name(name) not in _OWN and not _whole(info):
            out.append((_name(name), version))
    return out


def _pins(requirements: Path) -> dict[tuple[str, str], str]:
    """(name, version) -> the whole requirement line with its hashes, from a hashed requirements file."""
    try:
        text = requirements.read_text(encoding="utf-8").replace("\\\n", " ")
    except OSError:
        return {}
    found = {}
    for line in text.splitlines():
        m = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)", line)
        if m:
            found[_name(m[1]), m[2]] = line
    return found


def repair(site: Path | None = None, requirements: Path = ENTERPRISE_REQUIREMENTS, run=subprocess.run) -> list[str]:
    """Lay the damaged packages of the program's venv new, in the versions they were; their names. A package the
    Enterprise lock pins is held to its hashes. ApplyError when pip cannot."""
    if site is None:
        if sys.prefix == sys.base_prefix:    # not in a venv: the system's packages are not this Hub's to lay
            return []
        site = Path(sysconfig.get_path("purelib"))
    bad = damaged(site)
    if not bad:
        return []
    names = [name for name, _ in bad]
    print(f"Damaged package files: laying these new: {', '.join(names)}")
    sys.stdout.flush()
    pins = _pins(requirements)
    pinned = [pins[key] for key in bad if key in pins]
    plain = [f"{name}=={version}" for name, version in bad if (name, version) not in pins]
    # no cache: the copy pip kept may have been cut the same way
    pip = [sys.executable, "-m", "pip", "install", "-q", "--no-deps", "--ignore-installed", "--no-cache-dir"]
    try:
        with tempfile.TemporaryDirectory() as tmp:
            if pinned:
                lock = Path(tmp) / "requirements.txt"
                lock.write_text("\n".join(pinned) + "\n", encoding="utf-8")
                run([*pip, "--require-hashes", "--only-binary", ":all:", "-r", str(lock)], check=True)
            if plain:
                run([*pip, *plain], check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        raise ApplyError(f"the damaged packages ({', '.join(names)}) could not be installed again ({e}); "
                         f"check the network, then: {AGAIN}") from e
    importlib.invalidate_caches()
    return names


def mark_path(root: Path = Path("/")) -> Path:
    return root / (config.opt_dir() / MARK).as_posix().lstrip("/\\")
