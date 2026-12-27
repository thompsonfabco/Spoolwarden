"""Small mends of the phone page: spool numbers, emptied spools, a lost answer, the database banner, notifications after
a new key, filament that is present but not identified, and the Hub page's banner during an Apply."""
from __future__ import annotations

import json

from test_mend_slots_unknown import SERVER, UNTYPED, _cut, _node
from test_web_tools import add, env, item, readers, sm, tools  # noqa: F401  (the fixtures)

CORE = "web/static/app-core.js"  # the phone page's shared code


def _read(path: str) -> str:
    return (SERVER / path).read_text(encoding="utf-8")


def test_an_emptied_spool_found_by_number_is_marked_empty(tools, sm):  # noqa: F811
    a, b = add(sm, item(count=2))
    sm.patch(f"spool/{a}", {"remaining_weight": 0, "archived": True})
    rows = {s["spool_id"]: s for q in (f"#{a}", f"#{b}") for f in tools.find_spools(q)["filaments"] for s in f["spools"]}
    assert rows[a]["emptied"] is True and rows[b]["emptied"] is False
    assert 's.emptied ? SW.t("common_empty")' in _read("web/static/app-spools.js")


def test_a_number_with_its_sign_is_found_among_the_running_low():
    text = _read("web/static/app-spools.js")
    start = text.index("    const number = /^#")
    code = text[start:text.index("\n", text.index("    const shownRows", start))]
    out = _node(f"""
const lowRows = [{{ id: 10, filament: "a" }}, {{ id: 100, filament: "b" }}];
const pick = (q) => {{
{code}
return shownRows.map((r) => r.id); }};
console.log(JSON.stringify([pick("#10"), pick("10"), pick("")]));
""")
    assert out == [[10], [10, 100], [10, 100]]


def test_a_refusal_with_a_sentence_is_said_without_the_request():
    code = _cut(CORE, "export function says", "export function ssoErrorNotice")
    out = _node(f"""
class HubError extends Error {{ constructor(status, m) {{ super(m); this.status = status; }} text() {{ return this.message; }} }}
const SW = {{ HubError, t: (k) => k }}, unconfirmed = () => false;
{code}
console.log(JSON.stringify([says(new HubError(502, "store PATCH spool/1 -> 500: The change may be saved.")),
  says(new HubError(502, "store PATCH spool/1 -> 503"))]));
""")
    assert out == ["The change may be saved.", "store PATCH spool/1 -> 503"]


def test_a_late_good_answer_leaves_the_database_banner():
    code = _cut("web/static/app-offline.js", "  function dbUnavailable", "  const seen = new MutationObserver")
    out = _node(f"""
let now = 0, down = false, dbDown = false, dbBanner = null, dbMessage = "", dbReason = "", dbSince = 0;
const performance = {{ now: () => ++now }}, hubUp = () => {{}}, paintDbDown = () => {{}}, later = () => {{}}, refreshPlace = () => {{}};
{code}
const early = performance.now(); dbUnavailable("m"); dbRestored(early);
const kept = dbDown; dbRestored(performance.now());
console.log(JSON.stringify([kept, dbDown]));
""")
    assert out == [True, False]
    assert "markDbUp(began)" in _read(CORE)


def test_a_subscription_of_an_earlier_key_is_not_shown_as_on():
    code = _cut("web/static/printers.js", "  const stale = async", "  const test = needsHub")
    out = _node(f"""
const b64 = (s) => Uint8Array.from(s, (c) => c.charCodeAt(0));
let shown = [], dropped = [], told = [], said = [], painted = 1;
const pj = async (path, body) => path === "push/key" ? {{ key: "new" }} : told.push([path, body.subscription]);
const window = {{}}, SW = {{ t: (k) => k }}, setState = (word, text) => said.push([word, text]);
const run = async (made) => {{
  const sub = {{ options: {{ applicationServerKey: b64(made).buffer }}, toJSON: () => made, unsubscribe: async () => dropped.push(made) }};
  const ownReg = async () => ({{ pushManager: {{ getSubscription: async () => sub }} }});
  const slot = {{ replaceChildren: () => shown.push(made) }}, makeToggle = () => null, paint = () => {{}};
  {code}
  await new Promise((done) => setTimeout(done, 10));
}};
run("old").then(() => run("new")).then(() => console.log(JSON.stringify([shown, dropped, told, said])));
""")
    assert out == [["new"], ["old"], [["push/unsubscribe", "old"]], [["off", "settings_alerts_forgotten"]]]


