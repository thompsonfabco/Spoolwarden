"""The shared Security definition table (server/spoolwarden/security_table.xml) and what tokens/build_tokens.py makes of it.

The table holds one row per Security setting; the Hub page and the phone web app read shared_static/security_table.js and the
app reads ui/settings/SecurityTable.kt. These tests check the schema, the ids, the bounds, the keys and that the generated files
are up to date. A row with a `where` is built: its catalogue keys exist in strings/en.json, the `hub` rows are the rows the Hub
page marks with data-row, and the app rows use the keys of the app's Kotlin. A row with an empty `where` may name keys that are
not in the catalogue yet; the generated files write those as 0 (Kotlin) and null (JavaScript).
"""
import json
import re
import runpy
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "server" / "spoolwarden" / "security_table.xml"
HELPER = ROOT / "server" / "spoolwarden" / "helper"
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
CONTRACT_IDS = [  # the row ids the table must hold, in order
                "require_code", "code_tries", "trusted", "trusted_days", "setup_code_new", "lan", "hosts", "private_only", "mdns",
                "device_idle_days", "public_changes", "passphrase", "passphrase_required", "login_tries",
                "connector_days", "push", "backup_password", "auto_updates", "update_schedule", "app_fingerprint",
                "app_update_check", "app_update_github"]
LINK_TARGETS = {"backups", "features", "devices", "enterprise"}
# Keys the setup helper's GENERAL table does not know yet: the helper is an Enterprise-touched file, so its entries wait for
# the merge (LATER). A key listed here that the helper has learned fails, so the list shrinks to nothing.
PENDING_HELPER_KEYS: set[str] = set()


def rows():
    return [dict(el.attrib) for el in ET.parse(TABLE).getroot().findall("setting")]


def helper_general_keys():
    keys = set()
    for p in sorted(HELPER.rglob("*.py")):
        m = re.search(r"^GENERAL = \{(.*?)^\}", p.read_text(encoding="utf-8"), re.S | re.M)
        if m:
            keys.update(re.findall(r'^\s+"([a-z_.]+)":', m.group(1), re.M))
    return keys


def helper_ops():
    ops = set()
    for p in sorted(HELPER.rglob("*.py")):
        ops.update(re.findall(r'\bOpSpec\(\s*"([a-z_]+)"', p.read_text(encoding="utf-8")))
    return ops


def number(row, name):
    return int(row[name]) if name in row else None


def test_the_table_is_read_with_every_contract_id_in_order():
    ids = [r["id"] for r in rows()]
    assert ids[:len(CONTRACT_IDS)] == CONTRACT_IDS
    assert any(i.startswith("always_") for i in ids) and "enterprise" in ids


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
        assert set(r.get("needs_module", "web").split()) <= MODULES and r.get("needs_module") != "", r["id"]
        assert set(r["where"].split()) <= INTERFACES, r["id"]
        for name in ("label", "explain", "warn"):
            assert re.fullmatch(r"settings_(app_security|security|hub)_[a-z0-9_]+", r.get(name, "settings_security_x")), (r["id"], name)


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
    assert all(r["kind"] == "info" and r["where"] == "hub" and r["key"] == "" for r in rows() if r["id"].startswith("always_"))  # Q2
    assert by_id["enterprise"]["kind"] == "link" and by_id["enterprise"]["needs_module"] == "enterprise"  # Q3
    assert [r["id"] for r in rows() if r["where"] == "app"] == ["app_fingerprint", "app_update_check", "app_update_github"]


def test_every_hub_row_key_is_a_helper_key_or_a_known_route():
    general, ops = helper_general_keys(), helper_ops()
    assert "web.lan" in general and "trust_enabled" in ops          # the two readers found what they read
    for r in rows():
        if "hub" not in r["where"].split():
            continue
        key = r["key"]
        if key == "":
            assert r["kind"] == "info", r["id"]                       # a note ("Always on" line) has no key
        elif key.startswith("op:"):
            assert key[3:] in ops, (r["id"], key)
        elif key.startswith("link:"):
            assert key[5:] in LINK_TARGETS, (r["id"], key)
        elif key in PENDING_HELPER_KEYS:
            assert key not in general, f"{r['id']}: {key} is in GENERAL now; drop it from PENDING_HELPER_KEYS"
        else:
            assert key in general, (r["id"], key)


