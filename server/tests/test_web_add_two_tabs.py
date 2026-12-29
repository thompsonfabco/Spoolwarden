"""Add spools in two real tabs of one browser, with the real Hub and inventory: a card that any tab has added is never offered
again as a draft, a card that was not added is never lost, and no tab clears the unsaved card of another tab.

The script runs in a plain file of the Hub, not in the app, so only the tabs it opens take part. Each tab is opened by a real
click; storage events, the tab's own storage, reloading and closing are the browser's."""
import pytest

from fakes import serving
from spoolwarden import config
from test_save_replay import rig  # noqa: F401
from test_save_web_unit import PUBLIC, hub, unit  # noqa: F401
from test_web_app_audit import _drive

pytestmark = pytest.mark.browser_audit      # the browser group of 2 workers

# what every course starts with: opening a tab, acting in it, and reading the stored drafts
TABS = r"""
const DRAFT = 'spoolwarden.draft.add';                                     // the stored draft; DRAFT + '-new' is the second slot
const wait = async (what, look, ms = 15000) => { for (const t0 = Date.now(); ;) { const v = look(); if (v) return v; if (Date.now() - t0 > ms) throw new Error('two tabs: ' + (typeof what === 'function' ? what() : what)); await sleep(50); } };
const need = (what, ok) => { if (!ok) throw new Error('two tabs: ' + what); };
const opener = document.body.appendChild(document.createElement('button'));  // a real click on it opens a tab
opener.style.cssText = 'position:fixed;inset:0;z-index:9'; opener.textContent = 'Open';
const stored = () => [DRAFT, DRAFT + '-new'].flatMap((k) => (JSON.parse(localStorage.getItem(k)) || { items: [] }).items.map((i) => i.name)).sort().join();
// One tab: what a person sees and does in it
const tabOf = (w) => {
  const all = (s) => [...w.document.querySelectorAll(s)], one = (s) => w.document.querySelector(s), says = (s) => (one(s) ? one(s).textContent.replace(/\s+/g, ' ') : '');
  const button = (label) => all('.add button').find((b) => b.textContent.trim() === label);
  const field = (root, label) => [...root.querySelectorAll('.field')].find((f) => f.querySelector('.field__label')?.firstChild.textContent.trim() === label).querySelector('input, textarea');
  const type = (card, label, v) => { const el = field(card, label);
    el.value = v; for (const name of ['input', 'change']) el.dispatchEvent(new w.Event(name, { bubbles: true })); };
  const bar = (label) => wait(() => 'the bar should say ' + label + ', it says ' + says('.add__bar'), () => { const b = one('.add__bar-btn'); return b.textContent.trim().startsWith(label) && b.getAttribute('aria-disabled') !== 'true' && b.getAttribute('aria-busy') !== 'true' && b; });
  const me = { w, says, bar, type, cards: () => all('.add__card'), names: () => me.cards().map((c) => field(c, 'Name').value).sort().join(), offer: () => !!button('Restore them'),
    ready: () => wait('the page is drawn', () => w.document.readyState === 'complete' && one('.add__bar-text') && !one('[aria-busy="true"]:not(button)')),
    make: async (name) => { button('New filament').click(); const card = me.cards().pop(); type(card, 'Brand', 'Elegoo'); type(card, 'Name', name); type(card, 'Material', 'PLA'); type(card, 'Empty spool weight', '160'); },
    restore: async () => { button('Restore them').click(); await wait('the restored card', () => me.cards().length); },
    preview: async () => { (await bar('Preview')).click(); await wait('the preview', () => one('.add__result-row')); await bar('Add'); },
    send: async () => { (await bar('Add')).click(); },
    add: async () => { await me.preview(); await me.send(); await me.done(); },
    lose: () => { const real = w.fetch.bind(w); w.fetch = async (u, i) => { const r = await real(u, i); return String(u).includes('/api/add') ? new w.Response('{"error":"Lost reply"}', { status: 500, headers: { 'Content-Type': 'application/json' } }) : r; }; return () => { w.fetch = real; }; },
    again: async () => { (await bar('Try again')).click(); },
    done: () => wait('the spools are added', () => /Added \d+ spool/.test(says('.add__added'))),
    told: () => wait('it says the other tab keeps the draft', () => one('.add__other')),
    reload: async () => { w.__old = true; w.location.reload(); await wait('the page loads again', () => !w.__old && w.document.readyState === 'complete' && w.document.querySelector('.add__bar-text')); await me.ready(); },
    close: async () => { w.close(); await wait('the tab is closed', () => w.closed); } };
  return me;
};
const tab = async () => { let w = null; opener.onclick = () => { w = window.open('/intake#add', '_blank'); };
  __drive(JSON.stringify({ click: [40, 40] })); await wait('the tab opens', () => w && w.location.pathname === '/intake' && w.document.querySelector('.add__bar-text'));
  const t = tabOf(w); await t.ready(); return t; };
// What a tab opened now offers, by name; it is closed again
const offered = async () => { const t = await tab(), names = t.offer() ? stored() : ''; if (t.offer()) { await t.restore(); need('the offer is the stored draft', t.cards().length === names.split(',').length); } await t.close(); return names; };
const kept = (names) => wait(() => 'the draft should have ' + names + ', it has ' + stored(), () => stored() === names);
"""
OLDER_HUB = r"""
const older = (t) => { const real = t.w.fetch.bind(t.w); t.w.fetch = async (u, i) => { const r = await real(u, i); if (!String(u).includes('/api/add')) return r;
  const body = await r.json(); delete body.save_replay_v1; return new t.w.Response(JSON.stringify(body), { status: r.status, headers: { 'Content-Type': 'application/json' } }); }; };
"""      # a Hub that knows no save ids: its preview does not name them
COURSES = {      # the course, and how many spools it adds
    "both_tabs_show_the_card": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); await a.told();
  await a.add();
  need('the draft is empty', stored() === '');
  await b.reload(); need('the second tab does not offer it', !b.offer());
  await a.reload(); need('the first tab does not offer it', !a.offer());
  await b.close(); return offered();