def test_filament_present_but_not_identified_counts_as_loaded():
    code = _cut("web/static/printers-helpers.js", "export const slotsOf", "export function sheetAsk")
    out = _node(f"""
const h = (tag, attrs, ...rest) => rest, HEX = /^[0-9A-Fa-f]{{6}}$/;
const t = (key, vars) => key + JSON.stringify(vars || {{}}), SW = {{ swatch: () => null }};
{code}
console.log(JSON.stringify(JSON.stringify(slotStrip({{ ams: [{{ slots: [{json.dumps(UNTYPED)}] }}] }}))));
""")
    assert 'slot_count{\\"loaded\\":1' in out


def test_the_first_answers_of_an_apply_do_not_end_its_quiet_time():
    text = _read("setup_static/setup_core.js")
    head = text[text.index("let applyUntil"):text.index("\n", text.index('addEventListener("sw:restart"'))]
    tail = _cut("setup_static/setup_core.js", "  if ((r.status === 502", '  if (r.status === 403 && data && data.code === "step_up')
    out = _node(f"""
const on = {{}}, document = {{ addEventListener: (n, f) => {{ on[n] = f; }} }};
let downs = 0;
const hooks = {{ hubJobs: () => ({{ down: () => downs++, up: () => {{}} }}) }};
{head}
const answer = (status, hubAnswered) => {{ const r = {{ status }};
{tail}
}};
on["sw:applied"](); answer(200, true); answer(502, false);
const during = downs; on["sw:restart"](); answer(502, false);
console.log(JSON.stringify([during, downs]));
""")
    assert out == [0, 1]


def test_the_probes_own_late_good_answer_leaves_the_database_banner():
    code = (_cut("web/static/app-offline.js", "  function dbUnavailable", "  const seen = new MutationObserver")
            + _cut("web/static/app-offline.js", "  async function probe", "  function hubDown"))
    out = _node(f"""
let now = 0, down = false, dbDown = true, dbBanner = null, dbMessage = "", dbReason = "", dbSince = 0, probing = false, lanRefused = false;
const performance = {{ now: () => ++now }}, hubUp = () => {{}}, paintDbDown = () => {{}}, later = () => {{}}, refreshPlace = () => {{}};
const BASE = "", hubDown = () => {{}}, paintOffline = () => {{}};
let during = () => dbUnavailable("m");      // another request is told "database down" while the probe's is on its way
const fetch = async () => {{ during(); return {{ status: 200 }}; }};
{code}
probe().then(() => {{ const kept = dbDown; during = () => {{}}; return probe().then(() => console.log(JSON.stringify([kept, dbDown]))); }});
""")
    assert out == [True, False]


def test_a_save_drops_an_earlier_weight_updated_and_a_preview_keeps_it():
    code = _cut("web/static/app-spools-sheet.js", "  async function weightGo", "  return { weightForm, showWeight };")
    out = _node(f"""
let wWorking = false, wRev = 0, wKey = null, wShot = {{ rev: 0, value: 1 }};
const actAns = {{ text: "Weight updated" }}, wAns = {{}}, wf = {{ _check: () => null, _control: {{}} }};
const clear = (node) => {{ node.text = ""; }}, wLock = () => {{}}, num = () => 1, act = async () => {{}};      // the save is refused
const SW = {{ t: (k) => k, fieldError: () => {{}} }};
{code}
weightGo(true).then(() => {{ const preview = actAns.text; return weightGo(false).then(() => console.log(JSON.stringify([preview, actAns.text]))); }});
""")
    assert out == ["Weight updated", ""]