def test_the_installed_package_holds_the_table():
    project = (ROOT / "server" / "pyproject.toml").read_text(encoding="utf-8")
    data = re.search(r"^spoolwarden = \[(.*)\]$", project, re.M).group(1)
    assert f'"{TABLE.name}"' in data


def test_app_rows_use_app_keys_and_hub_rows_do_not():
    for r in rows():
        if r["where"].split() == ["app"]:
            assert re.fullmatch(r"app:[a-z_]+", r["key"]), r["id"]
        elif "app" not in r["where"].split():
            assert not r["key"].startswith("app:"), r["id"]


def test_catalogue_keys_of_built_rows_exist():
    catalogue = json.loads(STRINGS.read_text(encoding="utf-8"))
    missing = [f"{r['id']}: {r[name]}" for r in rows() if r["where"] for name in ("label", "explain", "warn")
               if r.get(name) and r[name] not in catalogue]
    assert not missing, "\n".join(missing)


def security_page():
    page = (ROOT / "server" / "spoolwarden" / "setup_static" / "setup_settings_system.js").read_text(encoding="utf-8")
    return page[page.index("const secRow"):page.index("function openCustomEntriesDialog")]


def page_always_keys():
    """The catalogue keys of the page's "Always on" lines, in order (SEC_ALWAYS)."""
    block = re.search(r"^const SEC_ALWAYS = \[(.*?)\];", security_page(), re.S | re.M).group(1)
    return re.findall(r'"(settings_security_always_[a-z_]+)"', block)


def test_the_always_rows_are_the_always_on_lines_of_the_hub_page():
    keys = page_always_keys()
    assert len(keys) == 13 and len(set(keys)) == 13, keys
    always = [r for r in rows() if r["group"] == "always"]
    assert [r["label"] for r in always] == keys
    assert [r["id"] for r in always] == [k.replace("settings_security_", "") for k in keys]
    assert all(r["id"].startswith("always_") for r in always) and all(r["group"] == "always" for r in rows() if r["id"].startswith("always_"))
    # the page sets each line's data-row from its key the same way
    assert '"data-row": k.replace(/^settings_security_/, "")' in security_page()


def test_the_hub_rows_are_the_rows_the_hub_page_marks():
    page = security_page()
    marked = set(re.findall(r'\), "([a-z_]+)"\)', page))               # the end of each secRow(element, "id") call
    marked |= {k.replace("settings_security_", "") for k in page_always_keys()}   # the "Always on" lines' data-row
    hub = {r["id"] for r in rows() if "hub" in r["where"].split()}
    assert hub == marked, (sorted(hub - marked), sorted(marked - hub))


def test_the_app_rows_use_the_keys_the_app_uses():
    # The app's Security page draws the app rows from the table (label and explanation are the row's own) and binds each.
    kotlin = ROOT / "android/app/src/main/java/com/thompsonfabco/spoolwarden/ui/settings"
    page = (kotlin / "SecuritySettings.kt").read_text(encoding="utf-8")
    for drawn in ("SECURITY_TABLE.filter { it.app }", "stringResource(row.label)", "stringResource(row.explain)"):
        assert drawn in page, drawn
    app = [r for r in rows() if "app" in r["where"].split()]
    assert app
    for r in app:
        name = "".join(part.capitalize() for part in r["id"].split("_"))
        assert f"SecurityId.{name} ->" in page, r["id"]


def test_a_catalogue_key_missing_from_en_json_is_written_as_zero_and_null():
    catalogue = json.loads(STRINGS.read_text(encoding="utf-8"))
    build = runpy.run_path(str(BUILD))
    label = "settings_security_not_built_label"    # every row of the table is built: the unbuilt one is made up here
    row = {"id": "not_built", "key": "security.not_built", "kind": "bool", "group": "changes", "label": label, "where": ""}
    assert label not in catalogue
    js_row = build["generate_security_js"]([row], catalogue)
    assert '"label": null' in js_row and label not in js_row
    kt_row = build["generate_security_kt"]([row], catalogue)
    assert "SecurityId.NotBuilt" in kt_row and "R.string." not in kt_row
    kt = (ROOT / "android/app/src/main/java/com/thompsonfabco/spoolwarden/ui/settings/SecurityTable.kt").read_text(encoding="utf-8")
    used = set(re.findall(r"R\.string\.([a-z0-9_]+)", kt))
    assert used and used <= set(catalogue), sorted(used - set(catalogue))


