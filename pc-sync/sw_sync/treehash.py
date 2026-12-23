"""Tree hash of a preset folder. Must match the server's builds.tree_hash byte for byte.

Contract: every file under root whose suffix casefolds to .json or .info and whose name the Hub
accepts (hub_refuses; of presets whose names are equal when casefolded, one: see _split), as a relative POSIX path; paths sorted as strings; for each, h.update(path.encode("utf-8") + b"\\0" +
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


def _stem(rel: str) -> str:
    """The preset a file belongs to: its name without the suffix (its json and its info share it)."""
    return rel.rsplit(".", 1)[0]


def _split(root: Path, prefix: str, generated) -> tuple[list[tuple[str, Path]], list[tuple[str, str | None]]]:
    """(files that are sent, (name left out, name sent in its place or None)). The Hub refuses a whole zip for a
    name _safe_rel does not take, and for two names equal when casefolded. Of two presets with such names, the one
    in `generated` (names without suffix) is sent; if neither or both are, the first in sorted order."""
    files = _all_files(root)
    chosen: dict[str, str] = {}  # casefolded preset name inside the zip (the Hub's comparison) -> the one sent
    for stem in sorted((_stem(rel) for rel, _ in files if not hub_refuses(prefix + rel)),
                       key=lambda s: (s not in generated, s)):
        chosen.setdefault((prefix + stem).casefold(), stem)
    sent: list[tuple[str, Path]] = []
    names: dict[str, str] = {}  # casefolded entry name -> the file sent under it
    lost: list[str] = []
    for rel, p in files:
        key = (prefix + rel).casefold()
        if hub_refuses(prefix + rel) or chosen[(prefix + _stem(rel)).casefold()] != _stem(rel) or key in names:
            lost.append(rel)
        else:
            names[key] = rel
            sent.append((rel, p))
    out: list[tuple[str, str | None]] = []
    for rel in lost:
        other = None
        if not hub_refuses(prefix + rel):
            stem = (prefix + chosen[(prefix + _stem(rel)).casefold()]).casefold()
            # the file of the same kind, else whichever that preset has
            other = next(filter(None, (names.get(stem + s) for s in (rel[len(_stem(rel)):].casefold(), *SUFFIXES))), None)
        out.append((rel, other))
    return sent, out


def preset_files(root: Path, prefix: str = "", generated=frozenset()) -> list[tuple[str, Path]]:
    """The files that are uploaded and hashed: _all_files without the names the Hub does not accept.
    `prefix`: the folder the names get inside the upload zip, which counts towards the Hub's limit.
    `generated`: the preset names (no suffix) the installed build lists, which win over a name like theirs."""
    return _split(root, prefix, generated)[0]


def left_out(root: Path, prefix: str = "", generated=frozenset()) -> list[str]:
    """The names under root that preset_files leaves out; the files stay on this PC."""
    return [rel for rel, _ in _split(root, prefix, generated)[1]]


def left_out_for(root: Path, prefix: str = "", generated=frozenset()) -> list[tuple[str, str | None]]:
    """left_out, each with the file sent in its place (None: the Hub does not take the name at all)."""
    return _split(root, prefix, generated)[1]


def tree_hash(root: Path, generated=frozenset()) -> str:
    h = hashlib.sha256()
    for rel, path in preset_files(root, generated=generated):
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()
