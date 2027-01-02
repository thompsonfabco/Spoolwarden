"""Offline, independent selection oracle. No tests, dispatch or eligibility changes.

With no arguments print the required historical records. Supply one selection
file to compare, or original, corrected and independent decision files to
assess recovery. Persist the report, including the original miss, externally.
"""
import hashlib
import json
import re
from pathlib import Path
import sys


# Immutable source identities in commit/tree order, including the earlier carry.
PINS = {
    "original": ("f8429988686c68616d6a31072761d3d6e6bc0ace", "55b22550e5e58bbfab837711182b7593a635e411"),
    "policy": ("ec1cc19d3848a8f44e5d3d7ac6acd40067112ed4", "724aa7b9ab15cce9ea22f8ede304159b0ad68d8a"),
    "v3-sync": ("23c467790044fa0bc719ef163f1b8ff4c355cd78", "3b9a1cb1debfca03b16e034b93520fe5498b80f5"),
    "v3-print": ("11427a2ce106780283175b5743c962fe6860022b", "0f605cd05cd11782b992ffd7fc9c6d7cd740e41b"),
    "register": ("881b7a199ad99754a3b1e39fc70951ef298a88b7", "a30f40e9c1796616790f93fff6604b78e9f633a8"),
    "sync": ("35ce3a06853c11a6df3d213f55bbfa72844cf7e6", "d6bb25488aa1ca921bc6dbb4c16366e231c56d35"),
    "print": ("8dc9892b568944097be48f2c374b9b877b3b1dc0", "eacd3601f3fc3f9eb87cd351a2aff191a71b34f6"),
}
# Suite-relative node IDs preserve the test runner's original parameter spelling.
SHUTDOWN = tuple(
    f"tests/test_w01_t03_5.py::test_a_{device}_that_does_not_answer_holds_the_end_no_longer_than_both_limits"
    for device in ("database", "disk"))
# The historical Sync cases were strict expected failures on both hosts.
HISTORY = tuple(
    "tests/test_pcsync_older_version.py::test_a_locked_change_then_an_older_version_loses_no_more_than_it_does_alone"
    f"[new {index}-there and back]" for index in (0, 2))
# New assertions exist only after the shutdown repair.
RESPONSES = tuple("tests/test_native_shutdown_response.py::test_" + name for name in (
    *(f"blocked_writes_have_one_response_owner[{peer}]" for peer in ("ready", "disconnected", "stalled")),
    "completed_work_wins_grace_race[False]", "completed_work_wins_grace_race[True]",
    "hard_end_keeps_the_worker_operation_after_the_server_returns",
    "listed_write_after_admission[completed]", "listed_write_after_admission[cancelled]"))
# New migration assertions supplement the old reader comparison.
MIGRATION = tuple("tests/test_pcsync_older_version.py::test_" + name for name in (
    *(f"held_incoming_backup_leaves_both_histories_in_place[{i}]" for i in (0, 2, 4)),
    "an_unclaimed_incoming_directory_is_not_adopted",
    "incoming_retry_keeps_a_divergent_backup_and_does_not_repeat_it",
    "resume_refuses_redirected_incoming_backups"))


# Existing node IDs whose conditional skips were replaced with assertions.
RESTORED = (
    "tests/test_submit_watch_processes.py::test_every_command_with_a_damaged_queue_file[damaged-journal.lock]",
    *("tests/test_pcsync_words.py::test_the_states_own_folder_settles_which_name_is_right"
      "[{'dest': 'Foreign-1', 'old_key': 'Foreign-1'}-" + phase + "]" for phase in ("old moved", "end")),
)