""", 1, ""),
    "a_hub_without_save_ids": (OLDER_HUB + r"""
  const a = await tab(); older(a); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); await a.told();
  await a.add(); await b.reload(); need('the second tab does not offer it', !b.offer());
  await b.close(); return offered();
""", 1, ""),
    "offered_beside_an_own_card": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); need('it is offered', b.offer()); await b.make('Blue'); await kept('Blue,Red'); await a.told();
  await a.add(); await wait('the open offer goes', () => !b.offer());
  need('the card of the second tab stays', b.cards().length === 1 && stored() === 'Blue');
  await b.close(); return offered();
""", 1, "Blue"),
    "the_second_tab_keeps_its_own_cards": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); await b.make('Blue'); await kept('Blue,Red'); await a.told();
  await a.add(); await b.make('Green'); await kept('Blue,Green');
  await b.close(); return offered();
""", 1, "Blue,Green"),
    "changed_in_the_second_tab": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); b.type(b.cards()[0], 'Name', 'Crimson'); await kept('Crimson'); await a.told();
  await a.add(); await b.close(); return offered();
""", 1, "Crimson"),
    "changed_after_the_first_tab_added_it": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); await a.told(); await a.add(); await kept('');
  b.type(b.cards()[0], 'Name', 'Crimson'); await kept('Crimson'); await b.close(); return offered();
""", 1, "Crimson"),
    "changed_in_the_first_tab": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); await a.told(); a.type(a.cards()[0], 'Name', 'Crimson');
  await a.add(); await b.close(); return offered();
""", 1, "Red"),
    "changed_and_added_in_the_second_tab": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); await a.reload(); await a.restore(); await kept('Red'); await b.told();
  b.type(b.cards()[0], 'Name', 'Blue'); await b.add();
  need('the first tab still has its card', a.names() === 'Red'); await b.close(); await a.close(); return offered();
""", 1, "Red"),
    "both_add_the_same_card": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); await a.told(); b.type(b.cards()[0], 'Spools', '2');
  await a.add(); await b.add(); await b.close(); await a.close(); return offered();
""", 3, ""),
    "three_tabs_with_two_offers": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(), c = await tab(); need('both offer it', b.offer() && c.offer());
  await a.add(); await wait('both offers go', () => !b.offer() && !c.offer());
  for (const t of [a, b, c]) await t.reload(); need('no tab offers it after a reload', ![a, b, c].some((t) => t.offer()));
  for (const t of [a, b, c]) await t.close(); return offered();
