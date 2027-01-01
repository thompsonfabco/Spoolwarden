"""Independent expectations for the shadow selector. No dispatched work."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

# Collect from the repository root or the other-suites test directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "qualification"))
try:
    import impact
finally:
    sys.path.pop(0)


def model():
    """One transitive chain and a consumer that shares a separate provider."""
    return {
        "files": {key: ["a" * 64, owner] for key, owner in (
            ("p", "Print"), ("i", "Inventory"), ("v", "Web"),
            ("asset", "Shared"), ("a", "Android"), ("db", "Data"))},
        "edges": [
            ("Inventory", "Print", "settle", "i:12"),
            ("Web", "Inventory", "status", "v:5"),
            ("Web", "Shared", "paint", "v:7"),
            ("Android", "Shared", "icon", "a:9"),
        ],
        "boundary": ["asset", "i", "v", "a"], "storage": [],
    }


def review(old, new, *paths, internal=(), event="change"):
    """Bind both versions independently of the computed path difference."""
    return dict(base=impact.digest(old), candidate=impact.digest(new),
                changed=list(paths), internal=list(internal), event=event)


class TestImpact(unittest.TestCase):
    def setUp(self):
        self.old = model()
        self.new = deepcopy(self.old)
        self.new["files"]["p"][0] = "b" * 64

    def blocked(self, result):
        self.assertFalse(result["consistent"])
        self.assertEqual(result["expected"], ["full"])
        self.assertEqual(result["mandatory"], ["full"])
        self.assertTrue(result["reasons"]["full"])

    def test_public_transitive_with_no_upstream_bleed(self):
        report = impact.compare(self.old, self.new, review(self.old, self.new, "p"))
        self.assertTrue(report["consistent"])
        self.assertEqual(report["mandatory"], ["full"])
        self.assertEqual(set(report["expected"]), {
            "suite:Print", "suite:Inventory", "suite:Web",
            "contract:Inventory->Print", "contract:Web->Inventory"})
        self.assertIn("settle at i:12", report["reasons"]["suite:Inventory"][0])

    def test_only_reviewed_internal_is_narrow(self):
        seal = review(self.old, self.new, "p", internal=["p"])
        report = impact.compare(self.old, self.new, seal)
        self.assertEqual(report["expected"], ["submodule:Print"])
        self.assertEqual(report["mandatory"], ["full"])
        seal["internal"] = []
        self.assertIn("suite:Web", impact.compare(self.old, self.new, seal)["expected"])

    def test_old_and_new_dynamic_calls_with_cycle(self):
        self.new["edges"][0] = ("Android", "Print", "hook", "a:3")
        self.new["edges"].append(("Print", "Android", "event", "p:2"))
        self.new["boundary"].append("p")
        seal = review(self.old, self.new, "p", internal=["p"])
        report = impact.compare(self.old, self.new, seal)
        for item in ("suite:Web", "suite:Android", "contract:Print->Android",
                     "contract:Android->Print", "contract:Inventory->Print"):
            self.assertIn(item, report["expected"])

    def test_delete_and_cross_owner_rename(self):
        self.new["files"].pop("p")
        self.new["edges"].pop(0)
        seal = review(self.old, self.new, "p")
        self.assertIn("suite:Web", impact.compare(self.old, self.new, seal)["expected"])
        self.new["files"]["renamed"] = ["a" * 64, "Shared"]
        seal = review(self.old, self.new, "p", "renamed")
        report = impact.compare(self.old, self.new, seal)
        for item in ("suite:Print", "suite:Shared", "suite:Android", "suite:Inventory"):
            self.assertIn(item, report["expected"])

    def test_shared_and_additive_union(self):
        seal = review(self.old, self.new, "p")
        ordinary = impact.compare(self.old, self.new, seal)
        extra = impact.compare(self.old, self.new, seal, ["Shared"])
        self.assertLess(set(ordinary["expected"]), set(extra["expected"]))
        self.assertIn("contract:Android->Shared", extra["expected"])
        for bad in (["-Print"], ["Shared", "Shared"], "Web", {"remove": "Print"}):
            self.blocked(impact.compare(self.old, self.new, seal, bad))

    def test_protected_and_checkpoint(self):
        for owner in ("Core", "Identity", "Data", "Installer"):
            self.old["files"]["db"][1] = owner
            self.new["files"]["db"] = ["c" * 64, owner]
            seal = review(self.old, self.new, "p", "db", internal=["db"], event="group")
            report = impact.compare(self.old, self.new, seal)
            self.assertTrue({"security", "storage", "recovery", "upgrade", "platform",
                             "interactions", "system", "suite:" + owner} <= set(report["expected"]))
            for event in ("nightly", "release"):
                seal["event"] = event
                report = impact.compare(self.old, self.new, seal)
                self.assertTrue(report["consistent"])
                self.assertIn("full", report["expected"])

    def test_missing_edge_even_when_counts_match(self):
        seal = review(self.old, self.new, "p")
        self.new["edges"][1] = self.new["edges"][0]
        self.blocked(impact.compare(self.old, self.new, seal))
        self.old["edges"].pop()
        self.blocked(impact.compare(self.old, self.new, seal))

    def test_unknown_ambiguous_corrupt_or_incomplete(self):
        self.blocked(impact.compare(self.old, self.new, {}))
        self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "i")))
        for record in (["b" * 64, None], ["b" * 64, "Inventory"], ["bad", "Print"], []):
            self.new["files"]["p"] = record
            self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "p")))

    def test_real_import_reconstruction_and_sql_owners(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            package = root / "server" / "spoolwarden"
            package.mkdir(parents=True)
            (package / "consumer.py").write_text("from .provider import settle as record\n")
            (package / "provider.py").write_text("def settle(): pass\n")
            source = "server/spoolwarden/consumer.py"
            target = "server/spoolwarden/provider.py"
            policy = dict(owners={source: "Web", target: "Print"}, exports={}, plugins={},
                          repositories={})
            debt = [dict(file=source, owners="Web>Data+Print", rule="sql", site="query")]
            boundary = set()
            edges = set(impact.hub_edges(root, policy, debt, boundary))
            self.assertIn(("Web", "Print", "from spoolwarden.provider:settle", source + ":1"), edges)
            self.assertIn(("Web", "Data", "sql query", source), edges)
            self.assertIn(("Web", "Print", "sql query", source), edges)
            self.assertEqual(boundary, {source, target})

    def test_scanner_failure_blocks_cli(self):
        with patch.object(impact, "inventory", side_effect=ValueError("missing witness")), \
                patch("builtins.print") as output:
            self.assertEqual(impact.main(["base", "candidate", "--review", "seal"]), 1)
            self.blocked(json.loads(output.call_args.args[0]))

    def test_added_and_deleted_asset_with_same_content(self):
        self.new = deepcopy(self.old)
        self.new["files"]["logo"] = self.new["files"].pop("asset")
        self.new["boundary"] = ["logo", "i", "v", "a"]
        seal = review(self.old, self.new, "asset", "logo")
        report = impact.compare(self.old, self.new, seal)
        self.assertEqual(set(report["expected"]), {
            "suite:Shared", "suite:Web", "suite:Android",
            "contract:Web->Shared", "contract:Android->Shared"})
        seal["changed"].remove("asset")
        self.blocked(impact.compare(self.old, self.new, seal))

    def test_invalid_provider_and_missing_evidence(self):
        for edges in ([], [("Print", "Unknown", "x", "p:1")], [("Print", "Web", "", "p:1")]):
            self.new["edges"] = edges
            self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "p")))

    def test_probe_has_no_power_to_remove_mandatory_work(self):
        seal = review(self.old, self.new, "p")
        for key in ("skip", "remove", "green"):
            self.blocked(impact.compare(self.old, self.new, {**seal, key: True}))
        self.blocked(impact.compare(self.old, self.new, {**seal, "internal": ["db"]}))
        self.blocked(impact.compare(self.old, self.new, {**seal, "event": "unrecognized"}))

    def test_neutral_storage_on_either_side_overrides_internal(self):
        for owner, filename, provider in (("Inventory", "inventory_meta.py", "Data"),
                                          ("Bridge", "registry.py", "Data"),
                                          ("Print", "reservations.py", "Print")):
            for old_only in (True, False):
                left, right = model(), model()
                left["files"][filename] = ["a" * 64, owner]
                right["files"][filename] = ["b" * 64, owner]
                side = left if old_only else right
                side["edges"].append((owner, provider, "sql write", filename + ":43"))
                side["boundary"].append(filename)
                side["storage"].append(filename)
                seal = review(left, right, filename, internal=[filename])
                result = impact.compare(left, right, seal)
                self.assertTrue(result["consistent"])
                self.assertTrue({"security", "storage", "recovery", "upgrade", "platform",
                                 "suite:" + owner} <= set(result["expected"]))
                self.assertNotIn("submodule:" + owner, result["expected"])

    def test_deleted_storage_on_rename_or_removal(self):
        self.old["edges"].append(("Print", "Print", "storage repository", "p"))
        self.old["boundary"].append("p")
        self.old["storage"].append("p")
        self.new["files"].pop("p")
        self.new["edges"].pop(0)
        for paths in (["p"], ["p", "replacement"]):
            if len(paths) == 2:
                self.new["files"]["replacement"] = ["a" * 64, "Print"]
            result = impact.compare(self.old, self.new, review(self.old, self.new, *paths))
            self.assertTrue(result["consistent"])
            self.assertIn("storage", result["expected"])
            self.assertIn("p", result["reasons"]["recovery"])

    def test_new_owner_cannot_authorize_itself(self):
        self.new["files"]["added"] = ["d" * 64, "NoSuchDomain"]
        for extra in ([], ["NoSuchDomain"]):
            self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "p", "added"), extra))
        self.new["files"]["added"][1] = "Inventory"
        seal = review(self.old, self.new, "p", "added")
        self.assertTrue(impact.compare(self.old, self.new, seal, ["Inventory"])["consistent"])
        self.blocked(impact.compare(self.old, self.new, seal, ["NoSuchDomain"]))

    def test_unknown_site_or_broken_boundary_fails_with_fresh_digest(self):
        for site in ("missing:1", "i:0", "i:3 -> missing:4", "../i:3", "i:bad"):
            self.new["edges"][0] = ("Inventory", "Print", "settle", site)
            self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "p")))
        for boundary in ([], ["asset"], ["asset", "i", "a", "v", "unknown"], None):
            self.new = deepcopy(self.old)
            self.new["files"]["p"][0] = "b" * 64
            self.new["boundary"] = boundary
            self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "p")))
        del self.new["boundary"]
        self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "p")))

    def test_storage_requires_matching_classification_and_witness(self):
        self.new["storage"] = ["i"]
        self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "p")))
        self.new["storage"] = []
        self.new["edges"].append(("Inventory", "Data", "storage binding", "i:6"))
        self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "p")))
        del self.new["storage"]
        self.blocked(impact.compare(self.old, self.new, review(self.old, self.new, "p")))

    def test_actual_write_and_supplier_without_legacy_exception(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = "server/spoolwarden/neutral.py"
            (root / path).parent.mkdir(parents=True)
            (root / path).write_text("def save(cursor, statement): cursor.execute(statement)\n")
            policy = dict(owners={path: "Print"}, exports={}, plugins={}, repositories={},
                          flows={"spoolwarden.neutral": [
                              dict(owner="Inventory", scope="_same_rows", symbol="table",
                                   expression="_KINDS", line=1)]})
            boundary = set()
            edges = set(impact.hub_edges(root, policy, [], boundary))
            self.assertIn(("Print", "Print", "storage operation", path), edges)
            self.assertIn(("Print", "Inventory", "storage flow _same_rows.table <- _KINDS", path + ":1"), edges)
            self.assertEqual(boundary, {path})