def expected():
    """Create fresh records, distinct from any graph or selection being assessed."""
    rows = {}

    def add(case, platform, suite, observation, deltas, old, new, edges, obligations):
        for phase, before, after in deltas:
            key = f"{case}/{platform}/{phase}"
            rows[key] = {
                "before": list(PINS[before]), "after": list(PINS[after]),
                "platform": platform, "suite": suite, "original": observation,
                "observed_at": list(PINS["policy" if phase == "PR93" else "original"]),
                "restored": list(RESTORED) if case == "backup" else [],
                "old": list(old), "regressions": list(new),
                "edges": list(edges), "obligations": list(obligations),
            }

    add("shutdown", "Linux", "server", "disconnect on 4.17.0",
        [("observed", "original", "print"), ("v3", "v3-sync", "v3-print"),
         ("carry", "sync", "print")], SHUTDOWN, RESPONSES,
        ["Print->Inventory", "Inventory->Data", "HTTP->admitted worker"],
        ["server", "SQLite recovery", "PostgreSQL recovery", "hard deadline",
         "3.14.4/4.17.0", "3.12.16/4.17.0", "3.12.16/4.16.0", "3.14.4/4.16.0 contrast",
         "diagnostic stack", "single late commit", "subscriber silence", "normal event"])
    for platform, link in (("Linux", "symlink"), ("Windows", "junction")):
        add("backup", platform, "pc-sync", "strict xfail with unknown throwing line",
            [("observed", "original", "sync"), ("v3", "policy", "v3-sync"),
             ("carry", "register", "sync")], HISTORY, MIGRATION,
            ["Sync->older reader", "Sync->backup history", "Sync->Hub"],
            ["standalone", "packaged console", "v0.8.2@2ceffb2f80f0cb99949dd25014da4b9080562b6e",
             "interrupted rename", "receipt recovery", "collision", "redirected " + link,
             "real OPC", "older receipts", "Hub upload on Linux", "XML on Linux"])
    for case, detector, edges, checks in (
        ("claims", "tests/test_claims.py::test_every_document_has_a_row_or_is_listed_as_no_claim",
         ["document discovery->claims index"], ["two engineering documents", "architecture guide"]),
        ("name", "tests/test_readme.py::test_no_generic_ban_is_in_any_tracked_file",
         ["tracked text->package reference", "contracts->source anchors"],
         ["raw tracked text", "expanded declarations", "retained role binding"]),
    ):
        # The registration amendment changed data only. Do not invent new tests.
        add(case, "Linux", "server", "required check failure", [("PR93", "policy", "register")],
            [detector], [], edges, ["server", "architecture", "required aggregate", *checks])
    return rows


