"""The list of the Hub's fixed advice sentences (spoolwarden/advice.py) against the program: what `Fix: ` is printed with."""
from __future__ import annotations

import ast
import functools
import json
import re
from pathlib import Path

import pytest

from spoolwarden import advice, redact
from spoolwarden.hostlayout import INVENTORY_UNIT

PACKAGE = Path(advice.__file__).parent      # the program whose texts are read
CATALOGUE = json.loads((PACKAGE.parents[1] / "strings" / "en.json").read_text(encoding="utf-8"))      # the texts by their key
COMMAND = "spoolwarden"                     # what stands for {command} in a text
ARGUMENT = {("output", "error"): 1, ("output", "status_row"): 2, ("", "_failed_row"): 1, ("", "Problem"): 3, ("", "Row"): 2, ("status", "Row"): 2}      # which argument is the advice
NAMED = re.compile(r"(?:.*_)?fix", re.I)    # a name that holds an advice


@functools.cache
def _modules() -> dict[str, ast.Module]:
    return {str(path.relative_to(PACKAGE)): ast.parse(path.read_text(encoding="utf-8")) for path in sorted(PACKAGE.rglob("*.py"))
            if "_vendor" not in path.parts and path.name != "advice.py"}


@functools.cache
def _constants() -> dict[str, list[tuple[str, ast.expr]]]:
    """{NAME: [(module, value)]} of the names in capitals that a module sets at its top."""
    out: dict[str, list[tuple[str, ast.expr]]] = {}
    for module, tree in _modules().items():
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) and node.value else []
            for target in targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    out.setdefault(target.id, []).append((module, node.value))
    return out


def _texts(node: ast.AST | None, module: str, depth: int = 0) -> set[str]:
    """Every text `node` can be, as far as the source alone says it; a part that is known only when it runs gives none."""
    if node is None or depth > 8:
        return set()
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    if isinstance(node, ast.IfExp):
        return _texts(node.body, module, depth + 1) | _texts(node.orelse, module, depth + 1)
    if isinstance(node, ast.BoolOp):
        return set().union(*(_texts(value, module, depth + 1) for value in node.values))
    if isinstance(node, (ast.JoinedStr, ast.BinOp)):
        if isinstance(node, ast.BinOp) and not isinstance(node.op, ast.Add):
            return set()
        parts = node.values if isinstance(node, ast.JoinedStr) else [node.left, node.right]
        texts = {""}
        for part in parts:
            more = _texts(part.value if isinstance(part, ast.FormattedValue) else part, module, depth + 1)
            texts = {text + end for text in texts for end in more}
        return texts
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = node.id if isinstance(node, ast.Name) else node.attr
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id == "address_texts" and name == "COMMAND"):
            return {COMMAND}
        found = _constants().get(name, [])
        if isinstance(node, ast.Name):
            scoped = [entry for entry in found if entry[0] == module]
        elif isinstance(node.value, ast.Name):
            owner = node.value.id
            scoped = [entry for entry in found if Path(entry[0]).stem == owner]
        else:
            scoped = []
        return set().union(*(_texts(value, where, depth + 1) for where, value in scoped or found))
    if isinstance(node, ast.Call) and node.args:
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if name == "fill":
            return {text.replace("{command}", COMMAND) for text in _texts(node.args[0], module, depth + 1)}
        if isinstance(node.args[0], ast.Constant) and node.args[0].value in CATALOGUE and isinstance(CATALOGUE[node.args[0].value], str):
            return {CATALOGUE[node.args[0].value].replace("{command}", COMMAND).replace("{product}", "Spoolwarden")}
    return set()


def _advices_in(module: str, node: ast.AST) -> set[str]:
    """The advice that `node` itself gives: an argument, a value or a name that is called a fix, or a text with a `Fix: ` line."""
    if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
        lines = (line.strip() for text in _texts(node, module) for line in text.split("\n"))
        return {line[5:].strip() for line in lines if line[:5].lower() == "fix: "}        # output.error prints `fix: ` as `Fix: `
    if isinstance(node, ast.Dict):
        return set().union(*(_texts(value, module) for key, value in zip(node.keys, node.values)
                             if isinstance(key, ast.Constant) and key.value == "fix"))
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        named = any(NAMED.fullmatch(target.id) for target in targets if isinstance(target, ast.Name))
        return _texts(node.value, module) if named else set()
    if not isinstance(node, ast.Call):
        return set()
    owner = getattr(node.func.value, "id", "") if isinstance(node.func, ast.Attribute) else ""
    name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
    given = {word.arg: word.value for word in node.keywords}
    place = ARGUMENT.get((owner, name))
    fix = given.get("fix") or (node.args[place] if place is not None and len(node.args) > place else None)
    if (owner, name) == ("output", "error") and fix is None:
        fix = given.get("cmd")
    return _texts(fix, module)


@functools.cache
def printed() -> frozenset[str]:
    """Every advice of the program that is one fixed line."""
    docstrings = {id(node.body[0].value) for tree in _modules().values() for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body
                  and isinstance(node.body[0], ast.Expr)}
    pieces = {id(part) for tree in _modules().values() for node in ast.walk(tree)         # read as a part of the whole text
              for part in (node.values if isinstance(node, ast.JoinedStr) else [node.left, node.right] if isinstance(node, ast.BinOp) else [])}
    found = set().union(*(_advices_in(module, node) for module, tree in _modules().items() for node in ast.walk(tree)
                          if id(node) not in docstrings and id(node) not in pieces))
    return frozenset(text for text in found if text.strip() and "\n" not in text and not re.search(r"\{\w*\}", text))


def test_the_reading_finds_every_form_of_advice():
    """One of each: an argument, a command alone, a catalogue text, a row, a constant in a text, a value called fix, a `Fix: ` line."""
    assert {"use one of them.", "sudo spoolwarden features apply", "give the id.", "sudo spoolwarden pair --slicer-sync",
            f"sudo systemctl start {INVENTORY_UNIT}", "enter it under Settings",
            "sudo spoolwarden klipper-compat --follow --yes"} <= printed()
    assert len(printed()) > 120


def test_the_list_is_what_the_program_prints():
    missing, gone = sorted(printed() - advice.ADVICE), sorted(advice.ADVICE - printed())
    assert not missing and not gone, f"add to spoolwarden/advice.py: {missing}; take out of it: {gone}"
