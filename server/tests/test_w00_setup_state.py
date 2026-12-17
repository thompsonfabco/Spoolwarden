"""Concurrency and stale-view regressions for the setup console."""
import copy

import pytest

from test_hub_af4_features import PRE
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import _drive, hub  # noqa: F401
from test_setup_page import env, post  # noqa: F401
from test_storage_api import hub as storage_hub, saved  # noqa: F401


def test_storage_stale_editor_cannot_undo_another_save(storage_hub):
    url = "/setup/api/settings/storage"
    before = storage_hub.get(url).json()["locations"]

    def edit(index, limit):
        rows = copy.deepcopy(before)
        rows[index]["limit"] = limit
        return post(storage_hub, "settings/storage", {"locations": rows, "base_locations": before})

    assert edit(1, 7).status_code == 200
    later = edit(2, 9)
    after = storage_hub.get(url).json()["locations"]
    assert after[1]["limit"] == 7
    if later.status_code == 200:
        assert after[2]["limit"] == 9
    else:
        assert later.status_code == 409 and later.json()["error"]


def test_storage_baseline_ignores_usage_and_rejects_invalid_snapshot(storage_hub):
    before = storage_hub.get("/setup/api/settings/storage").json()["locations"]
    rows = copy.deepcopy(before)
    rows[1]["limit"] = 8
    for invalid in (None, [None], [{"id": "loc-1"}]):
        reply = post(storage_hub, "settings/storage", {"locations": rows, "base_locations": invalid})
        assert reply.status_code == 400
    before[1]["used"] = 999
    reply = post(storage_hub, "settings/storage", {"locations": rows, "base_locations": before})
    assert reply.status_code == 200
    assert reply.json()["locations"][1]["limit"] == 8


@pytest.mark.parametrize("focus", ["", "&command=second"])
def test_job_attempts_poll_their_own_receipts(hub, tmp_path, focus):
    result = _drive(hub, tmp_path, PRE + """
await until(() => window.S?.modules, "loaded state");
const { renderJobView } = await import("/setup/setup_production_queue.js");
S.modules.push({name:"print_management", on:true});
S.enterprise = {user:{id:"user"}, permissions:{"production.jobs.view":1}};
const calls = {first:0, second:0}, real = window.fetch.bind(window);
const job = {id:"j", attempts:[{id:"a"}, {id:"b"}],
  commands:[{attempt_id:"a", id:"first"}, {attempt_id:"b", id:"second"}]};
window.fetch = async (u, opts) => {
  if (String(u).endsWith("/production/jobs/j")) return Response.json(job);
  if (String(u).includes("/production/commands/")) {
    const id = String(u).split("/").pop();
    calls[id]++;
    return Response.json({id, state:calls[id] > 1 ? "confirmed" : "sent"});
  }
  return real(u, opts);
};
const root = document.body.appendChild(document.createElement("section"));
renderJobView(root, new URLSearchParams("id=j__FOCUS__"));
await until(() => $$("[data-command-receipt]", root).length === 2, "two receipts");
await until(() => calls.first + calls.second >= 4, "second poll");
return {calls, ids:$$("[data-command-receipt]", root).map(el => el.dataset.commandReceipt)};
""".replace("__FOCUS__", focus))
    assert result["ids"] == ["first", "second"]
    assert result["calls"] == {"first": 2, "second": 2}


def test_returning_to_features_offers_current_action(hub, tmp_path):
    result = _drive(hub, tmp_path, PRE + """
await until(() => window.S?.modules, "loaded state");
const row = () => $('[data-key="local_intake"]');
location.hash = "#features";
await until(() => row()?.querySelector("button"), "reader action");
const before = row().dataset.state, label = text(row().querySelector("button"));
location.hash = "#overview";
await until(() => !row(), "left features");
const real = window.fetch.bind(window);
window.fetch = async (u, opts) => {
  const response = await real(u, opts);
  if (String(u).endsWith("/setup/api/state")) {
    const data = await response.json();
    data.modules.find(m => m.name === "local_intake").on = before !== "on";
    return Response.json(data);
  }
  return response;
};
location.hash = "#features";
await until(() => row()?.querySelector("button"), "reader action again");
for (let i = 0; i < 30 && row()?.dataset.state === before; i++) await sleep(100);
return {before, label, now:row().dataset.state, action:text(row().querySelector("button"))};
""")
    assert result["now"] != result["before"]
    assert result["action"] != result["label"]
