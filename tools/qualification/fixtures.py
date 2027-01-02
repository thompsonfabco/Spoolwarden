"""Opt-in local contexts for trusted tests under an assigned disposable parent.

No process-wide environment or cwd changes. Finish children before leaving their
scope. Database ownership and authority records stay with the caller's harness.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile


LOCATIONS = {  # synthetic subdirectories and the environment keys using each one
    "home": ("HOME", "USERPROFILE"),
    "roaming": ("APPDATA",),
    "local": ("LOCALAPPDATA",),
    "programs": ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"),
    "config": ("XDG_CONFIG_HOME",),
    "data": ("XDG_DATA_HOME",),
    "cache": ("XDG_CACHE_HOME",),
    "state": ("XDG_STATE_HOME",),
    "runtime": ("XDG_RUNTIME_DIR",),
    "tmp": ("TMPDIR", "TEMP", "TMP"),
}


def _plain(info):
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("redirected fixture directory")


def _directory(path):
    """Capture the absolute chain, including the caller's disposable parent."""
    if not path.is_absolute() or path == path.parent or ".." in path.parts:
        raise ValueError("need an absolute disposable directory")
    chain = {}
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        _plain(info)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("redirected fixture directory")
        chain[part] = info
    return chain


def _check_tree(path):
    """Preflight before any removal. Never descend through a junction or link."""
    for item in path.iterdir():
        info = item.lstat()
        _plain(info)
        if stat.S_ISDIR(info.st_mode):
            _check_tree(item)


class _Family:
    """A refused child may have been moved into any live sibling."""

    def __init__(self, chain):
        self.chain = chain  # original ancestor identities
        self.live = {}  # active roots and their allocation identities
        self.refused = False  # sticky even when the caller catches the first refusal

    def check(self):
        if self.refused:
            raise RuntimeError("fixture family preserved after cleanup refusal")
        try:
            for path, expected in (*self.chain.items(), *self.live.items()):
                current = path.lstat()
                _plain(current)
                if not os.path.samestat(expected, current):
                    raise RuntimeError("fixture root replaced")
        except BaseException:
            self.refused = True
            raise

    def retire(self, root):
        try:
            self.check()
            if any(path != root and path.is_relative_to(root) for path in self.live):
                raise RuntimeError("fixture still has a live child")
            # The first allocation encloses every live sibling. A link elsewhere
            # in the family could point into the subtree about to be removed.
            _check_tree(next(iter(self.live)))
            shutil.rmtree(root)
            del self.live[root]
        except BaseException:
            self.refused = True
            raise


