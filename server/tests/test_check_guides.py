"""Every key a failing check row of the Hub can have gets a guide of its own or is general on purpose.

The source is read with `ast`, so a new row with a new key fails here until it is given a guide or a reason."""
from __future__ import annotations

import ast
import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "spoolwarden"  # the Hub's source
GUIDES = PACKAGE / "setup_static" / "setup_troubleshooting.js"  # the map from check key to guide
ROWS = ("Row", "UnreadRow", "RefusalRow", "kind")  # calls that make a row; `kind` holds one of those classes
HELPERS = {"_refusal_row": 1, "_unread_row": 1, "_switching_row": 0}  # where each takes its key; all of them fail
HEALTHY = ("OK", "INFO", "DETAIL")  # states that never show a guide
VARIABLES = {  # keys that are not text in the source, with every value they can have
    "one['key']": ("hub.master-key", "hub.secrets-unopened", "hub.secrets-openable", "hub.secrets-set-aside"),
    "str(one.get('key') or 'hub.enterprise-db')": (
        "hub.enterprise-db", "hub.enterprise-db-roles", "hub.enterprise-db-locks", "hub.enterprise-db-ca",
        "hub.enterprise-db-credential"),
}
GENERAL = {  # general on purpose, with the reason; a trailing * stands for the variable end of a key
    "devices.out-of-date": "the fix names the update",
    "devices.paired": "only says the list is unread",
    "devices.station-certificate": "the Weigh Station's certificate, not the Hub's",
    "devices.station-https": "the fix names the step",
    "devices.tag-source-certificate": "only says the certificates are unread",
    "devices.tag-source-certificate-*": "another machine's certificate, not the Hub's",
    "devices.tag-source-https-*": "the fix names the step",
    "events.handover": "the fix is one command",
    "extension.*": "open set of module checks",
    "extension.maintenance": "only says the forecast is unread",
    "extension.print_management.file_cleanup": "only says the setting is unread",
    "filament-catalog.unreadable": "the fix names the step",
    "filament-catalog.update": "the fix names the step",
    "hub.admin-sign-in": "the fix names the recovery",
    "hub.alerts-settings": "the fix names the step",
    "hub.api": "service log named by the fix",
    "hub.apply-cut": "the fix is one command",
    "hub.backup": "the fix names the journal or command",
    "hub.damaged-records": "the detail rows name the records",
    "hub.damaged-records.unread": "the detail rows name the records",
    "hub.damaged-records.unused": "the detail rows name the records",
    "hub.database-refuses": "the fix names the step",
    "hub.datastore-mode": "the fix is one command",
    "hub.enterprise-db": "the fix names the step",
    "hub.enterprise-db-ca": "the fix names the step",
    "hub.enterprise-db-credential": "the fix names the step",
    "hub.enterprise-db-locks": "the fix names the step",
    "hub.enterprise-db-roles": "the fix names the step",
    "hub.failed-usage": "the fix names the step",
    "hub.open-usage": "the fix names the step",
    "hub.ignored-emergency-files": "the fix names the files",
    "hub.inventory-not-sent": "the fix names the step",
    "hub.inventory-unfinished": "the fix names the step",
    "hub.master-key": "the fix names the command",
    "hub.proxy-untrusted": "the fix names the setting",
    "hub.removal-unfinished": "the row names the command that finishes it",
    "hub.rename.*": "the row has its own buttons",
    "hub.renames": "only says the renames are unread",
    "hub.running-low": "only says the list is unread",
    "hub.saves": "only says the saves are unread",
    "hub.saves-damaged": "the fix names the files",
    "hub.saves-newer": "the fix names the update",
    "hub.saves-unsaved": "the fix names the step",
    "hub.saves-waiting.*": "the fix names the step",
    "hub.secrets-unopened": "the fix names the command",
    "hub.secrets-openable": "never a failure",
    "hub.secrets-set-aside": "never a failure",
    "hub.service.*": "the fix names the service log",
    "hub.settings-file": "the fix names the file",
    "hub.siem-cursor": "the fix names the step",
    "hub.siem-forwarding": "the fix names the step",
    "hub.siem-tls": "the fix names the step",
    "hub.station-saves": "only says the saves are unread",
    "hub.station-saves.*": "the fix names the step",
    "hub.update-unfinished": "the fix is one command",
    "label-reader.anthropic-key": "the fix names the step",
    "label-reader.https": "an address setting, not a certificate",
    "label-reader.not-installed": "the fix is one command",
    "label-reader.reads-today": "only says the count is unread",
    "label-reader.share-corrections": "only says the setting is unread",
    "printers.hardware-data": "the fix names the file",
    "printers.hardware-data.*": "the fix names the file",
    "printers.klipper-hardware-data": "the fix names the file",
    "printers.klipper-hardware-data.*": "the fix names the file",
    "printers.klipper-pending": "the fix names the step",
    "printers.klipper-port": "the fix names the step",
    "printers.klipper-port-open": "the fix names the step",
    "printers.klipper-port-taken": "the fix names the step",
    "printers.klipper-port-unconfirmed": "the fix names the step",
    "printers.klipper-usage": "the fix names the step",
    "printers.klipper-usage-refused": "the fix names the step",
    "printers.klipper-usage-waiting": "the fix names the step",
    "printers.settlement": "only says the records are unread",
    "printers.settlement-damaged": "the detail rows name the records",
    "printers.settlement-unsaved": "the fix names the step",
    "printers.tag-readers-refused": "the fix is one command",
    "web.access": "the fix is one command",
    "web.acme-window": "the fix is one command",
    "web.connectors": "only says the list is unread",
    "web.public-url": "the fix names the setting",
    "web.unit": "the fix names the service log",
    "weigh-station.pairing-*": "the lines below name the step",
    "weigh-station.panel": "the fix names the step",
    "weigh-station.panel-flash": "the fix is one command",
}


