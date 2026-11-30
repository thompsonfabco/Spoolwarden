"""The shared Security definition table (server/filament_kit/security_table.xml) and what tokens/build_tokens.py makes of it.

The table holds one row per Security setting; the Hub page and the phone web app read shared_static/security_table.js and the
app reads ui/settings/SecurityTable.kt. These tests check the schema, the ids, the bounds, the keys and that the generated files
are up to date. The catalogue keys of the rows come from the Hub page and app packages: while `settings_group_security` is not
in strings/en.json those keys are skipped (reason: they land with the Hub page and app packages); once it is, every row with a
`where` must have its label, explain and warn keys.
"""
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "server" / "filament_kit" / "security_table.xml"
HELPER = ROOT / "server" / "filament_kit" / "setup_helper.py"
STRINGS = ROOT / "strings" / "en.json"
BUILD = ROOT / "tokens" / "build_tokens.py"

ATTRS = {"id", "key", "kind", "default", "min", "max", "off", "choices", "group", "label", "explain", "warn", "lowers",
         "effect", "needs_module", "shown_when", "enterprise", "self_guard", "where"}
REQUIRED = {"id", "key", "kind", "group", "label", "where"}
KINDS = {"bool", "int", "choice", "list", "action", "link", "info"}
EFFECTS = {"none", "restart", "apply"}
INTERFACES = {"hub", "cli", "web", "app"}
MODULES = {"web", "remote", "enterprise"}
GROUPS = {"changes", "reach", "devices", "web", "updates", "phone", "always", "enterprise"}
CONTRACT_IDS = ["require_code", "code_tries", "trusted", "trusted_days", "lan", "hosts", "private_only", "mdns",
                "spoolman_allow", "device_idle_days", "public_changes", "passphrase", "passphrase_required", "login_tries",
                "connector_days", "push", "backup_password", "auto_updates", "update_schedule", "app_fingerprint",
                "app_update_check", "app_update_github"]
LINK_TARGETS = {"backups", "features", "enterprise"}
# Keys the setup helper's GENERAL table does not know yet: the helper is an Enterprise-touched file, so its entries wait for
# the merge (LATER). A key listed here that the helper has learned fails, so the list shrinks to nothing.
PENDING_HELPER_KEYS = {
    "security.require_code", "security.code_tries", "security.device_idle_days", "security.passphrase_required",
    "security.login_tries", "security.connector_days", "security.private_only", "security.mdns", "trusted.days",
    "web.public_changes", "web.push", "updates.schedule",
}


def rows():
    return [dict(el.attrib) for el in ET.parse(TABLE).getroot().findall("setting")]


def helper_general_keys():
    block = re.search(r"^GENERAL = \{(.*?)^\}", HELPER.read_text(encoding="utf-8"), re.S | re.M).group(1)
    return set(re.findall(r'^\s+"([a-z_.]+)":', block, re.M))


def helper_ops():
    block = re.search(r"^OPS = \{(.*?)\}", HELPER.read_text(encoding="utf-8"), re.S | re.M).group(1)
    return set(re.findall(r'"([a-z_]+)":', block))


def number(row, name):
    return int(row[name]) if name in row else None


def test_the_table_is_read_with_every_contract_id_in_order():
    ids = [r["id"] for r in rows()]
    assert ids[:len(CONTRACT_IDS)] == CONTRACT_IDS
    assert any(i.startswith("always_") for i in ids) and "enterprise_link" in ids


def test_ids_are_unique_and_plain():
    ids = [r["id"] for r in rows()]
    assert len(ids) == len(set(ids)), sorted({i for i in ids if ids.count(i) > 1})
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*", i) for i in ids)


def test_every_row_has_the_schema():
    for r in rows():
        assert set(r) <= ATTRS, (r["id"], sorted(set(r) - ATTRS))
        assert REQUIRED <= set(r), (r["id"], sorted(REQUIRED - set(r)))
        assert r["kind"] in KINDS, r["id"]
        assert r["group"] in GROUPS, r["id"]
        assert r.get("effect", "none") in EFFECTS, r["id"]
        assert r.get("needs_module", "web") in MODULES, r["id"]
        assert set(r["where"].split()) <= INTERFACES, r["id"]
        for name in ("label", "explain", "warn"):
            assert re.fullmatch(r"settings_(app_)?security_[a-z0-9_]+", r.get(name, "settings_security_x")), (r["id"], name)


