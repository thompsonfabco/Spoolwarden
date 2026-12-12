"""RTA-X0219: the uninstaller's delete-data question names every folder a Yes deletes.

AskDeleteData deletes both data folders (the old-named one and its copy under the new name), but the question named
only one of them (DataDir), so a Yes also removed a folder the user was never shown. Inno Setup's Pascal cannot run
here: these tests hold the installer script's text to that rule.
"""
import re
from pathlib import Path

from sw_sync import store

ISS = Path(__file__).resolve().parents[1] / "installer" / "spoolwarden-sync.iss"  # the Windows installer script
_STRING_RE = re.compile(r"'(?:[^']|'')*'")  # a Pascal string literal ('' is an escaped quote)
_IDENT_RE = re.compile(r"[A-Za-z_]\w*")  # a Pascal identifier


def _procedure(name: str) -> str:
    code = re.search(r"(?ms)^\[Code\]\s*(.*)\Z", ISS.read_text(encoding="utf-8")).group(1)
    start = code.index(f"procedure {name};")
    return code[start:code.index("\nend;", start)]


def _idents(expr: str) -> set[str]:
    return set(_IDENT_RE.findall(_STRING_RE.sub("''", expr)))


def _assignments(body: str, name: str) -> list[str]:
    return re.findall(rf"(?m)^\s*{name}\s*:=\s*(.*?);\s*$", body)


def _question(body: str) -> str:
    start = body.index("Wipe := SuppressibleMsgBox(")
    return body[start:body.index("= IDYES", start)]


def _deleted(body: str) -> list[str]:
    return [arg.strip() for arg in re.findall(r"DelTree\(([^,]+),", body)]


def _folders(body: str, expr: str) -> set[str]:
    """The data folder names an expression can stand for: literal paths in it, or in what its variables are assigned
    in this procedure, followed through every level, including the existing DataDir selector."""
    texts, seen, todo = [expr], set(), list(_idents(expr))
    while todo:
        ident = todo.pop()
        if ident in seen:
            continue
        seen.add(ident)
        if ident == "DataDir":
            selector = re.search(r"(?ms)^function DataDir: string;\s*begin(.*?)^end;",
                                 ISS.read_text(encoding="utf-8")).group(1)
            sources = _assignments(selector, "Result")
        else:
            sources = _assignments(body, ident)
        for rhs in sources:
            texts.append(rhs)
            todo.extend(_idents(rhs))
    return {n for n in (store.OLD_DATA_NAME, store.DATA_NAME) for t in texts if f"\\{n}'" in t}


def test_x0219_a_yes_deletes_both_data_folders():
    body = _procedure("AskDeleteData")
    deleted = [_folders(body, expr) for expr in _deleted(body)]
    assert all(len(names) == 1 for names in deleted), deleted
    assert set().union(*deleted) == {store.OLD_DATA_NAME, store.DATA_NAME}


def test_x0219_the_question_names_every_folder_it_deletes():
    body = _procedure("AskDeleteData")
    assert re.search(r"if \(Data <> NewDir\) and DirExists\(Data\) then\s+Folders := Folders \+ #13#10 \+ Data;", body)
    assert re.search(r"if DirExists\(NewDir\) then\s+Folders := Folders \+ #13#10 \+ NewDir;", body)
    shown = _folders(body, _question(body))
    for expr in _deleted(body):
        assert _folders(body, expr) <= shown, f"DelTree({expr}) deletes a folder the question does not name"


def test_x0219_the_user_guide_names_both_folders_and_the_question():
    guide = (Path(__file__).resolve().parents[2] / "docs" / "user-guide.md").read_text(encoding="utf-8")
    start = guide.index("**Remove the program on Windows.**")
    para = guide[start:guide.index("\n\n", start)]
    for name in (store.OLD_DATA_NAME, store.DATA_NAME):
        assert f"`%LOCALAPPDATA%\\{name}`" in para, name
    assert "delete" in para and "asks" in para, para