def _constants(trees) -> dict[str, str]:
    """The module-level text names, for a key given by its name."""
    return {target.id: node.value.value for tree in trees for node in tree.body
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
            for target in node.targets if isinstance(target, ast.Name)}


def _values(expr, constants) -> set[str]:
    """The keys an expression can give; a variable end is written `*`."""
    text = ast.unparse(expr)
    if text in VARIABLES:
        return set(VARIABLES[text])
    if isinstance(expr, ast.Constant):
        return {expr.value}
    if isinstance(expr, ast.IfExp):
        return _values(expr.body, constants) | _values(expr.orelse, constants)
    if isinstance(expr, ast.JoinedStr) and isinstance(expr.values[0], ast.Constant):
        return {expr.values[0].value + "*"}
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        (left,) = _values(expr.left, constants)
        right = expr.right
        return {left + right.value if isinstance(right, ast.Constant) else left + "*"}
    name = expr.id if isinstance(expr, ast.Name) else expr.attr if isinstance(expr, ast.Attribute) else None
    assert name in constants, f"name the values of the check key `{text}` in VARIABLES"
    return {constants[name]}


def failing_keys(files) -> set[str]:
    """The keys of every row in `files` that is not plainly healthy."""
    trees = [ast.parse(path.read_text(encoding="utf-8")) for path in files]
    constants, found = _constants(trees), set()
    for tree in trees:
        inside = {call for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in HELPERS
                  for call in ast.walk(node)}  # a helper passes on the key its caller gave it
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or call in inside:
                continue
            func = call.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            key = next((word.value for word in call.keywords if word.arg == "key"), None)
            if name in HELPERS:
                key = key or call.args[HELPERS[name]]
            elif key is None or not (name in ROWS or name == "__init__"):
                continue
            elif call.args and ast.unparse(call.args[0]) in HEALTHY:
                continue
            found |= _values(key, constants)
    return found


def _mapped() -> set[str]:
    return set(re.findall(r'\["([^"]+)", "guide_\w+"\]', GUIDES.read_text(encoding="utf-8")))


def test_every_failing_check_has_a_guide_or_is_general_on_purpose():
    found = failing_keys(PACKAGE.rglob("*.py"))
    assert sorted(found - _mapped() - set(GENERAL)) == []
    assert sorted(set(GENERAL) - found) == []  # no entry for a check that is gone
    assert sorted(set(GENERAL) & _mapped()) == []
    assert "hub.storage-locations" in found & _mapped()


def test_a_new_failing_check_is_noticed(tmp_path):
    source = (PACKAGE / "status.py").read_text(encoding="utf-8")
    copy = tmp_path / "status.py"
    copy.write_text(source, encoding="utf-8")
    known = failing_keys([copy, PACKAGE / "enterprise" / "users" / "roles_binding.py"])
    copy.write_text(source + '\n\ndef _new_rows():\n    yield Row(FAIL, "new", key="hub.new-check")\n', encoding="utf-8")
    assert failing_keys([copy, PACKAGE / "enterprise" / "users" / "roles_binding.py"]) - known == {"hub.new-check"}
    assert "hub.new-check" not in _mapped() | set(GENERAL)
