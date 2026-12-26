"""Browser UI tests for Stage 4-6 print management views: assignment, work orders/tasks/automation, analytics/maintenance, and manual_core gating."""
import pytest

from test_hub_analytics import _drive
from test_hub_page_audit import hub, hub_app  # noqa: F401 -- real Hub shell and shared browser fixtures.


pytestmark = pytest.mark.browser_audit  # Schedule with the bounded browser worker partition.
_LOOKS = ["console", "workbench", "panes", "palette"]  # All four Hub visual themes verified per UI change.
_STAGE4_6_TABS = ("Assignment", "Work Orders", "Tasks", "Analytics", "Maintenance")  # Subnav labels gated on capability + permission.


def test_stage4_6_tabs_hidden_in_manual_core(hub, tmp_path):
    """Verify Stage 4-6 subnav tabs remain hidden when production/status reports manual_core capabilities disabled."""
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {
      user:{id:"op-1", role:"administrator"},
      permissions:{
        "production.fleet.view":1,
        "production.jobs.view":1,
        "production.assignment.manage":2,
        "production.rules.view":1,
        "production.analytics.view":1,
        "production.maintenance.manage":2
      }
    };
    const rawApi = window.api;
    window.api = async (path, opts = {}) => {
      if (!path.startsWith("production/")) return rawApi(path, opts);
      if (path.startsWith("production/status")) {
        return {
          state:"ENABLED",
          profile:"manual_core",
          draining:false,
          assignment_enabled:false,
          work_orders_enabled:false,
          analytics_enabled:false,
          maintenance_schedule_enabled:false
        };
      }
      if (path.startsWith("production/fleet")) {
        return {printers:[], more:false};
      }
      return {ok:true};
    };

    location.hash = "#production";
    const nav = await until(() => document.querySelector('[data-production] nav.subnav'), "subnav rendered");
    await new Promise(r => setTimeout(r, 150));
    const labels = [...nav.querySelectorAll('a.subnav__tab')].map(a => a.textContent.trim());
    return {
      hasFleet: labels.includes("Fleet"),
      hasQueue: labels.includes("Queue"),
      hasReconcile: labels.includes("Reconciliation"),
      hiddenTabs: ["Assignment", "Work Orders", "Tasks", "Analytics", "Maintenance"].filter(t => !labels.includes(t))
    };
    """
    result = _drive(hub, tmp_path, script, width=1280, look="console")
    assert result["hasFleet"] and result["hasQueue"] and result["hasReconcile"]
    assert tuple(result["hiddenTabs"]) == _STAGE4_6_TABS


@pytest.mark.parametrize("look", _LOOKS)
def test_stage4_6_views_across_themes_and_mobile(hub, tmp_path, look):
    """Verify Assignment, Work Orders, Tasks/Disarm, Analytics, and Maintenance views across all themes and 390px mobile."""
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {
      user:{id:"admin-1", role:"administrator"},
      permissions:{
        "production.fleet.view":1,
        "production.fleet.ready":2,
        "production.jobs.view":1,
        "production.jobs.manage":2,
        "production.assignment.manage":2,
        "production.rules.view":1,
        "production.rules.simulate":2,
        "production.rules.publish":2,
        "production.automation.arm":2,
        "production.automation.disarm":2,
        "production.analytics.view":1,
        "production.analytics.export":2,
        "production.maintenance.manage":2,
        "production.quality.record":2
      }
    };
    const plateId = "22222222-2222-4222-8222-222222222222";
    const ruleId = "55555555-5555-4555-8555-555555555555";
    const woId = "66666666-6666-4666-8666-666666666666";
    const taskId = "77777777-7777-4777-8777-777777777777";
    const handoffId = "88888888-8888-4888-8888-888888888888";
    const rawApi = window.api;
    window.api = async (path, opts = {}) => {
      if (!path.startsWith("production/")) return rawApi(path, opts);
      if (path.startsWith("production/status")) {
        return {
          state:"ENABLED",
          draining:false,
          capabilities:["assignment", "work_orders", "auto_start", "analytics", "maintenance_schedule", "environment"],
          assignment_enabled:true,
          work_orders_enabled:true,
          analytics_enabled:true,
          maintenance_schedule_enabled:true,
          environment_enabled:true,
          auto_start_enabled:true
        };
      }
      if (path.startsWith("production/fleet")) {
        return {printers:[], more:false};
      }
      if (path === "production/plates/" + plateId + "/candidates" || path === "production/rules/" + ruleId + "/simulate") {
        return {
          outcome:"ok",
          dry_run:true,
          plate_id:plateId,
          required_mass_g:"42.5",
          excluded_factors:["ambient_humidity"],
          active_weight_sum:"1.0",
          recommended_printer_id:"Printer-A",
          candidates:[
            {printer_id:"Printer-A", classification:"eligible", score:"0.95", start_allowed:true, start_hold:null, reason:null, shortfall_g:null, failed_gates:[], factors:{material_loaded:"0.95"}},
            {printer_id:"Printer-B", classification:"provisional", score:"0.80", start_allowed:false, start_hold:"bed_not_confirmed", reason:"material_load_required", shortfall_g:null, failed_gates:["material_load_required"], factors:{}},
            {printer_id:"Printer-C", classification:"rejected", score:null, start_allowed:false, start_hold:null, reason:"material_shortage", shortfall_g:"12.5", failed_gates:["material_shortage", "nozzle_mismatch"], factors:{}}
          ]
        };
      }
      if (path === "production/rules") {
        return {outcome:"ok", items:[{rule_set_id:ruleId, name:"Default Rule", status:"draft", revision:1, mode:"shadow"}]};
      }
      if (path === "production/work-orders") {
        return {
          work_orders:[{
            work_order_id:woId, title:"Bracket Batch", state:"open",
            priority:50, effective_priority:68, due_at:"2026-12-31T00:00:00Z",
            requested:10, accepted:4, rejected:2, uninspected:4,
            plates:[{
              plate_id:plateId, job_id:"99999999-9999-4999-8999-999999999999",
              state:"rework_required", expected_quantity:10, accepted:4, rejected:2, uninspected:4,
              effective_priority:68, due_at:"2026-12-31T00:00:00Z"
            }]
          }]
        };
      }
      if (path === "production/automation/status") {
        return {
          latches:[{scope_kind:"pool", scope_id:"pool-1", armed:true, latch_generation:1}],
          admitted_commands:[{command_id:"cmd-99", state:"send_admitted"}]
        };
      }
      if (path === "production/tasks") {
        return {
          tasks:[{
            task_id:taskId, task_kind:"bed_clearance", state:"escalated", escalated:true,
            printer_id:"Printer-A", printer_generation:7, revision:1, escalate_after:"2026-12-01T00:00:00Z"
          }]
        };
      }
      if (path === "production/shift-handoffs") {
        return {handoffs:[{handoff_id:handoffId, notes:"Shift A clear", snapshot:{open_tasks:1}, created_at:"2026-12-01T00:00:00Z", acknowledged_at:null}]};
      }
      if (path === "production/reports") {
        return {
          reports:[{
            rollup_id:"roll-1", report_kind:"production_summary", status:"provisional",
            calc_version:"stage6-rollup-v1", currency:null,
            coverage:{energy_coverage_pct:82},
            metrics:{measured_energy_wh:100, modeled_energy_wh:20, source_total_wh:120, attributed_energy_wh:100, unattributed_energy_wh:20, accepted_units:0, cost_per_good_unit:"unavailable"}
          }]
        };
      }
      if (path === "production/environment-correlation") {
        return {status:"ok", advisory_only:true, cohorts:[{metric:"ambient_temp", paired_attempts:5, correlation:0.12, status:"ok"}]};
      }
      if (path === "production/maintenance/schedules") {
        return {
          outcome:"ok",
          schedules:[{
            schedule_id:"sched-1", name:"Extruder Service", printer_id:"Printer-A",
            interval_value:200, last_service_counter:250,
            active_due:{due_id:"due-1", state:"locked", override_reason:"service_due_lock"}
          }],
          counters:[{printer_id:"Printer-A", counter_kind:"hours", total_value:250}],
          service_logs:[{log_id:"log-1", schedule_id:"sched-1", printer_id:"Printer-A", calibration_ref:"CAL-2026-01", recorded_at:"2026-12-01T00:00:00Z"}]
        };
      }
      return {ok:true};
    };

    // 1. Assignment view
    location.hash = "#production?view=assignment&plate=" + plateId;
    const assignRoot = await until(() => document.querySelector('[data-assignment-candidates]'), "assignment candidates");
    const assignText = document.querySelector('[data-production]').textContent;
    const assignOk = assignText.includes("Printer-A") && assignText.includes("bed_not_confirmed") &&
      assignText.includes("material_shortage") && assignText.includes("12.5") &&
      assignText.includes("ambient_humidity") && assignText.includes("auto_assign");

    // 2. Work Orders view + Automation Disarm bar
    location.hash = "#production?view=work_orders";
    await until(() => document.querySelector('[data-work-order]'), "work orders");
    const woText = document.querySelector('[data-production]').textContent;
    const woOk = woText.includes("Bracket Batch") && woText.includes("aged: 68") &&
      woText.includes("cmd-99") && woText.includes("Create rework");

    // 3. Tasks view (touch target >= 44px + shift handoff notes/snapshot/ack)
    location.hash = "#production?view=tasks";
    const taskCard = await until(() => document.querySelector('[data-task-id]'), "tasks queue");
    const completeBtn = [...taskCard.querySelectorAll("button")].find(b => b.textContent.includes("Complete"));
    const touchOk = Boolean(completeBtn && completeBtn.getBoundingClientRect().height >= 44);
    const tasksText = document.querySelector('[data-production]').textContent;
    const tasksOk = touchOk && tasksText.includes("Shift A clear") && tasksText.includes("Acknowledge");

    // 4. Analytics view (N/A / unavailable, conservation, non-causal advisory)
    location.hash = "#production?view=analytics";
    await until(() => document.querySelector('[data-analytics-rollup]'), "analytics rollups");
    const anaText = document.querySelector('[data-production]').textContent;
    const anaOk = anaText.includes("unavailable") && anaText.includes("non-causal") && anaText.includes("120 Wh");

    // 5. Maintenance view
    location.hash = "#production?view=maintenance";
    await until(() => document.querySelector('[data-maintenance-id]'), "maintenance schedules");
    const maintText = document.querySelector('[data-production]').textContent;
    const maintOk = maintText.includes("Extruder Service") && maintText.includes("service_due_lock");

    return {assignOk, woOk, tasksOk, anaOk, maintOk};
    """
    width = 390 if look == "palette" else 1280
    result = _drive(hub, tmp_path, script, width=width, look=look)
    assert all(result.values()), result


