"""Discovery controls use a disposable source tree and never import the product."""
import ast
from pathlib import Path
import tempfile
import unittest

import surfaces


class SurfaceControls(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.policy = surfaces.read_policy(surfaces.HERE / "surfaces")[0]
        self.web = "server/spoolwarden/web/static/main.js"
        self.hub = "server/spoolwarden/api/routes.py"
        self.policy.update(inputs={self.web: "Web"}, opaque=[], exports={"constants.js": ["n"]})
        self.write(self.web, 'fetch("/api/sample")')
        self.write(self.hub, 'route("GET", "/api/sample")')
        self.witnesses = [["Web", "Hub", "sample", self.web, "fetch", self.hub, 'route("GET", "/api/sample")']]
        self.contracts = {self.web: {"request": ["/api/sample"], "protocol": ["api/sample"],
                                     "dispatch": ['fetch("/api/sample"']}}
        self.exceptions = []

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def audit(self):
        return surfaces.check(self.root, self.policy, self.contracts, self.exceptions, {}, self.witnesses)

    def reject(self, fragment):
        errors, _ = self.audit()
        self.assertTrue(any(fragment in e for e in errors), errors)

    def test_qualification_environment_read(self):
        path = "tools/qualification/fixtures.py"
        token = 'environ["SYSTEMROOT"]'
        line = 'root = os.' + token
        self.write("tests/test_pre010_fixtures.py", line)
        self.assertEqual(self.audit()[0], [])
        self.write(path, line)
        self.reject(f"{path}:1:11 Tooling undeclared config: {token}")
        self.policy["inputs"][path] = "Tooling"
        self.reject("Tooling undeclared config")
        self.contracts[path] = {"config": [token]}
        self.assertEqual(self.audit()[0], [])
        self.write(path, line + "\n" + line)
        self.reject(f"{path}:2:11 Tooling undeclared config")
        self.write(path, line.replace("SYSTEMROOT", "OTHER"))
        self.reject('undeclared config: environ["OTHER"]')
        self.reject(f"stale config declaration x1: {token}")
        self.write(path, "pass")
        self.reject(f"stale config declaration x1: {token}")

    def test_qualification_input_identity(self):
        path = "tools/qualification/contracts.py"
        self.write(path, 'names = ["Spoolwarden 7 PETG.ini", "EXPORT.json"]')
        self.policy["inputs"][path] = "Tooling"
        self.contracts[path] = {"format": ["PETG.ini", "EXPORT.json"]}
        self.assertEqual(self.audit()[0], [])
        self.contracts[path]["format"].pop()
        self.reject("undeclared format: EXPORT.json")
        self.contracts[path]["format"].append("EXPORT.json")
        self.policy["inputs"][path] = "Hub"
        self.reject(f"{path}: missing input or changed owner Hub")
        self.policy["inputs"][path] = "Tooling"
        (self.root / path).unlink()
        self.reject(f"{path}: missing declared input")
        self.reject(f"{path}: missing input or changed owner Tooling")

    def test_qualification_duplicate_key(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = "tools/qualification/fixtures.py"
            (folder / "policy.json").write_text(
                '{"inputs":{"%s":"Tooling","%s":"Tooling"}}' % (path, path), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate declaration"):
                surfaces.read_policy(folder)

    def test_qualification_plugin_fragment(self):
        path = "tools/qualification/impact.py"
        self.write(path, 'item = f"{hub.ROOT}/plugins/{key}/plugin.py"')
        self.policy["inputs"][path] = "Tooling"
        self.reject("Tooling undeclared request: /plugins/")
        self.contracts[path] = {"request": ["/plugins/"]}
        self.assertEqual(self.audit()[0], [])
        self.write(path, 'item = f"{hub.ROOT}/plugins/new/{key}/plugin.py"')
        self.reject("Tooling undeclared request: /plugins/new/")

    def test_qualification_literal_path_and_read_counts(self):
        path = "tools/qualification/mutations.py"
        source = "server/spoolwarden/plugins/print_management/permissions.py"
        self.write(path, f'paths = ("{source}",\n)\na = p.read_bytes() or q.read_bytes()')
        self.policy["inputs"][path] = "Tooling"
        self.contracts[path] = {
            "asset": [source],
            "internal": [source + '",'],
            "request": ["/plugins/print_management/permissions.py"],
            "binding": ["read_bytes(", "read_bytes("],
        }
        self.assertEqual(self.audit()[0], [])
        self.contracts[path]["binding"].pop()
        self.reject("undeclared binding: read_bytes(")
        self.contracts[path]["internal"] = [source]
        self.reject('undeclared internal: ' + source + '",')

    def test_qualification_tooling_owners(self):
        policy, *_ = surfaces.read_policy(surfaces.HERE / "surfaces")
        names = ("admission", "combinations", "contracts", "evidence", "fixtures",
                 "impact", "measurement", "mutations", "plan", "qualification", "replay", "shards")
        paths = [f"tools/qualification/{name}.py" for name in names] + ["tools/recovery/recovery.py"]
        for path in paths:
            self.assertEqual(policy["inputs"][path], "Tooling")
            self.policy["inputs"][path] = "Tooling"
            self.write(path, "pass")
        self.assertEqual(self.audit()[0], [])
        for path in paths:
            with self.subTest(path=path):
                self.policy["inputs"][path] = "Hub"
                self.reject(f"{path}: missing input or changed owner Hub")
                self.policy["inputs"][path] = "Tooling"
                (self.root / path).unlink()
                self.reject(f"{path}: missing input or changed owner Tooling")
                self.write(path, "pass")

    def test_qualification_reviewed_occurrences(self):
        _, contracts, *_ = surfaces.read_policy(surfaces.HERE / "surfaces")
        samples = {
            "contracts": 'names = ["Spoolwarden 7 PETG.ini", "EXPORT.json"]',
            "evidence": 'data = files["request.json"]\nsource = "request.json"',
            "fixtures": 'system = os.environ["SYSTEMROOT"]',
            "impact": 'path = f"{base}/plugins/{key}/plugin.py"',
            "measurement": 'shares = {}  # original cells.csv class codes',
            "mutations": (
                'cases = (\n'
                '    "server/spoolwarden/plugins/print_management/permissions.py",\n'
                '    "server/spoolwarden/bridge/settlement.py",\n'
                '    "pc-sync/sw_sync/sync_io.py", "5d300b20fd298bbc0adaeb8d802e4f09a4656684", 444,\n'
                ')\n' + 'a = path.read_bytes()\n' * 4 + 'path.write_bytes(changed)'
            ),
            "plan": 'text = path.read_text(encoding="utf-8")',
            "shards": 'data = source.read_bytes()',
        }
        for name, text in samples.items():
            path = f"tools/qualification/{name}.py"
            self.write(path, text)
            self.policy["inputs"][path] = "Tooling"
            self.contracts[path] = contracts[path]
        self.assertEqual(self.audit()[0], [])
        for name, text in samples.items():
            with self.subTest(name=name):
                path = f"tools/qualification/{name}.py"
                self.write(path, "pass")
                self.reject(f"{path}: stale ")
                self.write(path, text)
        self.write("tools/qualification/evidence.py", 'data = files["request.json"]')
        self.reject("stale format declaration x1: request.json")
        self.write("tools/qualification/measurement.py", "# cells.csv")
        self.reject("stale format declaration x1: cells.csv")
        self.write("tools/qualification/plan.py", 'text = path.read_text(encoding="ascii")')
        self.reject('undeclared binding: read_text(encoding="ascii"')
        self.write("tools/qualification/shards.py", "a = p.read_bytes() + q.read_bytes()")
        self.reject("undeclared binding: read_bytes(")
        self.write("tools/qualification/mutations.py", samples["mutations"].replace("changed", "content"))
        self.reject("undeclared binding: write_bytes(content")
        self.reject("stale binding declaration x1: write_bytes(changed")

    def test_allowed_contract_and_local_code(self):
        self.write("pc-sync/sw_sync/helper.py", "from pathlib import Path")
        errors, edges = self.audit()
        self.assertEqual(errors, [])
        self.assertIn(("Web", "Hub", "/api/sample"), edges)

    def test_public_shared_module(self):
        self.write("server/spoolwarden/shared_static/constants.js", "export const n = 1")
        self.write("server/spoolwarden/web/static/next.js", 'import {n} from "./shared/constants.js"')
        self.assertEqual(self.audit()[0], [])

    def test_existing_public_route_at_new_site(self):
        self.witnesses[0][4] = 'fetch("/api/sample")'
        self.write("server/spoolwarden/web/static/other.js", 'fetch("/api/sample")')
        self.assertEqual(self.audit()[0], [])

    def test_changed_provider(self):
        self.write(self.hub, 'route("POST", "/api/sample")')
        self.reject("missing witness")

    def test_missing_consumer(self):
        (self.root / self.web).unlink()
        self.assertRaises(FileNotFoundError, self.audit)

    def test_unknown_product(self):
        self.write("other/run.py", "pass")
        self.reject("unmapped owner")

    def test_owner_change(self):
        self.policy["inputs"][self.web] = "Hub"
        self.reject("changed owner")

    def test_reverse_cycle(self):
        self.witnesses.append(["Hub", "Web", "back", self.hub, "route", self.web, "fetch"])
        self.reject("forbidden direction")
        self.reject("cycle")

    def test_indirect_access(self):
        for path, expression, kind in [
            ("pc-sync/sw_sync/x.py", 'importlib.import_module(name)', "dispatch"),
            ("station/panel/src/x.cpp", '#include "../../reader/src/secret.h"', "link"),
            ("reader/src/x.cpp", 'joinUrl(base, "new")', "dispatch"),
            ("clients/x.py", 'x = os.getenv("UNDECLARED")', "config"),
            ("integrations/x.py", 'path = "secrets.xml"', "format"),
            ("android/app/X.kt", 'stringPreferencesKey("new")', "binding"),
            ("install/systemd/new.service", "ExecStart=/bin/new", "package"),
            ("tools/make_release.sh", "cp android/app/new .", "asset"),
            ("web-shared/x.js", 'new CustomEvent("other")', "dispatch"),
        ]:
            with self.subTest(path=path):
                self.write(path, expression)
                self.reject("undeclared " + kind)
                (self.root / path).unlink()

    def test_private_and_data(self):
        self.write("clients/main.py", "import os, spoolwarden.enterprise.store")
        self.reject("clients/main.py:1 Clients private import")
        self.write("android/app/Main.kt", 'query("DELETE FROM inventory")')
        self.reject("direct data access")
        self.write("pc-sync/sw_sync/main.py", "from ...server import private")
        self.reject("private relative import")

    def test_exact_legacy_site_only(self):
        path = "install/old.py"
        line = "from spoolwarden import config"
        self.write(path, line)
        self.exceptions.append(dict(path=path, line=1, site=line, kind="internal", token=line,
                                    owner="Installer", provider="Hub", priority="P1", risk="schema coupling"))
        self.assertEqual(self.audit()[0], [])
        self.write(path, line + "\n" + line)
        self.reject("old.py:2")
        self.write(path, "pass")
        self.reject("stale exception")

    def test_shared_delivery_drift(self):
        self.write("web-shared/x.js", "const value = 1")
        self.write("server/spoolwarden/shared_static/x.js", "const value = 2")
        self.reject("different shared delivery")

    def test_missing_dynamic_and_stale(self):
        self.write(self.web, 'fetch("/api/new")')
        self.reject("undeclared request")
        self.reject("stale dispatch")

    def test_duplicate_policy_key(self):
        self.assertRaises(ValueError, surfaces.unique, [("Web", 1), ("Web", 2)])


    def test_new_named_alias_and_missing_or_private_export(self):
        provider = "server/spoolwarden/shared_static/constants.js"
        self.write(provider, "const local = 3;\nexport {local as n};\nexport const _private = 7;")
        other = "server/spoolwarden/web/static/alias.js"
        self.write(other, 'import {n as delay} from "./shared/constants.js";')
        self.assertEqual([], self.audit()[0])
        for name in ("_private", "UNKNOWN_PUBLIC_EXPORT", "local"):
            with self.subTest(name=name):
                self.write(other, 'import {' + name + ' as n} from "./shared/constants.js";')
                self.reject("unavailable or private shared export")
        self.write(other, 'import {n} from "./shared/constants.js";')
        self.write(provider, "const n = 3;")
        self.reject("unavailable or private shared export")

    def test_aliased_loader(self):
        source = "pc-sync/sw_sync/bridge.py"
        self.write(source, 'from importlib import import_module as load\nload("math")')
        self.assertEqual([], self.audit()[0])
        for line in ('from importlib import import_module as load\nload("spoolwarden.enterprise.store")',
                     'import importlib as lib\nlib.import_module("spoolwarden.enterprise.store")',
                     'from builtins import __import__ as get\nget("spoolwarden.enterprise.store")'):
            with self.subTest(line=line):
                self.write(source, line)
                self.reject("private import spoolwarden.enterprise.store")
        self.write(source, "from importlib import import_module as load\nload(name)")
        self.reject("unresolved dynamic import")

    def test_post_witness_excludes_read(self):
        sheet = 'api(' + chr(96) + 'spools/' + chr(36) + '{id}' + chr(96)
        self.witnesses[0][4] = sheet + ', { body: { gross: value, dry_run: dry } })'
        self.write(self.web, sheet + ")")
        self.reject("missing witness")


class SyncBindings(unittest.TestCase):
    def setUp(self):
        self.spec = surfaces.read_policy(surfaces.HERE / "surfaces")[-1]
        self.folder = surfaces.ROOT / "pc-sync/sw_sync"
        self.registry = (self.folder / "sync_slicers.py").read_text(encoding="utf-8")

    def registry_errors(self, source):
        errors = []
        surfaces.check_registry(ast.parse(source), self.spec["adapters"], "sync_slicers.py", errors)
        return errors

    def test_real_registry_and_contracts(self):
        errors = []
        surfaces.sync_contracts(surfaces.ROOT, self.spec, errors, lambda *args: None)
        self.assertEqual([], errors)

    def test_adapter_mutations(self):
        for original, changed in [
            ('"bambu": SlicerAdapter(', '"extra": SlicerAdapter(), "bambu": SlicerAdapter('),
            ('server_live_hash_key="orca_live_hash"', 'server_live_hash_key="orca_other_hash"'),
            ('native=prusa.ADAPTER', 'native=superslicer.ADAPTER'),
            ('live_kind="live"', 'live_kind="unsupported"'),
            ('preset_format="ini"', 'preset_format="json"'),
            ('supports_secondaries=True', 'supports_secondaries=False'),
            ('"orca": SlicerAdapter(', '"orca": resolve('),
            ('SLICER_ADAPTERS = build_adapter_registry()', 'SLICER_ADAPTERS = build_adapter_registry(extra)'),
        ]:
            with self.subTest(original=original):
                self.assertTrue(self.registry_errors(self.registry.replace(original, changed, 1)))
        tree = ast.parse(self.registry)
        reg = surfaces.assignment(tree, "_BUILTIN_ADAPTERS", "registry")
        reg.keys.pop()
        reg.values.pop()
        self.assertTrue(self.registry_errors(ast.unparse(tree)))

    def test_format_both_sides(self):
        for side in (self.folder, surfaces.ROOT / "server/spoolwarden/profiles"):
            source = (side / "statexml.py").read_text(encoding="utf-8")
            for before, after in [("FORMAT = 1", "FORMAT = 2"),
                                  ("FORMAT if version is None", "2 if version is None")]:
                errors = []
                surfaces.check_format(ast.parse(source.replace(before, after)), str(side), self.spec["format"], errors)
                self.assertTrue(errors)

    def test_stored_preset_fallback(self):
        provider = (surfaces.ROOT / "server/spoolwarden/profiles/builds.py").read_text(encoding="utf-8")
        client = (self.folder / "sync.py").read_text(encoding="utf-8")
        offer = '**({"orca_system_stored": True} if not pc and _system_hash(meta, "orca_system") else {}),'

        def inspect_fields(reader, writer):
            errors, edges = [], []
            surfaces.check_fields(ast.parse(reader), ast.parse(writer), self.spec["remote"], errors,
                                  lambda *args: edges.append(args[1:]))
            return errors, edges

        errors, edges = inspect_fields(client, provider)
        self.assertEqual([], errors)
        self.assertIn(("Sync", "Hub", "orca_system_stored"), edges)
        for replacement in ("", offer.replace("orca_system_stored", "orca_system_stored_old"),
                            offer.replace("not pc", "pc"), offer.replace("True", "False")):
            with self.subTest(replacement=replacement):
                errors, _ = inspect_fields(client, provider.replace(offer, replacement))
                self.assertTrue(any("orca_system_stored" in error for error in errors), errors)
        for before, after in [('server_osys or server.get("orca_system_stored")', 'server.get("orca_system_stored")'),
                              ("_pack_orca_system(osys_fp, stored)", "_pack_orca_system(osys_fp, False)"),
                              ("if stored or self.o.library_opc is None:", "if self.o.library_opc is None:")]:
            with self.subTest(before=before):
                errors, _ = inspect_fields(client.replace(before, after), provider)
                self.assertTrue(any("orca_system_stored" in error for error in errors), errors)

    def test_live_field_both_sides(self):
        provider = (surfaces.ROOT / "server/spoolwarden/profiles/builds.py").read_text(encoding="utf-8")
        client = (self.folder / "sync.py").read_text(encoding="utf-8")
        for consumer, offer in [(client.replace('server.get("orca_live_hash")', 'server.get("other")', 1), provider),
                                (client, provider.replace('"orca_live_hash": held.get', '"other": held.get'))]:
            errors = []
            surfaces.check_fields(ast.parse(consumer), ast.parse(offer), self.spec["remote"], errors, lambda *args: None)
            self.assertTrue(errors)