def _runtime_library(base, executable, soname, mappings, fixture):
    """Recognize only the running interpreter's private Linux lib directory."""
    # A venv can name an alias of the tool cache. Only the kernel's executable
    # path chooses the library directory. The logical prefix can only veto it.
    physical = executable.parent.parent
    directory = physical / "lib"
    library = directory / soname
    workspace = Path(__file__).resolve().parents[2]
    for prefix in (base, physical):
        if (not prefix.is_absolute() or prefix in (Path("/"), Path("/usr"), Path("/usr/local"))
                or ".." in prefix.parts or re.search(r"[:;$\x00-\x1f]", str(prefix))
                or prefix.is_relative_to(fixture) or prefix.is_relative_to(workspace)):
            return None
    try:
        if executable.parent != physical / "bin" or not executable.samefile("/proc/self/exe"):
            return None
        if base != physical and (not stat.S_ISDIR(base.lstat().st_mode) or base.resolve(strict=True) != physical):
            return None
        # Do not follow a replacement link or use a tree writable by another user.
        trusted = {0, os.geteuid()}
        inspected = {}
        for path in (library, executable, executable.parent, directory, *directory.parents):
            info = path.lstat()
            kind = stat.S_ISREG if path in (library, executable) else stat.S_ISDIR
            if not kind(info.st_mode) or info.st_uid not in trusted or info.st_mode & 0o022:
                return None
            inspected[path] = info
        expected = inspected[library]
        mapped = set()
        for line in mappings:
            fields = line.split(None, 5)
            if len(fields) == 6 and Path(fields[5].rstrip("\n")).name == soname:
                major, minor = fields[3].split(":")
                mapped.add((int(major, 16), int(minor, 16), int(fields[4]), fields[5].rstrip("\n")))
        identity = (os.major(expected.st_dev), os.minor(expected.st_dev), expected.st_ino, str(library))
        if mapped != {identity}:
            return None
        for path, prior in inspected.items():
            current = path.lstat()
            if not os.path.samestat(current, prior) or (current.st_mode, current.st_uid) != (prior.st_mode, prior.st_uid):
                return None
        if base != physical:
            if base.resolve(strict=True) != physical or not os.path.samestat(base.lstat(), inspected[physical]):
                return None
        return str(directory)
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _python_library(fixture):
    if sys.platform != "linux" or sys.implementation.name != "cpython":
        return None
    soname = f"libpython{sys.version_info.major}.{sys.version_info.minor}{sys.abiflags}.so.1.0"
    try:
        with open("/proc/self/maps", encoding="utf-8", errors="surrogateescape") as mappings:
            return _runtime_library(Path(sys.base_prefix), Path("/proc/self/exe").resolve(strict=True),
                                    soname, mappings, fixture)
    except OSError:
        return None


@dataclass(frozen=True)
class Context:
    """A single worker invocation or nested child."""

    root: Path  # owned working directory
    worker: str  # pytest worker or serial identity
    mode: str  # explicit requested datastore classification
    identity: os.stat_result  # allocation identity, also used as a lifetime token
    family: _Family = field(repr=False, compare=False)  # common cleanup responsibility

    def check(self):
        if self.family.live.get(self.root) is not self.identity:
            raise FileNotFoundError("fixture retired")
        self.family.check()

    def child(self):
        """Check both at request and on delayed entry, before allocating."""
        self.check()
        return _allocate(self.root, self.worker, self.mode, self.family, self)

    def environment(self):
        """Return an independent mapping for an absolute executable and cwd=root."""
        self.check()
        env = {}
        if os.name == "nt":
            system = os.environ["SYSTEMROOT"]
            env.update(SYSTEMROOT=system, WINDIR=system)
        elif library := _python_library(next(reversed(self.family.chain))):
            env["LD_LIBRARY_PATH"] = library
        for folder, keys in LOCATIONS.items():
            path = self.root / folder
            _directory(path)
            env.update(dict.fromkeys(keys, str(path)))
        if os.name == "nt":
            home = Path(env["HOME"])
            env.update(HOMEDRIVE=home.drive, HOMEPATH=str(home)[len(home.drive):])
        return env


@contextmanager
def isolated(parent: Path, *, worker: str, mode: str):
    """Use a fresh random allocation even on restart with the same worker."""
    if not isinstance(worker, str) or not re.fullmatch("[A-Za-z0-9_-]{1,32}", worker):
        raise ValueError("invalid worker")
    if mode not in ("HOME", "LEGACY_SPLIT", "ENTERPRISE_PG"):
        raise ValueError("unknown datastore mode")
    with _allocate(parent, worker, mode, _Family(_directory(parent)), None) as context:
        yield context


@contextmanager
def _allocate(parent, worker, mode, family, owner):
    if owner is not None:
        owner.check()
    root = Path(tempfile.mkdtemp(dir=parent, prefix=worker + "-"))
    identity = _directory(root)[root]
    family.live[root] = identity
    try:
        for folder in LOCATIONS:
            (root / folder).mkdir(mode=0o700)
        yield Context(root, worker, mode, identity, family)
    except BaseException:
        # Keep the first refusal visible while it propagates through ancestors.
        if not family.refused:
            family.retire(root)
        raise
    else:
        family.retire(root)
