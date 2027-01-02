"""Offline examples for the Hub policy. No application imports."""
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import unittest

import hub


class HubRules(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.policy = {
            "owners": {},
            "directions": {"Core": [], "Inventory": ["Core"], "Print": ["Core", "Inventory"], "Data": []},
            "exports": {"spoolwarden.inventory_port": ["inventory_provider"]},
            "plugins": {}, "bindings": {},
        }
        self.write("inventory_port.py", "Inventory", "def inventory_provider(): pass\n")
        self.write("caller.py", "Print", "")

    def write(self, relative, owner, content):
        path = f"{hub.ROOT}/{relative}"
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
        if owner:
            self.policy["owners"][path] = owner

    def findings(self, *records):
        return "\n".join(hub.check(self.root, self.policy, list(records)))

    def test_public_port_and_internal_helper(self):
        self.write("helper.py", "Print", "def local(): pass")
        self.write("caller.py", "Print", "from .inventory_port import inventory_provider as provider\n"
                                        "from .helper import local\n")
        self.assertEqual("", self.findings())

    def test_private_extension_and_stale_record(self):
        legacy = dict(file=f"{hub.ROOT}/caller.py", line=1, column=1, owners="Print>Inventory",
                      rule="private", site="from:spoolwarden.inventory_port:_old:spoolwarden.inventory_port as _old",
                      risk="internal API drift", priority="P2")
        first = "from .inventory_port import _old\n"
        self.write("caller.py", "Print", first)
        self.assertEqual("", self.findings(legacy))
        self.write("caller.py", "Print", first + "from .inventory_port import _other\n")
        self.assertIn("caller.py:2:1: private", self.findings(legacy))
        self.write("caller.py", "Print", first * 2)
        self.assertIn("caller.py:2:1: private", self.findings(legacy))
        self.write("caller.py", "Print", "")
        self.assertIn("stale exception", self.findings(legacy))

    def test_private_use_through_module_alias(self):
        self.write("caller.py", "Print", "from . import inventory_port as port\nport._lock()\n")
        self.assertIn("caller.py:2:1: private-use", self.findings())

    def test_forbidden_direction_even_for_public_port(self):
        self.write("consumer.py", "Core", "from spoolwarden.inventory_port import inventory_provider\n")
        self.assertIn("direction Core>Inventory", self.findings())

    def test_lazy_cycle_among_siblings(self):
        self.write("caller.py", "Print", "def f():\n    from . import other\n")
        self.write("other.py", "Print", "from . import caller\n")
        self.assertIn("caller.py:2:5: cycle", self.findings())

    def test_unknown_owner_and_unresolved_relative_target(self):
        self.write("new.py", None, "pass")
        self.write("caller.py", "Print", "from .missing import unknown\n")
        self.assertIn("new.py:1: undeclared owner", self.findings())
        self.assertIn("undeclared internal module", self.findings())

    def test_dynamic_alias(self):
        self.write("caller.py", "Print", "from importlib import import_module as resolve\nresolve(key)")
        self.assertIn("caller.py:2:1: dynamic", self.findings())

    def test_both_store_paths_and_sql_files(self):
        self.write("inventory_database.py", "Inventory", "pass")
        self.write("enterprise/store/repos/users.py", "Data", "pass")
        self.write("caller.py", "Print", "from .inventory_database import NativeInventory\n"
                                        "from .enterprise.store.repos import users\n"
                                        "cur.execute(query)\ntext = 'DELETE FROM identity.users'\n")
        self.write("migration.sql", "Data", "-- comment\nUPDATE identity.users SET active = false;")
        result = self.findings()
        self.assertIn("owner-bypass Print>Inventory", result)
        self.assertIn("owner-bypass Print>Data", result)
        for site in ("caller.py:3:1", "caller.py:4:8", "migration.sql:2:1"):
            self.assertIn(site + ": sql", result)

    def test_descriptor_contract(self):
        self.policy["plugins"]["example"] = ["server"]
        self.policy["bindings"]["example"] = {}
        path = "plugins/example/plugin.py"
        self.write(path, "Print", "META = ModuleMeta(name='example', depends=('server',))")
        self.assertEqual("", self.findings())
        self.write(path, "Print", "META = ModuleMeta(name='example', depends=('unlisted',))")
        self.assertIn("plugin.py:1: undeclared", self.findings())
        self.write(path, "Print", "META = ModuleMeta(name='example', depends=make_deps())")
        self.assertIn("dynamic plugin", self.findings())


    def test_scoped_implementation_access(self):
        self.write("repo.py", "Data", "class Repo: pass\n")
        body = ("def consume(c):\n    from .repo import (\n        Repo as Build,\n    )\n"
                "    Build(c)\n")
        imported = dict(file=f"{hub.ROOT}/caller.py", line=2, column=5, owners="Print>Data",
                        consumer="consume", rule="direction+owner-bypass", site="from:spoolwarden.repo:Repo:spoolwarden.repo as Build",
                        risk="storage authority", priority="P1")
        usage = dict(imported, line=5, rule="private-use", site="spoolwarden.repo:Repo:Build()")
        self.write("caller.py", "Print", "\n" + body + "    def local(Build):\n        Build(c)\n")
        self.assertEqual("", self.findings(imported, usage))
        self.write("caller.py", "Print", body + "    Build(c)\n")
        self.assertIn("caller.py:6:5: private-use", self.findings(imported, usage))
        self.write("caller.py", "Print", body.replace("consume", "other"))
        self.assertIn("stale exception", self.findings(imported, usage))

    def test_grouping_cannot_hide_new_member(self):
        self.write("repo.py", "Data", "def open_stores(): pass\n")
        record = dict(file=f"{hub.ROOT}/caller.py", line=1, column=1, owners="Print>Data",
                      rule="direction+owner-bypass", site="from:spoolwarden:repo:spoolwarden.repo as store",
                      risk="storage authority", priority="P1")
        self.write("caller.py", "Print", "from . import repo as store\n(store).open_stores()\n")
        self.assertIn("(store).open_stores()", self.findings(record))

    def test_public_reexport_and_repeated_calls(self):
        self.write("impl.py", "Inventory", "def make(): pass")
        self.write("inventory_port.py", "Inventory", "from .impl import make as inventory_provider")
        self.write("caller.py", "Print", "from .inventory_port import inventory_provider as get\nget()\nget()")
        self.assertEqual("", self.findings())
        self.write("inventory_port.py", "Inventory", "from .impl import make")
        self.assertIn("missing public symbol inventory_provider", self.findings())

    def test_owner_local_queries_and_foreign_access(self):
        self.policy["resources"] = {"Print": ["production.control"], "Inventory": ["spool"]}
        self.policy["repositories"] = {
            "spoolwarden.prod": {"owner": "Print", "select": ["production.control"]},
            "spoolwarden.home": {"owner": "Inventory", "select": ["spool"]},
        }
        self.write("prod.py", "Data", "")
        self.write("home.py", "Inventory", "")
        for file, owner, own, other in (("prod.py", "Data", "production.control", "spool"),
                                        ("home.py", "Inventory", "spool", "production.control")):
            self.write(file, owner, f'cur.execute("SELECT id FROM {own} WHERE id = ?", (key,))')
            self.assertEqual("", self.findings())
            for query in (f"SELECT id FROM {other}", f"DELETE FROM {own}",
                          f"SELECT id FROM {own} UNION SELECT id FROM {other}"):
                self.write(file, owner, f'cur.execute(\n    "{query}"\n)')
                self.assertIn(f"{file}:1:1: sql", self.findings())
            self.write(file, owner, "cur.execute(statement)")
            self.assertIn("sql", self.findings())
            self.write(file, owner, "")

    def test_finite_table_and_loader_inputs(self):
        self.policy["resources"] = {"Inventory": ["spool"]}
        for source in ("home", "enterprise"):
            self.policy["sources"] = {"spoolwarden.caller": {
                "_KINDS": dict(line=1, owner="Inventory", value=[["spool", None]], resources=["spool"])}}
            query = f"cur.execute(f'SELECT id FROM {source}.{{table}}')"
            base = "_KINDS = (('spool', None),)\nfor table, parent in _KINDS:\n    " + query
            self.write("caller.py", "Print", base)
            sql = dict(file=f"{hub.ROOT}/caller.py", line=3, column=5, owners="Print>Data",
                       rule="sql", site=hashlib.sha256(query.encode()).hexdigest()[:24],
                       risk="storage authority", priority="P1")
            self.assertEqual("", self.findings(sql))
            self.write("caller.py", "Print", base.replace("spool", "session"))
            self.assertIn("undeclared supplier _KINDS", self.findings(sql))
        self.write("hardware.py", "Inventory", "")
        self.policy["sources"] = {"spoolwarden.caller": {
            "ASSETS": dict(line=1, owner="Inventory", value=[["file", "spoolwarden.hardware"]],
                           targets=["spoolwarden.hardware"]),
            "GROUP": dict(line=2, owner="Core", value="plugins")}}
        source = "ASSETS = (('file', 'spoolwarden.hardware'),)\nGROUP = 'plugins'\nentry_points(group=GROUP)"
        known = dict(file=f"{hub.ROOT}/caller.py", line=3, column=1, owners="Print>Core", rule="dynamic",
                     site="entry_points(group=GROUP)", risk="runtime loading", priority="P1")
        self.write("caller.py", "Print", source)
        self.assertEqual("", self.findings(known))
        for before, after in (("hardware", "other"), ("plugins", "changed")):
            self.write("caller.py", "Print", source.replace(before, after))
            self.assertIn("undeclared supplier", self.findings(known))
        self.write("caller.py", "Print", source)
        self.policy["owners"].pop(f"{hub.ROOT}/hardware.py")
        self.assertIn("unknown loader target", self.findings(known))

    def test_deferred_global_import(self):
        self.write("repo.py", "Inventory", "class NativeInventory: pass\n")
        record = dict(file=f"{hub.ROOT}/caller.py", line=1, column=1, owners="Print>Inventory",
                      rule="private", site="from:spoolwarden.repo:NativeInventory:spoolwarden.repo as NativeInventory",
                      risk="implementation access", priority="P1")
        imported = "from .repo import NativeInventory\n"
        extra = "def extra(store): return NativeInventory(store)\n"
        for source in (extra + imported, imported + extra):
            self.write("caller.py", "Print", source)
            self.assertIn("private-use Print>Inventory", self.findings(record))
            self.assertIn("in extra", self.findings(record))
        for body in ("def extra(NativeInventory): return NativeInventory()",
                     "def extra():\n    NativeInventory = local\n    return NativeInventory()",
                     "def extra(value=NativeInventory): return value"):
            self.write("caller.py", "Print", body + "\n" + imported)
            self.assertEqual("", self.findings(record))
        self.write("caller.py", "Print", imported + "def extra(value=NativeInventory): return value")
        self.assertIn("private-use", self.findings(record))

    def test_nested_revocation_import_after_definition(self):
        self.policy["directions"]["Enterprise"] = ["Data"]
        self.write("sessions.py", "Data", "def delete_user_sessions(tx, user_id): pass\n")
        source = """def ldap_sync_apply():
    def _revoke(tx, user_id):
        sessions_repo.delete_user_sessions(tx, user_id)
    from . import sessions as sessions_repo
    return _revoke
"""
        imported = dict(file=f"{hub.ROOT}/caller.py", line=4, column=5, owners="Enterprise>Data",
                        rule="owner-bypass", site="from:spoolwarden:sessions:spoolwarden.sessions as sessions_repo",
                        risk="storage authority", priority="P1", consumer="ldap_sync_apply")
        use = dict(imported, line=3, column=9, rule="private-use", consumer="ldap_sync_apply._revoke",
                   site="spoolwarden.sessions:sessions:sessions_repo.delete_user_sessions()",
                   risk="implementation access")
        self.write("caller.py", "Enterprise", source)
        self.assertEqual("", self.findings(imported, use))
        call = "        sessions_repo.delete_user_sessions(tx, user_id)\n"
        self.write("caller.py", "Enterprise", source.replace(call, call * 2))
        self.assertEqual("server/spoolwarden/caller.py:4:9: private-use Enterprise>Data "
                         "spoolwarden.sessions:sessions:sessions_repo.delete_user_sessions() "
                         "in ldap_sync_apply._revoke", self.findings(imported, use))
        self.write("caller.py", "Enterprise", source.replace(call, "        pass\n"))
        self.assertIn("stale exception private-use", self.findings(imported, use))

    def test_discovery_arguments(self):
        self.policy["loader_arguments"] = hub.load(hub.POLICY / "policy.json")["loader_arguments"]
        self.write("finder.py", "Print", "def discover_plugins(): pass")
        prefix = "from .finder import discover_plugins as find\n"
        for call in ("find()", "find('spoolwarden.plugins')", "find(package_name='spoolwarden.plugins')",
                     "discover_plugins(include_entry_points=False)", "hardware_feed(fetcher, rel)"):
            self.write("caller.py", "Print", prefix + call)
            self.assertEqual("", self.findings())
        for call in ("find('spoolwarden.enterprise.store')", "find(package_name=unknown)",
                     "discover_plugins(package_name='spoolwarden.enterprise.store')",
                     "plugins.discover_plugins(*args)", "find(**options)",
                     "hardware_feed(fetcher, rel, asset)", "hardware_feed(fetcher, rel, asset=foreign)"):
            self.write("caller.py", "Print", prefix + call)
            self.assertIn("unapproved", self.findings())

    def test_identifier_authority(self):
        policy = hub.load(hub.POLICY / "policy.json")
        name = "spoolwarden.enterprise.store.inventory_repo.records"
        policy["repositories"][name]["table_arguments"] = {"PostgresRepository.count": "kind"}
        self.assertEqual([], list(hub.repository_errors(policy)))
        repo = policy["repositories"][name]
        for field, bad in (("identifier_schema", "identity"), ("identifier_schema", None),
                           ("table_arguments", []), ("table_arguments", {}),
                           ("table_arguments", {"PostgresRepository.count": "unknown"}),
                           ("table_arguments", {"*": "kind"}), ("select", ["identity.app_user"]),
                           ("delete", ["inventory.spool"])):
            with self.subTest(field=field, bad=bad):
                changed = dict(policy, repositories={name: {**repo, field: bad}})
                self.assertIn(field, "\n".join(hub.repository_errors(changed)))
        for field in ("identifier_schema", "table_arguments"):
            partial = {k: v for k, v in repo.items() if k != field}
            changed = dict(policy, repositories={name: partial})
            self.assertIn(field, "\n".join(hub.repository_errors(changed)))
        source = """def _table(kind):
    if kind not in _PARENT:
        raise ValueError()
    return sql.Identifier("inventory", kind)
class PostgresRepository:
    def count(self, kind):
        return sql.SQL("SELECT count(*) FROM {}").format(_table(kind))
"""
        def findings(text):
            errors = []
            hub.identifier_paths(name, "records.py", hub.Source(text, "records.py"), policy, errors)
            return "\n".join(errors)

        self.assertEqual("", findings(source))
        for replacement in ('"identity", kind', '"identity", "app_user"', '"inventory", "vendor"', 'unknown'):
            self.assertIn("identifier", findings(source.replace('"inventory", kind', replacement)))
        self.assertIn("kind guard", findings(source.replace("not in", "in")))
        for value in ('sql.Identifier("identity", "app_user")', "other", "_table(child)"):
            self.assertIn("table argument", findings(source.replace(".format(_table(kind))", f".format({value})")))
        # Exercise the combined policy through check(), including the template
        # marker, its approved supplier and a new literal owner-local read.
        module = "spoolwarden.caller"
        self.policy["repositories"] = {module: repo}
        self.policy["sources"] = {module: policy["sources"][name]}
        mapping = "_PARENT = " + repr(policy["sources"][name]["_PARENT"]["value"])
        template = '"SELECT count(*) FROM {}"'
        marker = dict(file=f"{hub.ROOT}/caller.py", line=8,
                      column=source.splitlines()[-1].index(template) + 1,
                      owners="Data>Data", consumer="PostgresRepository.count", rule="sql",
                      site=hashlib.sha256(template.encode()).hexdigest()[:24],
                      risk="storage authority", priority="P1")
        self.policy["schema_owners"] = policy["schema_owners"]
        self.policy["resources"] = policy["resources"]
        self.write("caller.py", "Data", mapping + "\n" + source + 'cur.execute("SELECT id FROM inventory.spool")')
        self.assertEqual("", self.findings(marker))
        self.policy["repositories"][module] = dict(repo, selct=["inventory.spool"])
        self.assertIn("for selct", self.findings(marker))
        self.policy["repositories"][module] = {k: v for k, v in repo.items() if k != "table_arguments"}
        self.assertIn("invalid table_arguments", self.findings(marker))

    def test_plugin_graph_cycle(self):
        for name, other in (("one", "two"), ("two", "one")):
            self.policy["plugins"][name] = [other]
            self.policy["bindings"][name] = {}
            self.write(f"plugins/{name}/plugin.py", "Print",
                       f"META = ModuleMeta(name='{name}', depends=('{other}',))")
        self.assertIn("plugin cycle", self.findings())


class CurrentHub(unittest.TestCase):
    def test_sql_fingerprint_display(self):
        raw = bytes(range(12))
        self.assertEqual(raw.hex(), hub.sql_fingerprint(raw.hex(":")))
        for bad in (raw.hex(), raw[:-1].hex(":"), raw.hex(":").upper(), raw.hex(":") + ":00", None):
            with self.subTest(site=bad), self.assertRaises(ValueError):
                hub.sql_fingerprint(bad)

    def test_historical_references(self):
        policy = hub.load(hub.POLICY / "policy.json")
        legacy = hub.load(hub.POLICY / "exceptions.json")
        for value in (policy, legacy):
            self.assertNotIn("[[ref:", repr(value))
        for row in legacy:
            if row["rule"] == "sql":
                self.assertRegex(row["site"], r"^[0-9a-f]{24}$")

    def test_current_production_declarations(self):
        policy = hub.load(hub.POLICY / "policy.json")
        legacy = hub.load(hub.POLICY / "exceptions.json")
        findings = hub.check(Path(__file__).resolve().parents[2], policy, legacy)
        self.assertFalse(findings, "\n".join(findings[:20]))
