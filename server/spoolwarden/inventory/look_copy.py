"""The readers' private copy of a conversion snapshot, and its fingerprint (T06-5b look, split out of import_look).

The look's readers may take a lock file or move a JSON form to XML on the way, so they never read the snapshot
itself. The copy is a real copy: as root the readers refuse a file with a second name (safe_fs, st_nlink > 1)."""
from __future__ import annotations

import dataclasses
import hashlib
import os
import shutil
from pathlib import Path
from typing import Any

ROOTS = ("etc", "state", "web", "inventory", "backups")   # the folders of a snapshot (its Source), copied for the readers
_SIDECARS = ("-wal", "-shm", "-journal")    # beside a database: not copied, a snapshot's database is whole


def copy_tree(source: Any, tree: Path) -> Any:
    """A private copy of the snapshot's folders under `tree`: every file is copied, never linked, with its mode, times
    and, as root, its owner. Returns the snapshot's Source with the copy's folders."""
    root_owned = hasattr(os, "geteuid") and os.geteuid() == 0
    tree.mkdir(mode=0o700)
    copied = {}
    for root in ROOTS:
        top = getattr(source, root)
        if top is None:
            copied[root] = None
            continue
        copied[root] = tree / root
        if not top.is_dir():
            continue
        for folder, folders, files in os.walk(top):
            here = Path(folder)
            target = tree / root / here.relative_to(top)
            target.mkdir(exist_ok=True)
            info = here.stat()
            os.chmod(target, info.st_mode & 0o7777)
            if root_owned:
                os.chown(target, info.st_uid, info.st_gid)
            for name in files + [d for d in folders if (here / d).is_symlink()]:
                path, made = here / name, target / name
                # A reader as root would replay it (D574).
                if any(name.endswith(s) and (here / name[:-len(s)]).is_file() for s in _SIDECARS):
                    continue
                if path.is_symlink():
                    os.symlink(os.readlink(path), made)
                elif path.is_file():
                    shutil.copy2(path, made, follow_symlinks=False)
                    if root_owned:
                        held = os.lstat(path)
                        os.chown(made, held.st_uid, held.st_gid)
    return dataclasses.replace(source, **copied)


def fingerprint(source: Any) -> str:
    """Name, kind, size, write time, file number and content digest of everything under the snapshot's folders."""
    out = hashlib.sha256()
    for root in ROOTS:
        top = getattr(source, root)
        if top is None:
            continue
        for folder, folders, files in os.walk(top):
            folders.sort()
            for name in sorted(files + folders):
                path = os.path.join(folder, name)
                try:
                    info = os.lstat(path)
                    seen = f"{info.st_mode} {info.st_size} {info.st_mtime_ns} {info.st_ino}"
                    if os.path.isfile(path) and not os.path.islink(path):
                        with open(path, "rb") as handle:
                            seen += " " + hashlib.file_digest(handle, "sha256").hexdigest()
                except OSError:
                    seen = "gone"
                out.update(f"{path}\0{seen}\n".encode("utf-8", "surrogateescape"))
    return out.hexdigest()