def test_generated_files_are_up_to_date():
    done = subprocess.run([sys.executable, "-I", str(BUILD), "--check"], capture_output=True, text=True, cwd=ROOT)
    assert done.returncode == 0, done.stderr
    for name in ("security_table.js", "SecurityTable.kt"):
        assert name in done.stdout, name


def test_the_javascript_rows_equal_the_table():
    text = (ROOT / "server" / "spoolwarden" / "shared_static" / "security_table.js").read_text(encoding="utf-8")
    assert text.startswith("// Spoolwarden security table. GENERATED by build_tokens.py")
    found = re.findall(r'"id": "([a-z0-9_]+)"', text)
    assert found == [r["id"] for r in rows()]


def typed(row, name):
    """The value the generated files must carry: a number for an int row ("nonzero" stays text), true or false for a bool
    row's default and lowers, else the text."""
    v = row.get(name)
    if v is None:
        return None
    if row["kind"] == "int" and name in ("default", "min", "max", "off", "lowers"):
        return v if name == "lowers" and v == "nonzero" else int(v)
    if row["kind"] == "bool" and name in ("default", "lowers"):
        return {"true": True, "false": False}[v]
    return v


def test_the_javascript_values_equal_the_table():
    text = (ROOT / "server" / "spoolwarden" / "shared_static" / "security_table.js").read_text(encoding="utf-8")
    generated = [json.loads(m) for m in re.findall(r"^  Object\.freeze\((\{.*\})\),$", text, re.M)]
    catalogue = json.loads(STRINGS.read_text(encoding="utf-8"))
    assert len(generated) == len(rows())
    for row, js in zip(rows(), generated):
        assert set(js) == set(row), row["id"]
        for name in row:
            if name in ("where", "needs_module"):
                want = row[name].split()
            elif name in ("label", "explain", "warn"):
                want = row[name] if row[name] in catalogue else None
            else:
                want = typed(row, name)
            assert js[name] == want and type(js[name]) is type(want), (row["id"], name, js[name], want)


def test_the_kotlin_values_equal_the_table():
    kt = (ROOT / "android/app/src/main/java/com/thompsonfabco/spoolwarden/ui/settings/SecurityTable.kt").read_text(encoding="utf-8")
    # a listOf(...) holds ", " itself: it is read as one field
    generated = [re.findall(r"listOf\([^)]*\)|[^,\s][^,]*", m) for m in re.findall(r"^    SecurityRow\((.*)\),$", kt, re.M)]
    catalogue = json.loads(STRINGS.read_text(encoding="utf-8"))
    assert len(generated) == len(rows())

    def kt_value(v):
        return "null" if v is None else str(v).lower() if isinstance(v, bool) else str(v)

    for row, f in zip(rows(), generated):
        assert len(f) == 20, row["id"]
        assert f[1] == json.dumps(row["key"]) and f[15] == json.dumps(row.get("enterprise", "")), row["id"]
        assert f[4] == (kt_value(typed(row, "default")) if row["kind"] == "bool" else "null"), row["id"]
        assert f[5] == (kt_value(typed(row, "default")) if row["kind"] == "int" else "null"), row["id"]
        for i, name in ((6, "min"), (7, "max"), (8, "off")):
            assert f[i] == kt_value(typed(row, name)), (row["id"], name)
        lowers = typed(row, "lowers")
        assert f[9] == ("null" if lowers is None else "-1" if lowers == "nonzero" else str(int(lowers))), (row["id"], f[9])
        for i, name in ((10, "label"), (11, "explain"), (12, "warn")):
            assert f[i] == (f"R.string.{row[name]}" if row.get(name) in catalogue else "0"), (row["id"], name)
        modules = row.get("needs_module", "").split()
        assert f[14] == ("listOf(" + ", ".join("SecurityModule." + m.capitalize() for m in modules) + ")" if modules else "emptyList()"), row["id"]
        assert f[16:] == [str(i in row["where"].split()).lower() for i in ("hub", "cli", "web", "app")], row["id"]
