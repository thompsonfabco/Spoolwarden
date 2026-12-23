"""Tree hash of a preset folder. Must match the server's builds.tree_hash byte for byte.

Contract: every file under root whose suffix casefolds to .json or .info and whose name the Hub
accepts (hub_refuses; of names equal when casefolded, the first), as a relative POSIX path; paths sorted as strings; for each, h.update(path.encode("utf-8") + b"\\0" +
sha256(content).digest()); result h.hexdigest(). A missing root gives sha256(b"").hexdigest().
"""
import hashlib
import re
from pathlib import Path

if __package__:
    from .store import win_long_path
else:  # loaded by file path (the server's parity tests): no package, so no long-path prefix
    def win_long_path(path, tree=False):  # stand-in: the path as given
        return Path(path)

SUFFIXES = (".json", ".info")
MAX_NAME = 512  # characters in one upload entry name (the Hub's builds._safe_rel)
MAX_PART = 255  # UTF-8 bytes in one path part of an entry name (the Hub's builds.MAX_PART)
_BAD_PART = re.compile(r'[<>:"|?*\\\x00-\x1f\x7f]')  # characters the Hub refuses in a name; ":" covers drive letters


def hub_refuses(name: str) -> bool:
    """True when the Hub refuses a zip with an entry of this relative POSIX name (builds._safe_rel)."""
    if len(name) > MAX_NAME:
        return True
    for part in name.split("/"):
        try:
            size = len(part.encode("utf-8"))
        except UnicodeEncodeError:  # a name that is not valid text cannot be sent
            return True
        if size > MAX_PART or _BAD_PART.search(part) or part[-1:] in ("", " ", "."):
            return True
    return False


def _all_files(root: Path) -> list[tuple[str, Path]]:
    """(relative POSIX path, file) for every .json/.info file under root, sorted by path."""
    root = win_long_path(root, tree=True)   # the files come back in the same form
    if not root.is_dir():
        return []
    out = [(p.relative_to(root).as_posix(), p) for p in root.rglob("*")
           if p.suffix.casefold() in SUFFIXES and p.is_file()]
    return sorted(out, key=lambda t: t[0])


def _split(root: Path, prefix: str) -> tuple[list[tuple[str, Path]], list[str]]:
    """(files that are sent, names that are left out). The Hub refuses a whole zip for a name _safe_rel does not
    take, and for two names equal when casefolded: of those the first in sorted order is sent."""
    sent: list[tuple[str, Path]] = []
    out: list[str] = []
    seen: set[str] = set()  # casefolded entry names already sent, the Hub's own comparison
    for rel, p in _all_files(root):
        key = (prefix + rel).casefold()
        if key in seen or hub_refuses(prefix + rel):
            out.append(rel)
        else:
            seen.add(key)
            sent.append((rel, p))
    return sent, out


def preset_files(root: Path, prefix: str = "") -> list[tuple[str, Path]]:
    """The files that are uploaded and hashed: _all_files without the names the Hub does not accept.
    `prefix`: the folder the names get inside the upload zip, which counts towards the Hub's limit."""
    return _split(root, prefix)[0]


def left_out(root: Path, prefix: str = "") -> list[str]:
    """The names under root that preset_files leaves out; the files stay on this PC."""
    return _split(root, prefix)[1]


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for rel, path in preset_files(root):
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()
