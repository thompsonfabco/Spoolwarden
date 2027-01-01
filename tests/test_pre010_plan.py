"""Offline planner controls. No product imports, dispatch or real approvals."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from tools.qualification import combinations, impact, plan


def proof(name):
    behaviors = ["success", "failure", "disabled", "compatibility", "isolation", "recovery"]
    nodes = [f"{name}.py::test_{kind}" for kind in behaviors + ["extra"]]
    scope = dict(name=name, source="source", dependencies="deps", environment="linux",
                 definitions="tests", required=nodes[:-1], broad=nodes, providers=[],
                 witnesses=list(zip(behaviors, nodes)))
    phases = [(node, when, "passed", False) for node in nodes for when in ("setup", "call", "teardown")]
    stream = dict(worker="main", collection=nodes, phases=phases)
    lines = ["collected\t7\n"] + [f"{kind}\t{node}\n" for node in nodes
                                   for kind in ("other", "passed", "other")]
    run = dict(invocation=name, exit_code=0, complete=True, streams=[stream], mirrors=[], outcomes=lines)
    return dict(scope=scope, builder="author", reviewer="reviewer", approved=True,
                expires=4102444800, workers=["main"], attempts=[run])


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    source = "feature.py"
    old = dict(files={source: ["a" * 64, "Inventory"], "view.py": ["b" * 64, "Web"]},
               boundary=["view.py"], storage=[], edges=[["Web", "Inventory", "read", "view.py"]])
    new = deepcopy(old)
    new["files"][source][0] = "c" * 64
    monkeypatch.setattr(impact, "inventory", {base.resolve(): old, head.resolve(): new}.__getitem__)
    # Derive the real descriptor matrix from the joined trusted checkout.
    matrix = combinations.plan(Path(__file__).resolve().parents[1])
    monkeypatch.setattr(combinations, "plan", lambda root: matrix)
    change = dict(base=impact.digest(old), candidate=impact.digest(new), event="change",
                  changed=[source], internal=[source])
    reviews = [proof("submodule:Inventory"), proof("unaffected")]
    scopes = [deepcopy(row["scope"]) for row in reviews]
    record = dict(impact=change, expected=["submodule:Inventory"], additions=[], bounded=True,
                  matrices=dict.fromkeys(("base", "candidate"), impact.digest(matrix)),
                  prior_misses=[], full=[n for s in scopes for n in s["broad"]],
                  scopes=scopes, reviews=reviews)
    proposal = scopes[0]["broad"] + scopes[1]["required"]
    review_file, proposal_file = tmp_path / "review", tmp_path / "proposal"

    def invoke():
        review_file.write_text(json.dumps(record), encoding="utf-8")
        proposal_file.write_text(json.dumps(proposal), encoding="utf-8")
        return plan.plan(["--shadow", base, head, review_file, proposal_file])

    return record, proposal, invoke


def test_default_and_dependency_failure(monkeypatch):
    def unavailable():
        raise ImportError("missing scanner")

    monkeypatch.setattr(plan, "_load", unavailable)
    assert plan.plan([])["mandatory"] == ["full"]
    result = plan.plan(["--shadow", "a", "b", "c", "d"])
    assert not result["consistent"] and result["shadow"] == ["full"]
    assert "missing scanner" in result["reasons"][0]


def test_qualified_internal_preserves_whole_submodule(inputs):
    record, proposal, invoke = inputs
    result = invoke()
    assert result["mandatory"] == ["full"] and result["consistent"]
    assert result["shadow"] == proposal and result["shadow"] != record["full"]
    assert result["combinations"]["candidate"]["refusals"]
    proposal.remove(record["scopes"][0]["broad"][-1])
    rejected = invoke()
    assert not rejected["consistent"] and rejected["missing"] == record["scopes"][0]["broad"][-1:]


@pytest.mark.parametrize("fault", ["inventory", "matrix", "unknown", "proposal", "miss", "mapping"])
def test_inconsistency_blocks(inputs, fault):
    record, proposal, invoke = inputs
    if fault == "inventory":
        record["impact"]["base"] = "0" * 64
    elif fault == "matrix":
        record["matrices"]["candidate"] = "stale"
    elif fault == "unknown":
        record["additions"] = ["Unreviewed"]
    elif fault == "proposal":
        proposal.pop()
    elif fault == "miss":
        record["prior_misses"] = ["unaffected"]
    else:
        record["scopes"][0]["name"] = "different"
        record["reviews"] = []
    result = invoke()
    assert result["mandatory"] == result["shadow"] == ["full"]
    assert not result["consistent"]


def test_stale_and_empty_proof_do_not_narrow(inputs):
    record, _, invoke = inputs
    record["reviews"][0]["expires"] = 0
    result = invoke()
    assert result["shadow"] == ["full"] and result["suspended"] == ["submodule:Inventory"]
    record["reviews"] = []
    assert invoke()["shadow"] == ["full"]


def test_storage_and_group_require_consumers_and_safeguards(inputs, monkeypatch):
    record, proposal, invoke = inputs
    path = "changes.sql"
    before = dict(files={path: ["a" * 64, "Inventory"], "view.py": ["b" * 64, "Web"]},
                  boundary=["view.py", path], storage=[path],
                  edges=[["Web", "Inventory", "read", "view.py"],
                         ["Inventory", "Inventory", "storage operation", path]])
    after = deepcopy(before)
    after["files"][path][0] = "c" * 64
    monkeypatch.setattr(impact, "inventory", lambda root: before if root.name == "base" else after)
    record["impact"] = dict(base=impact.digest(before), candidate=impact.digest(after),
                            event="group", changed=[path], internal=[path])
    assert not invoke()["consistent"]
    storage_contract = "contract:Inventory->Inventory"
    names = ["suite:Inventory", "suite:Web", "contract:Web->Inventory", storage_contract,
             "interactions", "system",
             "security", "storage", "recovery", "upgrade", "platform"]
    record["expected"] = names
    record["reviews"] = [proof(name) for name in names]
    record["scopes"] = [row["scope"] for row in record["reviews"]]
    record["full"] = [node for scope in record["scopes"] for node in scope["broad"]]
    proposal[:] = record["full"]
    result = invoke()
    assert result["consistent"] and result["shadow"] == record["full"]
    assert result["impact"]["expected"] == sorted(names)
    assert result["mandatory"] == ["full"] and not result["suspended"]

    # Keep all proofs and proposed tests intact while dropping only the label.
    record["expected"] = [name for name in names if name != storage_contract]
    rejected = invoke()
    assert not rejected["consistent"] and rejected["shadow"] == ["full"]
    assert rejected["reasons"] == ["ValueError: independent impact obligations differ"]
    record["expected"] = names

    # The extra member is outside the six required witnesses but still impacted.
    extra = next(scope["broad"][-1] for scope in record["scopes"]
                 if scope["name"] == storage_contract)
    proposal.remove(extra)
    rejected = invoke()
    assert not rejected["consistent"] and rejected["shadow"] == ["full"]
    assert rejected["missing"] == [extra]
    assert "proposal omits impacted coverage" in rejected["reasons"]
    proposal[:] = record["full"]

    proposal.pop()
    assert not invoke()["consistent"]