""", 1, ""),
    "storage_is_full_when_it_is_added": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); await a.told(); await b.close();
  const room = a.w.Storage.prototype.setItem; a.w.Storage.prototype.setItem = function () { throw new a.w.DOMException('full', 'QuotaExceededError'); };
  await a.add(); a.w.Storage.prototype.setItem = room; await a.close(); return offered();
""", 1, ""),
    "the_answer_is_lost_and_the_second_tab_asks_again": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.restore(); await b.make('Blue'); await kept('Blue,Red'); await a.told();
  await a.preview(); a.lose(); await a.send(); await a.bar('Try again'); await a.close();
  await b.again(); await b.done();
  need('the card that was not sent stays', b.cards().length === 1); await kept('Blue'); await b.close(); return offered();
""", 1, "Blue"),
    "a_draft_of_an_older_page": (r"""
  const first = await tab(); await first.make('Red'); await first.make('Blue'); await kept('Blue,Red'); await first.close();
  const d = JSON.parse(localStorage.getItem(DRAFT)); for (const it of d.items) delete it._key; localStorage.setItem(DRAFT, JSON.stringify(d));
  const a = await tab(), b = await tab(); await a.restore(); await a.add();
  await wait('the open offer goes', () => !b.offer()); await b.close(); return offered();
""", 2, ""),
    "changed_after_the_first_tab_sent_it": (r"""
  const b = await tab(); await b.make('Red'); await kept('Red');
  const a = await tab(); await a.restore(); await b.told();
  await a.preview(); a.lose(); await a.send(); await a.bar('Try again');
  await b.bar('Try again'); b.type(b.cards()[0], 'Name', 'Blue'); await b.again(); await b.done();
  need('the changed card stays on the screen', b.names() === 'Blue');
  await b.add(); await b.close(); await a.close(); return offered();
""", 2, ""),
    "typed_while_the_answer_is_lost": (r"""
  const b = await tab(); await b.make('Red'); await kept('Red');
  const a = await tab(); await a.restore(); await b.told();
  await a.preview(); a.lose(); await a.send(); await a.bar('Try again');
  await b.bar('Try again'); await b.make('Green'); b.type(b.cards()[0], 'Name', 'Blue'); await b.again(); await b.done();
  need('both typed cards stay on the screen', b.names() === 'Blue,Green');
  await b.close(); await a.close(); return offered();
""", 1, ""),
    "a_note_with_the_added_card": (r"""
  const a = await tab(); await a.make('Red'); a.type(a.w.document, 'Note for the Label Reader', 'Shelf two'); await kept('Red');
  await wait('the note is kept', () => JSON.parse(localStorage.getItem(DRAFT)).note === 'Shelf two');
  const b = await tab(); await b.restore(); await a.reload(); await a.restore(); await kept('Red'); await b.told();
  await b.add(); await a.close(); await b.close(); return offered();
""", 1, ""),
    "the_second_tab_adds_only_its_own": (r"""
  const a = await tab(); await a.make('Red'); await kept('Red');
  const b = await tab(); await b.make('Blue'); await kept('Blue,Red'); await b.add(); await kept('Red');
  need('the first card is still offered there', b.offer()); await b.close(); await a.close(); return offered();
""", 1, "Red"),
}


@pytest.fixture
def page(unit):  # noqa: F811
    """The address of the web page service in front of a real Hub with a real inventory, for a browser."""
    async def at_its_address(scope, receive, send):      # the service answers a change only from its public https address; this server is plain http
        if scope["type"] == "http":
            scope["headers"] = [(k, PUBLIC.encode() if k == b"origin" else v) for k, v in scope["headers"]]
        await unit.client.app(scope, receive, send)

    running = serving.start(at_its_address)
    try:
        yield running.url + "/intake"
    finally:
        running.stop()


@pytest.mark.parametrize("name", COURSES)
def test_an_added_card_is_not_offered_again_and_no_other_is_lost(page, rig, tmp_path, name):  # noqa: F811
    script, added, left = COURSES[name]
    if "note" in name:      # the note field is in the Label Reader's group
        cfg = config.load_raw()
        config.save({**cfg, "modules": {**cfg["modules"], "ai_intake": True}})
    assert _drive(page + "/app.css", tmp_path, TABS + script, 1280, "light") == left
    assert len(rig.spools()) == added
