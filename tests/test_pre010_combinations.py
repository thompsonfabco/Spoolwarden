"""Independent enumeration and refusal controls for offline feature planning."""
from itertools import combinations, product
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

# Keep discovery independent of the current test directory.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
try:
    from qualification import combinations as planner
finally:
    sys.path.pop(0)


def legal(graph, enabled):
    """Use only direct edges, without the generator's closure function."""
    return all(set(graph[key]) <= enabled for key in enabled)


def pairs(graph, rows):
    return {(left, right, left in row, right in row)
            for row in rows for left, right in combinations(graph, 2)}


class TestCombinations(unittest.TestCase):
    def setUp(self):
        self.graph = {"root": [], "left": ["root"], "right": ["root"],
                      "leaf": ["left", "right"], "peer": []}

    def test_exhaustive_boolean_oracle(self):
        graph = self.graph
        all_requests = [{name for name, bit in zip(graph, bits) if bit}
                        for bits in product((0, 1), repeat=len(graph))]
        feasible = [row for row in all_requests if legal(graph, row)]
        report = planner.generate(graph)
        rows = [set(row["enabled"]) for row in report["valid"]]
        self.assertTrue(all(row in feasible for row in rows))
        self.assertEqual(len(rows), len(set(map(frozenset, rows))))
        self.assertEqual(pairs(graph, rows), pairs(graph, feasible))
        self.assertIn(set(), rows)
        self.assertIn(set(graph), rows)
        self.assertIn({"root", "left", "right"}, rows)
        self.assertNotIn({"leaf", "peer"}, rows)
        for case in report["refusals"]:
            self.assertFalse(legal(graph, set(case["raw"])))
            self.assertTrue(case["missing"])
            self.assertNotIn(set(case["raw"]), rows)

    def test_disable_closure_leaves_the_independent_peer(self):
        report = planner.generate(self.graph)
        self.assertEqual(report["disable"]["root"],
                         {"dependents": ["left", "right", "leaf"], "preserve": ["peer"]})
        self.assertEqual(report["disable"]["left"]["dependents"], ["leaf"])
        self.assertEqual(report["disable"]["left"]["preserve"], ["root", "right", "peer"])
        raw = next(row for row in report["refusals"] if row["action"] == "disable root")
        self.assertEqual(raw["raw"], ["left", "right", "leaf", "peer"])
        self.assertEqual(raw["missing"], {"root": ["left", "right"]})

    def test_raw_incomplete_request_is_never_expanded(self):
        graph = {"server": [], "web": ["server"], "remote": ["web"]}
        report = planner.generate(graph)
        remote = next(case for case in report["refusals"] if case["raw"] == ["remote"])
        self.assertTrue(remote["unattended_yes"])
        self.assertEqual(remote["missing"], {"web": ["remote"], "server": ["web"]})
        self.assertIn(["server", "remote"], [row["raw"] for row in report["refusals"]])
        self.assertEqual([row["enabled"] for row in report["valid"]],
                         [[], ["server", "web", "remote"], ["server"], ["server", "web"]])

    def test_invalid_graph_fails_before_planning(self):
        for graph in ({}, {"a": ["a"]}, {"a": ["b"], "b": ["a"]}, {"a": ["absent"]},
                      {"a": "b", "b": []}, {"a": ["b", "b"], "b": []}, {"": []}):
            with self.subTest(graph=graph), self.assertRaises(ValueError):
                planner.generate(graph)

    def test_single_feature_and_determinism(self):
        report = planner.generate({"only": []})
        self.assertEqual([row["enabled"] for row in report["valid"]], [[], ["only"]])
        self.assertEqual(report["refusals"], [])
        self.assertEqual(planner.generate(self.graph), planner.generate(self.graph))

    def test_pinned_registry_and_targets(self):
        report = planner.plan(ROOT)
        graph = report["features"]
        self.assertEqual(list(graph), ["server", "ai_intake", "printers", "presets", "library",
                                       "backup", "station", "web", "remote", "orders", "updates",
                                       "klipper", "local_intake", "enterprise", "environment_monitoring",
                                       "print_management"])
        self.assertEqual(report["presets"]["station"], ["station"])
        self.assertEqual(report["presets"]["server"], ["server", "printers", "presets", "backup"])
        self.assertEqual(report["presets"]["all-in-one"], report["presets"]["server"] + ["station"])
        for switch in report["preset_switches"]:
            self.assertTrue(legal(graph, set(switch["preserve"])))
            self.assertTrue(set(report["presets"][switch["preset"]]) <= set(switch["preserve"]))
        self.assertIn("remote", report["preset_switches"][0]["preserve"])
        self.assertIn("library", report["preset_switches"][1]["preserve"])
        upgrade, outage = report["targeted"]
        self.assertEqual((upgrade["event"], upgrade["enabled"]), ("upgrade", ["server", "web", "remote"]))
        self.assertEqual((outage["event"], outage["enabled"], outage["inventory_backend"]),
                         ("outage", ["server", "enterprise", "print_management"], "native"))
        self.assertNotIn("inventory", graph)
        for row in report["valid"] + report["targeted"]:
            self.assertTrue(legal(graph, set(row["enabled"])))
        self.assertIn("remote", report["disable"]["server"]["dependents"])
        self.assertIn("station", report["disable"]["server"]["preserve"])
        self.assertEqual(report["disable"]["enterprise"]["dependents"], ["print_management"])
        self.assertEqual({case["hold"] for case in report["refusals"] if "hold" in case},
                         {"active job", "enterprise database", "recovery"})

    def test_legacy_and_explicit_maps_stay_distinct(self):
        cases = planner.plan(ROOT)["upgrade_inputs"]
        self.assertEqual([row["raw"] for row in cases[:3]], [{}, {"modules": None}, {"modules": {}}])
        legacy = {"server", "printers", "presets", "backup", "ai_intake", "library"}
        self.assertEqual(set(cases[0]["preserve"]), legacy)
        self.assertEqual(cases[1]["preserve"], cases[0]["preserve"])
        self.assertEqual([row["preserve"] for row in cases[2:]], [[], ["server"], ["station"], ["library"], ["server"]])

    def test_registry_drift_requires_review(self):
        with patch.object(planner, "REGISTRY", "0" * 64), self.assertRaises(ValueError):
            planner.plan(ROOT)
        with patch.object(planner, "registry", return_value={"remote": [], "print_management": []}):
            with self.assertRaises(ValueError):
                planner.plan(ROOT)