def test_defaults_are_within_min_and_max():
    for r in rows():
        if r["kind"] == "bool":
            assert r.get("default", "false") in ("true", "false"), r["id"]
            assert not {"min", "max", "off"} & set(r), r["id"]
        elif r["kind"] == "int":
            lo, hi, d = number(r, "min"), number(r, "max"), number(r, "default")
            assert None not in (lo, hi, d) and lo <= hi, r["id"]
            off = number(r, "off")
            assert lo <= d <= hi or d == off, r["id"]
            assert off is None or lo <= off <= hi or off == 0, r["id"]
        else:
            assert not {"min", "max", "off"} & set(r), r["id"]


def test_choices_are_valid():
    for r in rows():
        if r["kind"] == "choice":
            choices = r["choices"].split(",")
            assert len(choices) >= 2 and len(set(choices)) == len(choices), r["id"]
            assert r["default"] in choices, r["id"]
        else:
            assert "choices" not in r, r["id"]


def test_lowers_names_a_value_the_row_can_hold():
    for r in rows():
        if "lowers" not in r:
            continue
        if r["kind"] == "bool":
            assert r["lowers"] in ("true", "false"), r["id"]
        else:
            assert r["kind"] == "int" and (r["lowers"] == "nonzero" or number(r, "min") <= int(r["lowers"]) <= number(r, "max")
                                           or int(r["lowers"]) == number(r, "off")), r["id"]


def test_shown_when_names_another_row():
    ids = {r["id"] for r in rows()}
    for r in rows():
        assert r.get("shown_when", "require_code") in ids and r.get("shown_when") != r["id"], r["id"]


def test_the_interim_choices_sit_in_the_table():
    by_id = {r["id"]: r for r in rows()}
    assert by_id["require_code"]["self_guard"] == "off-asks-once"                     # Q1
    assert by_id["app_update_check"]["default"] == "true" and by_id["app_update_github"]["default"] == "true"   # Q5
    assert all(r["kind"] == "info" and r["where"] == "" for r in rows() if r["id"].startswith("always_"))     # Q2
    assert by_id["enterprise_link"]["kind"] == "link" and by_id["enterprise_link"]["needs_module"] == "enterprise"  # Q3
    assert [r["id"] for r in rows() if r["where"] == "app"] == ["app_fingerprint", "app_update_check", "app_update_github"]


def test_every_hub_row_key_is_a_helper_key_or_a_known_route():
    general, ops = helper_general_keys(), helper_ops()
    assert "web.lan" in general and "trust_enabled" in ops          # the two readers found what they read
    for r in rows():
        if "hub" not in r["where"].split():
            continue
        key = r["key"]
        if key.startswith("op:"):
            assert key[3:] in ops, (r["id"], key)
        elif key.startswith("link:"):
            assert key[5:] in LINK_TARGETS, (r["id"], key)
        elif key in PENDING_HELPER_KEYS:
            assert key not in general, f"{r['id']}: {key} is in GENERAL now; drop it from PENDING_HELPER_KEYS"
        else:
            assert key in general, (r["id"], key)


def test_app_rows_use_app_keys_and_hub_rows_do_not():
    for r in rows():
        if r["where"].split() == ["app"]:
            assert re.fullmatch(r"app:[a-z_]+", r["key"]), r["id"]
        elif "app" not in r["where"].split():
            assert not r["key"].startswith("app:"), r["id"]


def test_catalogue_keys_of_built_rows_exist():
    catalogue = json.loads(STRINGS.read_text(encoding="utf-8"))
    if "settings_group_security" not in catalogue:
        pytest.skip("settings_group_security is not in strings/en.json: the row texts land with the Hub page and app packages")
    missing = [f"{r['id']}: {r[name]}" for r in rows() if r["where"] for name in ("label", "explain", "warn")
               if name in r and r[name] not in catalogue]
    assert not missing, "\n".join(missing)


def test_generated_files_are_up_to_date():
    done = subprocess.run([sys.executable, "-I", str(BUILD), "--check"], capture_output=True, text=True, cwd=ROOT)
    assert done.returncode == 0, done.stderr
    for name in ("security_table.js", "SecurityTable.kt"):
        assert name in done.stdout, name


def test_the_javascript_rows_equal_the_table():
    text = (ROOT / "server" / "filament_kit" / "shared_static" / "security_table.js").read_text(encoding="utf-8")
    assert text.startswith("// Spoolwarden security table. GENERATED by build_tokens.py")
    found = re.findall(r'"id": "([a-z0-9_]+)"', text)
    assert found == [r["id"] for r in rows()]