def fingerprint(value):
    """Bind a decision to the complete supplied comparison, including extra work."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def compare(selection):
    """Allow broader coverage, but never exchange hosts, phases, tests or edges."""
    oracle = expected()
    misses = []
    rows = selection if isinstance(selection, dict) else {}
    for key in sorted(rows.keys() - oracle.keys()):
        misses.append([key, "unknown record"])
    for key, required in oracle.items():
        row = rows.get(key)
        if not isinstance(row, dict) or row.keys() != required.keys():
            misses.append([key, "missing or malformed record"])
            continue
        for field, wanted in required.items():
            actual = row[field]
            if field not in ("old", "regressions", "restored", "edges", "obligations"):
                if actual != wanted:
                    misses.append([key, field, "identity mismatch"])
                continue
            if (not isinstance(actual, list) or any(not isinstance(x, str) or not x.strip() for x in actual)
                    or len(set(actual)) != len(actual)):
                misses.append([key, field, "invalid membership"])
                continue
            for item in sorted(set(wanted) - set(actual)):
                misses.append([key, field, item])
            if field in ("old", "regressions", "restored") and set(actual) - set(wanted):
                misses.append([key, field, "unverified historical classification"])
            if field == "old" and set(actual).intersection(RESPONSES + MIGRATION):
                misses.append([key, field, "backdated regression"])
            if field == "regressions" and set(actual).intersection(required["old"]):
                misses.append([key, field, "original relabelled"])
    return {"expected": oracle, "selected": json.loads(json.dumps(selection)), "misses": misses,
            "mandatory": ["full"], "suspended": bool(misses),
            "action": "preserve miss, repair and add regression" if misses else "shadow match"}


def canonical_node(suite, node):
    """Require an exact suite-relative pytest leaf. Never normalize an alias."""
    if suite not in ("server", "pc-sync", "other") or not isinstance(node, str) or not node.isprintable():
        return False
    leaf, bracket, parameter = node.partition("[")
    if "tests" in leaf.split("::", 1)[0].casefold().split("/")[1:]:
        return False
    if bracket and (not parameter.endswith("]") or not parameter[:-1].strip()):
        return False
    return bool(re.fullmatch(
        r"tests/(?:[A-Za-z_]\w*/)*test_\w+\.py::(?:[A-Za-z_]\w*::)*test_\w+", leaf, re.ASCII))


def distinct_regression(identity, evidence, bindings):
    """Check both independently retained collection reports against the claimed leaf."""
    if not isinstance(identity, dict) or set(identity) != {"suite", "nodeid"}:
        return False
    suite, node = identity["suite"], identity["nodeid"]
    if not canonical_node(suite, node):
        return False
    path, suffix = node.split("::", 1)
    for row in expected().values():
        for prior in row["old"] + row["regressions"] + row["restored"]:
            filename, name = prior.split("::", 1)
            if filename.casefold() == path.casefold() and name == suffix:
                return False
    if not isinstance(evidence, dict) or set(evidence) != {"before", "after"}:
        return False
    hashes = set()
    for phase, comparison, outcome in (("before", "miss", "failed"), ("after", "correction", "passed")):
        report = evidence[phase]
        if not isinstance(report, dict):
            return False
        receipt = report.get("sha256")
        if not isinstance(receipt, str) or not re.fullmatch("[0-9a-f]{64}", receipt):
            return False
        if report != {**identity, "comparison": bindings[comparison], "outcome": outcome,
                      "collected": [node], "sha256": receipt}:
            return False
        hashes.add(receipt)
    return len(hashes) == 2


def recovery(original, corrected, decision):
    """Assess a separately supplied reviewer decision. Never authorize dispatch."""
    first, second = compare(original), compare(corrected)
    proof = {"miss": fingerprint(first), "correction": fingerprint(second)}
    regression = decision.get("regression") if isinstance(decision, dict) else None
    valid = (isinstance(decision, dict)
             and decision.keys() == proof.keys() | {"builder", "reviewer", "regression", "full", "verdict",
                                                       "covered", "regression_result"}
             and all(decision[k] == v for k, v in proof.items())
             and all(isinstance(decision[k], str) and decision[k].strip()
                     for k in ("builder", "reviewer"))
             and decision["reviewer"].strip().casefold() != decision["builder"].strip().casefold()
             and distinct_regression(regression, decision["regression_result"], proof)
             and decision["covered"] == first["misses"]
             and decision["verdict"] == "reinstate" and decision["full"] == "passed")
    accepted = bool(first["misses"] and not second["misses"] and valid)
    return {"original": first, "corrected": second, "decision": decision, "bindings": proof,
            "mandatory": ["full"], "suspended": not accepted,
            "action": "independent reinstatement recorded" if accepted else "hold for repair and review"}


def unique(pairs):
    """Reject repeated object keys before conversion loses the original evidence."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def main(paths):
    """Print one structured result and exit nonzero on any unresolved miss."""
    if not paths:
        print(json.dumps(expected(), sort_keys=True))
        return 0
    try:
        if len(paths) not in (1, 3):
            raise ValueError("supply selection or original, correction and decision")
        inputs = []
        for path in paths:
            with Path(path).open(encoding="utf-8") as stream:
                inputs.append(json.load(stream, object_pairs_hook=unique))
        result = compare(*inputs) if len(inputs) == 1 else recovery(*inputs)
        output = json.dumps(result, sort_keys=True, allow_nan=False)
    except (OSError, ValueError, RecursionError) as error:
        result = {"mandatory": ["full"], "suspended": True, "error": str(error)}
        output = json.dumps(result)
    print(output)
    return int(result["suspended"])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