def test_stage4_6_js_routes_exist_in_hub_api():
    """Verify every /production/... path called by Stage 4-6 JS modules exists in hub_api.hub_routes(None)."""
    from pathlib import Path
    import re
    from spoolwarden.plugins.print_management import fleet_api, hub_api

    js_dir = Path(__file__).resolve().parents[1] / "spoolwarden" / "setup_static"
    js_files = [
        "setup_production.js",
        "setup_production_queue.js",
        "setup_production_assignment.js",
        "setup_production_work_orders.js",
        "setup_production_analytics.js",
    ]
    hub_patterns = [
        re.compile("^" + re.sub(r"\{[^}]+\}", r"[^/]+", path) + "$")
        for path, _, _ in (hub_api.hub_routes(None) + fleet_api.hub_routes(None))
    ]
    missing = []
    call_re = re.compile(r'(?:api\(|fetch\("/setup/api/)[`"\'](production/[^`"\'?]+)')
    for fname in js_files:
        text = (js_dir / fname).read_text(encoding="utf-8")
        for match in call_re.finditer(text):
            raw = match.group(1)
            if raw.endswith("/"):
                raw += "placeholder"
            raw = raw.replace("${action}", "stage")
            raw_path = "/" + re.sub(r"\$\{[^}]+\}", "placeholder", raw).rstrip("/")
            if not any(pat.match(raw_path) for pat in hub_patterns):
                missing.append((fname, raw_path))
    assert not missing, f"JS calls routes missing from hub_api.hub_routes(None): {missing}"


