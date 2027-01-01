"""Historical replay controls use suite-relative pytest IDs and synthetic decisions."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

# Collect under the other-suites runner without a package initializer.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "qualification"))
try:
    import replay
finally:
    sys.path.pop(0)


class TestReplay(unittest.TestCase):
    def setUp(self):
        self.good = replay.expected()
        self.bad = replay.expected()
        self.case = "backup/Windows/v3"
        self.lost = self.bad[self.case]["old"].pop()

    def decision(self, node="tests/test_selection.py::test_preserve_older_reader", suite="other"):
        first = replay.compare(self.bad)
        miss = replay.fingerprint(first)
        correction = replay.fingerprint(replay.compare(self.good))
        identity = dict(suite=suite, nodeid=node)
        reports = {
            "before": dict(**identity, comparison=miss, outcome="failed", collected=[node], sha256="a"*64),
            "after": dict(**identity, comparison=correction, outcome="passed", collected=[node], sha256="b"*64),
        }
        return dict(miss=miss, correction=correction, builder="builder", reviewer="reviewer",
                    full="passed", verdict="reinstate", regression=identity,
                    regression_result=reports, covered=first["misses"])

    def test_original_observations_are_separate_from_repair_deltas(self):
        self.assertEqual(len(self.good), 11)
        row = self.good[self.case]
        self.assertEqual(row["observed_at"][0], "f8429988686c68616d6a31072761d3d6e6bc0ace")
        self.assertEqual(row["before"][0], "ec1cc19d3848a8f44e5d3d7ac6acd40067112ed4")
        self.assertEqual(row["after"][0], "23c467790044fa0bc719ef163f1b8ff4c355cd78")
        self.assertIn("strict xfail", row["original"])
        for host in ("Linux", "Windows"):
            record = self.good[f"backup/{host}/observed"]
            self.assertEqual(len(record["regressions"]), 6)
            self.assertEqual(len(record["restored"]), 3)
            self.assertEqual(record["old"], [
                "tests/test_pcsync_older_version.py::test_a_locked_change_then_an_older_version_loses_no_more_than_it_does_alone"
                f"[new {value}-there and back]" for value in (0, 2)])
        print_row = self.good["shutdown/Linux/carry"]
        self.assertEqual(print_row["after"][1], "eacd3601f3fc3f9eb87cd351a2aff191a71b34f6")
        self.assertEqual(len(print_row["regressions"]), 8)
        self.assertEqual(set(print_row["old"]), {
            f"tests/test_w01_t03_5.py::test_a_{word}_that_does_not_answer_holds_the_end_no_longer_than_both_limits"
            for word in ("disk", "database")})
        for case, detector in (
            ("name", "tests/test_readme.py::test_no_generic_ban_is_in_any_tracked_file"),
            ("claims", "tests/test_claims.py::test_every_document_has_a_row_or_is_listed_as_no_claim"),
        ):
            row = self.good[f"{case}/Linux/PR93"]
            self.assertEqual(row["old"], [detector])
            self.assertEqual(row["regressions"], [])

    def test_each_detector_edge_and_broader_obligation_is_required(self):
        for key, row in self.good.items():
            for field in ("old", "regressions", "restored", "edges", "obligations"):
                for index, item in enumerate(row[field]):
                    with self.subTest(key=key, field=field, item=item):
                        selected = replay.expected()
                        selected[key][field].pop(index)
                        result = replay.compare(selected)
                        self.assertTrue(result["suspended"])
                        self.assertEqual(result["mandatory"], ["full"])
                        self.assertEqual(result["misses"], [[key, field, item]])
                        self.assertEqual(result["expected"], self.good)
                        self.assertEqual(result["selected"], selected)

    def test_equal_counts_do_not_replace_a_detector(self):
        self.bad[self.case]["old"].append("some_other_case")
        miss = replay.compare(self.bad)
        self.assertIn([self.case, "old", self.lost], miss["misses"])
        self.bad[self.case]["old"].clear()
        self.assertEqual(len(miss["selected"][self.case]["old"]), 2)

    def test_backdating_or_relabelling_fails_even_with_full_membership(self):
        row = self.good[self.case]
        row["old"].append(row["regressions"][0])
        self.assertTrue(replay.compare(self.good)["suspended"])
        row["old"].pop()
        row["regressions"].append(row["old"][0])
        self.assertTrue(replay.compare(self.good)["suspended"])

    def test_host_revision_tree_and_scope_mismatch(self):
        for key in ("before", "after", "observed_at"):
            for index in (0, 1):
                records = replay.expected()
                records[self.case][key][index] = "0" * 40
                self.assertTrue(replay.compare(records)["suspended"])
        for field, value in (("platform", "Linux"), ("suite", "server"), ("old", "not a list"),
                             ("edges", ["x", "x"]), ("obligations", [None])):
            records = replay.expected()
            records[self.case][field] = value
            self.assertTrue(replay.compare(records)["suspended"])
        del self.good[self.case]
        self.assertTrue(replay.compare(self.good)["suspended"])

    def test_broader_work_cannot_disable_the_full_reference(self):
        self.good[self.case]["obligations"].append("extra compatibility case")
        report = replay.compare(self.good)
        self.assertFalse(report["suspended"])
        self.assertEqual(report["mandatory"], ["full"])

    def test_repair_and_independent_review_preserve_the_miss(self):
        decision = self.decision()
        report = replay.recovery(self.bad, self.good, decision)
        self.assertFalse(report["suspended"])
        self.assertEqual(report["original"]["misses"], [[self.case, "old", self.lost]])
        self.assertEqual(report["corrected"]["misses"], [])
        self.assertEqual(report["mandatory"], ["full"])
        self.assertTrue(replay.recovery(self.bad, self.good, None)["suspended"])
        self.assertTrue(replay.recovery(self.good, self.good, decision)["suspended"])
        self.assertTrue(replay.recovery(self.bad, self.bad, decision)["suspended"])

    def test_partial_self_or_stale_decision_cannot_reinstate(self):
        for field, value in (("reviewer", " BUILDER "), ("verdict", "pending"), ("full", "skipped"),
                             ("miss", "wrong"), ("correction", ""), ("covered", []),
                             ("regression", self.lost), ("regression_result", "passed after")):
            decision = self.decision()
            decision[field] = value
            self.assertTrue(replay.recovery(self.bad, self.good, decision)["suspended"])
        stale = self.decision()
        self.good[self.case]["edges"].append("new witness")
        self.assertTrue(replay.recovery(self.bad, self.good, stale)["suspended"])

    def test_cli_missing_corrupt_or_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as folder, patch("builtins.print") as output:
            path = Path(folder) / "records"
            for data in (None, "{", '{"a":1,"a":2}', "[]"):
                if data is not None:
                    path.write_text(data, encoding="utf-8")
                self.assertEqual(replay.main([path]), 1)
                report = json.loads(output.call_args.args[0])
                self.assertTrue(report["suspended"])
                self.assertEqual(report["mandatory"], ["full"])

    def assert_held(self, decision):
        report = replay.recovery(self.bad, self.good, decision)
        self.assertTrue(report["suspended"])
        self.assertEqual(report["mandatory"], ["full"])
        self.assertEqual(report["original"]["selected"], self.bad)
        self.assertEqual(report["corrected"]["misses"], [])

    def test_claims_miss_cannot_reuse_detector_or_path_alias(self):
        self.bad = replay.expected()
        old = self.bad["claims/Linux/PR93"]["old"].pop()
        self.assertTrue(replay.canonical_node("server", old))
        for alias in (old, "./" + old, "server/" + old, "tests/../" + old,
                      old.replace("/", "//"), old.replace("/", "\\"),
                      old.replace("claims", "Claims", 1)):
            with self.subTest(alias=alias):
                self.assert_held(self.decision(alias, "server"))

    def test_existing_roles_including_parameter_spaces_are_not_new(self):
        for key, role in (("backup/Linux/carry", "old"), ("backup/Windows/v3", "restored"),
                          ("shutdown/Linux/carry", "regressions")):
            row = self.good[key]
            for prior in row[role]:
                self.assertTrue(replay.canonical_node(row["suite"], prior))
                self.assert_held(self.decision(prior, row["suite"]))

    def test_class_and_distinct_parameterized_regressions(self):
        for node in ("tests/test_pre010_replay.py::TestReplay::test_partial_self_or_stale_decision_cannot_reinstate",
                     "tests/unit/test_controls.py::Checks::test_storage[old name with spaces]",
                     "tests/test_controls.py::test_paths[a/b::c]"):
            report = replay.recovery(self.bad, self.good, self.decision(node))
            self.assertFalse(report["suspended"])
            self.assertEqual(report["mandatory"], ["full"])

    def test_malformed_identity_is_not_collected_evidence(self):
        for node in ("tests/test_a.py", "tests/test_a.py::", "tests/test_a.py::::test_a",
                     "tests/test_a.py::test_a[]", "tests/test_a.py::test_a[open",
                     "/tests/test_a.py::test_a", "tests/./test_a.py::test_a", "tests/tests/test_a.py::test_a",
                     "tests/test_a.py::test_a\n", "other/tests/test_a.py::test_a",
                     "tests/test_a.py::bad name", "tests/test_a.py::test_a ", None):
            self.assert_held(self.decision(node))
        self.assert_held(self.decision(suite="unknown"))

    def test_both_receipts_must_bind_the_exact_regression_and_comparisons(self):
        for phase in ("before", "after"):
            for field, bad in (("suite", "server"), ("nodeid", "tests/test_else.py::test_else"),
                               ("comparison", "stale"), ("outcome", "skipped"),
                               ("collected", []), ("sha256", "unknown")):
                decision = self.decision()
                decision["regression_result"][phase][field] = bad
                self.assert_held(decision)
        decision = self.decision()
        decision["regression_result"]["after"]["sha256"] = "a" * 64
        self.assert_held(decision)
        decision = self.decision()
        decision["regression"]["nodeid"] = "tests/test_else.py::test_else"
        self.assert_held(decision)
