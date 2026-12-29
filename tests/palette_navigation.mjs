// RTA-X0071. Let the browser move focus and reveal each pill by itself.
import assert from "node:assert/strict";

export default async function paletteNavigation(page) {
  const hub = await page.eval('location.pathname.startsWith("/setup")');
  const start = hub ? "spools" : "add";
  const end = hub ? "enterprise" : "settings";
  const links = ".shell > .nav a.nav__item[href]";
  const pill = name => `${links}[href="#${name}"]`;
  const panel = (name, content) => page.waitFor(`location.hash === "#${name}" &&
    document.querySelector('main .page[data-section="${name}"] ${content}')?.getClientRects().length`, `rendered ${name}`);
  const home = () => panel(start, hub ? ".coll--spools .coll__item" : ".add__bar");
  await home();
  await page.eval('SW.setLook("palette"); document.fonts.ready.then(() => true)');
  assert.deepEqual(await page.eval("[innerWidth, innerHeight, document.documentElement.dataset.look]"), [page.width, 400, "palette"]);

  const names = await page.eval(`[...document.querySelectorAll('${links}')]
    .filter(a => a.getClientRects().length && getComputedStyle(a).visibility === "visible")
    .map(a => a.hash.slice(1))`);
  assert(names.includes(start));
  assert.equal(names.at(-1), end);
  const reachable = async (name, keyboard) => {
    const state = await page.eval(`(() => {
      const a = document.querySelector('${pill(name)}');
      const r = a.getBoundingClientRect();
      return { focused: document.activeElement === a, top: r.top, bottom: r.bottom,
        visible: r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth,
        clear: a.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)) };
    })()`);
    page.log({ name, keyboard, ...state });
    assert(state.visible && state.clear && (!keyboard || state.focused), `unreachable ${name}`);
  };

  // Skip link and toolbar controls precede the first pill.
  for (let i = 0; i < 20; i++) {
    await page.press("Tab");
    if (await page.eval(`document.activeElement.matches('${links}')`)) break;
  }
  for (const [index, name] of names.entries()) {
    if (index) await page.press("Tab");
    await reachable(name, true);
  }
  await page.press("Enter");
  await panel(end, hub ? ":is(.empty, .ent__nav)" : ".settings__group");
  // The driver's click centres its target, so check reachability before calling it.
  await reachable(start, false);
  await page.click(pill(start));
  await home();
}