def test_a_held_reservation_is_released_from_the_job_view(hub, tmp_path):
    """D860: the job view offers release and keep for a reservation a restore holds, and sends the choice."""
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {
      user:{id:"admin-1", role:"administrator"},
      permissions:{"production.jobs.view":1, "production.execution.reconcile":2}
    };
    const rawApi = window.api;
    const posted = [];
    let held = true;
    const attempt = (id, state) => ({attempt_id:id, plate_id:"p-1", state, revision:2,
      uncertain_reservations: held || id !== "a-1" ? [{reservation_id:"r-" + id, channel:0, reserved_g:148.5}] : []});
    window.api = async (path, body) => {
      if (!path.startsWith("production/")) return rawApi(path, body);
      if (path === "production/reservations/r-a-1/reconcile") {
        posted.push(body);
        held = false;
        return {outcome:"ok"};
      }
      if (path === "production/jobs/j-1") return {job_id:"j-1", plates:[{plate_id:"p-1"}], commands:[],
        attempts:[attempt("a-1", "cancelled"), attempt("a-2", "running"), attempt("a-3", "not_started"),
                  attempt("a-4", "uncertain")]};
      return {state:"ENABLED", profile:"manual_core", printers:[], more:false};
    };

    location.hash = "#production?view=job&id=j-1";
    const item = id => document.querySelector(`[data-attempt-id="${id}"]`);
    const offered = id => [...item(id).querySelectorAll('[data-action^="reservation-"]')].map(b => b.dataset.action);
    await until(() => item("a-4"), "job view rendered");
    const offers = ["a-1", "a-2", "a-3", "a-4"].map(offered);
    item("a-1").querySelector('[data-action="reservation-release"]').click();
    const dialog = await until(() => document.querySelector("dialog[open]"), "confirmation");
    const evidence = dialog.querySelector('[name="evidence"]');
    evidence.value = "spool is on the shelf";
    evidence.dispatchEvent(new Event("input", {bubbles:true}));
    [...dialog.querySelectorAll("button")].find(b => b.textContent.trim() === "Release").click();
    await until(() => posted.length && !offered("a-1").length, "released");
    return {offers, posted};
    """
    result = _drive(hub, tmp_path, script, width=390, look="console")
    assert result["offers"] == [["reservation-release", "reservation-keep"], ["reservation-keep"],
                                ["reservation-release"], []]
    assert result["posted"] == [{"choice": "release", "evidence": "spool is on the shelf"}]


@pytest.mark.parametrize("given", ["all", "no circuit", "nothing"])
def test_readiness_sends_only_what_the_server_gave(hub, tmp_path, given):
    """The job view asks the server for the plate's values; a missing one keeps the button off and is named."""
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {user:{id:"op-1", role:"administrator"},
      permissions:{"production.jobs.view":1, "production.fleet.ready":2}};
    const rawApi = window.api;
    const given = "__GIVEN__", sent = [];
    const values = {plate_id:"p-1", plate_revision:3, qualification_id:"q-9", idle_generation:7,
      snapshot:{configuration:"c", tool:"T1", slot:"2", mapping:"ams", physical_revision:"4"},
      circuit_id:"k-1", circuit_revision:5};
    window.api = async (path, body) => {
      if (!path.startsWith("production/")) return rawApi(path, body);
      if (path === "production/fleet/unit-a/readiness") {
        if (!body.review_plate_id) { sent.push(body); return {outcome:"ok"}; }
        if (given === "nothing") throw Object.assign(new Error("not_found"), {status:404});
        return given === "all" ? {outcome:"ok", ...values} : {outcome:"ok", ...values, circuit_id:null};
      }
      if (path === "production/jobs/j-1") return {job_id:"j-1", commands:[],
        plates:[{plate_id:"p-1", revision:3}],
        attempts:[{attempt_id:"a-1", plate_id:"p-1", printer_id:"unit-a", state:"not_started", revision:2}]};
      return {state:"ENABLED", profile:"manual_core", printers:[], more:false};
    };

    location.hash = "#production?view=job&id=j-1";
    (await until(() => document.querySelector('[data-action="readiness"]'), "job view rendered")).click();
    const dialog = await until(() => document.querySelector("dialog[open]"), "readiness dialog");
    const go = dialog.querySelector('[data-action="confirm"]');
    const off = go.getAttribute("aria-disabled") === "true", why = dialog.querySelector(".btn__reason");
    dialog.querySelectorAll('input[type="checkbox"]').forEach(box => box.click());
    go.click();
    if (given === "all") await until(() => sent.length, "confirmed");
    else await new Promise(r => setTimeout(r, 300));
    return {off, why: why ? why.textContent : "", sent};
    """.replace("__GIVEN__", given)
    result = _drive(hub, tmp_path, script, width=390, look="console")
    if given == "all":
        assert not result["off"]
        assert result["sent"] == [{
            "plate_id": "p-1", "plate_revision": 3, "qualification_id": "q-9", "idle_generation": 7,
            "snapshot": {"configuration": "c", "tool": "T1", "slot": "2", "mapping": "ams", "physical_revision": "4"},
            "circuit_id": "k-1", "circuit_revision": 5,
            "checklist": {name: True for name in (
                "bed_cleared", "plate_checked", "tool_checked", "filament_checked", "area_safe")}}]
        return
    assert result["off"] and result["sent"] == []
    assert "circuit" in result["why"] and ("qualification" in result["why"]) == (given == "nothing")
