// The Getting started checklist card shown on Overview until every step is done or hidden. Also the demo's two parts of the
// page: "Just looking? Try the demo" in the card, and the demo banner with Leave demo that setup.js keeps on every section.
import { api, getState, setState, needCode, theCode, hubText } from "./setup_core.js";

let refreshHook = async () => {};
let pageTitleHook = () => null;

export function registerStartHooks({ refresh, pageTitle }) {
  if (refresh) refreshHook = refresh;
  if (pageTitle) pageTitleHook = pageTitle;
}

const ACTION_KEYS = {
    features: "start_go_features",
    printer: "printers_add",
    slots: "printers_map_slots",
    phone: "start_go_devices",
    pc: "start_go_devices",
    spool: "start_open_web_app",
    backup: "settings_backups_now",
  };
  const KEEP_KEYS = {
    name: "start_keep_name",
    storage: "start_keep_storage",
    features: "start_keep_features",
  };

  function el(tag, props, ...kids) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v === undefined || v === null) continue;
      if (k === "on") {
        for (const [ev, fn] of Object.entries(v)) node.addEventListener(ev, fn);
      } else if (k === "class") {
        node.className = v;
      } else if (k in node && k !== "list" && k !== "style") {
        node[k] = v;
      } else {
        node.setAttribute(k, v);
      }
    }
    for (const kid of kids.flat()) {
      if (kid != null && kid !== false) {
        node.append(kid instanceof Node ? kid : String(kid));
      }
    }
    return node;
  }

  function sw() {
    return window.SW || {};
  }

  function t(key, vars) {
    const s = sw();
    return typeof s.t === "function" ? s.t(key, vars) : key;
  }

  function button(label, opts) {
    const s = sw();
    if (typeof s.btn === "function") return s.btn(label, opts);
    const cls = (opts && opts.cls) || "btn--primary";
    const attrs = { type: "button", class: "btn " + cls, textContent: label };
    if (opts && opts.action) attrs["data-action"] = opts.action;
    const b = el("button", attrs);
    if (opts && opts.run) b.addEventListener("click", (ev) => opts.run(ev));
    return b;
  }

  function statusTag(kind, text) {
    const s = sw();
    if (typeof s.status === "function") return s.status(kind, { small: true, text });
    return el("span", { class: "start__state", textContent: text });
  }

  function showResult(box, kind, msg) {
    const s = sw();
    if (typeof s.result === "function") {
      s.result(box, kind, msg);
      return;
    }
    box.dataset.state = kind || "";
    box.textContent = msg || "";
  }

  // switches the demo on or off (the page's api(), behind the unlock dialog); resolves with the reply, null when the dialog was cancelled
  async function demoSend(on) {
    let r = null;
    await needCode(async () => { r = await api("demo", { on, code: theCode() }); });
    return r;
  }

  // the banner on every section: kept in `main` while the Hub's state says `demo: true`, gone when it does not
  let demoHost = null;
  function demoBar(on, main) {
    if (!on || !main) {
      if (demoHost) demoHost.remove();
      demoHost = null;
      return;
    }
    if (demoHost && demoHost.isConnected) return;
    const leave = button(t("demo_leave"), { cls: "btn--ghost", action: "leave-demo", run: () => demoLeave() });
    demoHost = el("div", { class: "demo-bar" }, sw().banner({ kind: "info", text: t("demo_banner"), actions: [leave] }));
    main.prepend(demoHost);
  }

  // Leave demo asks once, then the Hub deletes the demo's folder; the page reads its state again (the banner goes with `demo`)
  // (`after`: Settings > General's Leave demo says its result there once the page has read its state)
  async function demoLeave(after) {
    const out = await sw().ask({
      kind: "destructive", title: t("demo_leave_title"), text: t("demo_leave_text"), confirm: t("demo_leave"),
      run: async (_, { result }) => {
        let r = null;
        await needCode(async () => {
          try {
            r = await api("demo", { on: false, code: theCode() });
          } catch (e) {
            if (e.locked) throw e;
            if (e.status === 409 && e.data && (e.data.code === "not_in_demo" || e.data.error === "not_in_demo")) {
              r = { ok: true, alreadyOff: true };
            } else {
              sw().result(result, "bad", typeof hubText === "function" ? hubText(e.message) : e.message);
            }
          }
        });
        return r || false;
      },
    });
    if (!out) return null;
    // The Hub is out of the demo: the banner and the Settings row say so now, not only after the state read below has come back.
    setState({ ...getState(), demo: false });
    demoBar(false);
    document.dispatchEvent(new Event("sw:demo-changed"));
    await refreshHook();
    if (after) after(out);
    return out;
  }

  // the sentence of a refused switch-on: a Hub with data answers by its code `not_empty` (Getting started and Settings read it alike)
  // (a 404 is a Hub that does not have the demo's route: this version cannot switch it on)
  const demoRefusal = (e) => (e.data && e.data.code === "not_empty" ? t("demo_not_empty") : e.status === 404 ? t("demo_not_mountable") : e.message);

  function hubName(step, opts) {
    if (opts && opts.hubName) return opts.hubName;
    const m = /"([^"]+)"/.exec(String((step && step.line) || ""));
    return m ? m[1] : "Hub";
  }

  function webAppHref(target, opts) {
    if (opts && opts.webUrl) return opts.webUrl;
    const frag = String(target || "").slice(4);
    const base = location.pathname.replace(/\/(setup)?\/?$/, "");
    return base + "/intake" + (frag ? "#" + frag : "");
  }

  async function askApi(opts, body) {
    if (opts?.api) return opts.api(body);
    if (body !== undefined && !opts?.fetch && typeof needCode === "function" && typeof api === "function" && typeof theCode === "function") {
      let data;
      await needCode(async () => {
        data = await api("start", { ...body, code: theCode() });
      });
      return data;
    }
    const fn = (opts && opts.fetch) || window.fetch.bind(window);
    const init = body === undefined
      ? { method: "GET", credentials: "same-origin", cache: "no-store" }
      : {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        };
    let r;
    try {
      r = await fn("/setup/api/start", init);
    } catch {
      throw new Error(t("common_hub_no_answer"));
    }
    let data;
    try {
      data = await r.json();
    } catch {
      data = { error: "HTTP " + r.status };
    }
    if (!r.ok || (data && data.error)) {
      throw new Error(sw().unconfirmedText(data) || (data && data.error) || ("HTTP " + r.status));
    }
    return data;
  }

  function skeletonCard() {
    return el(
      "section",
      { class: "card start start--loading", "aria-busy": "true", "aria-label": t("start_title") },
      el("div", { class: "skeleton__line start__skel-title", "aria-hidden": "true" }),
      el("div", { class: "skeleton__line", "aria-hidden": "true" }),
      el("div", { class: "skeleton__line", "aria-hidden": "true" }),
      el("div", { class: "skeleton__line", "aria-hidden": "true" })
    );
  }

  function stateBadge(state) {
    if (state === "done") return statusTag("ok", t("start_state_done"));
    if (state === "next") return el("span", { class: "start__badge start__badge--next", textContent: t("start_state_next") });
    return el("span", { class: "start__badge start__badge--open muted", textContent: t("start_state_not_yet") });
  }

  function gettingStartedCard(mount, opts) {
    const options = opts || {};
    const completeDelayMs = typeof options.completeDelayMs === "number" ? options.completeDelayMs : 3000;
    let busy = false;
    let hideTimer = null;

    function notify(data) {
      if (typeof options.onChange === "function") options.onChange(data);
    }

    function setTriggerBusy(trigger, on) {
      if (!trigger || !trigger.isConnected) return;
      const s = sw();
      if (on) {
        if (typeof s.busy === "function") s.busy(trigger, t("common_working"));
        else trigger.disabled = true;
      } else {
        if (typeof s.idle === "function") s.idle(trigger);
        else trigger.disabled = false;
      }
    }

    async function post(payload, trigger, errBox) {
      if (busy) return;
      busy = true;
      setTriggerBusy(trigger, true);
      if (errBox) showResult(errBox, null, "");
      try {
        const fresh = await askApi(options, payload);
        if (!fresh) return;
        paint(fresh);
        notify(fresh);
        settle(fresh);
      } catch (e) {
        if (errBox) showResult(errBox, "bad", e.message);
      } finally {
        busy = false;
        setTriggerBusy(trigger, false);
      }
    }

    // after Hide, Show or Keep the pressed button is gone with the card it was in: the focus goes to the control in its place
    // (Show after Hide; the Next step's button, else Hide, after Show or Keep; the title when all is set), never to the top of
    // the page, and the new count is announced (SR-12)
    function settle(data) {
      const pick = (sel) => mount.querySelector(sel);
      const target = data.show
        ? pick(".start__step--next .start__act") || pick('[data-action="start-hide"]') || pick(".start__title")
        : pick('[data-action="start-show"]');
      if (target) target.focus();
      const s = sw();
      if (typeof s.announce === "function" && data.total) {
        s.announce(t(data.show ? "start_count" : "start_line", { done: data.done, total: data.total }));
      }
    }

    function actionControl(step) {
      const key = ACTION_KEYS[step.id] || "start_open_settings";
      const label = t(key);
      const isNext = step.state === "next";
      const cls = isNext ? "btn--primary btn--small start__act" : "btn--ghost btn--small start__act";
      if (step.target && String(step.target).startsWith("web:")) {
        return el("a", {
          class: "btn " + cls,
          href: webAppHref(step.target, options),
          textContent: label,
        });
      }
      return button(label, {
        cls,
        action: "start-go-" + step.id,
        run: () => {
          if (step.id === "reader") window.__swReaderArrived = true;
          if (step.target) location.hash = step.target;
        },
      });
    }

    function keepControl(step, errBox) {
      const key = KEEP_KEYS[step.id];
      if (!key || step.state === "done") return null;
      const vars = step.id === "name" ? { name: hubName(step, options) } : undefined;
      return button(t(key, vars), {
        cls: "btn--ghost btn--small start__keep",
        action: "start-keep-" + step.id,
        run: (ev) => post({ keep: step.id }, ev.currentTarget, errBox),
      });
    }

    function doneControl(step, errBox) {
      if (step.state === "done") return null;
      return button(t("start_i_did_this"), {
        cls: "btn--ghost btn--small start__done",
        action: "start-done-" + step.id,
        run: (ev) => post({ done: step.id }, ev.currentTarget, errBox),
      });
    }

    // "Just looking? Try the demo": refused on a Hub with data (409 `not_empty`), said here; otherwise the page reads its state again
    // the click of "Try with sample data" (also "Just looking? Try the demo"): switch the demo on, then read the state again
    function sampleRun(box) {
      return async (ev) => {
        const trigger = ev.currentTarget;
        if (busy) return;
        busy = true;
        setTriggerBusy(trigger, true);
        showResult(box, null, "");
        try {
          const r = await (options.demo || demoSend)(true);
          if (r) await refreshHook();
        } catch (e) {
          showResult(box, "bad", demoRefusal(e));
        } finally {
          busy = false;
          setTriggerBusy(trigger, false);
        }
      };
    }

    function demoRow() {
      const S = getState();
      if (S && (S.demo || S.demo_available !== true)) return null;      // no demo can start here (no flag counts as none): none is offered
      const box = el("div", { class: "result result--block", role: "status" });
      const go = button(t("start_demo_try"), { cls: "btn--ghost btn--small start__demo-go", action: "start-demo", run: sampleRun(box) });
      return el("div", { class: "start__demo" }, el("span", { class: "muted", textContent: t("start_demo_lead") }), go, box);
    }

    // the empty-inventory first run (plan 5.1(5)): the Hub names the ways to start in `first_run.options`, with their texts
    function firstRunRow(data) {
      const f = data.first_run;
      if (!f || !Array.isArray(f.options) || !f.options.length) return null;
      const S = getState();
      const box = el("div", { class: "result result--block", role: "status" });
      const kids = f.options.map((o) => {
        if (o.id === "add") return el("a", { class: "btn btn--primary btn--small", "data-action": "first-run-add", href: webAppHref(o.target, options), textContent: o.line });
        if (o.id === "sample") return S && (S.demo || S.demo_available !== true) ? null : button(o.line, { cls: "btn--ghost btn--small", action: "first-run-sample", run: sampleRun(box) });
        return null;
      });
      return el("div", { class: "start__first" }, ...kids, box);
    }

    function stepRow(step, phoneOpen, errBox) {
      const classes = ["start__step"];
      if (step.state === "next") classes.push("start__step--next");
      else if (step.state === "done") classes.push("start__step--done");
      const metaKids = [
        el("div", { class: "start__step-top" },
          stateBadge(step.state),
          el("span", { class: "start__step-title", textContent: t("start_step_" + step.id) })),
        step.line ? el("p", { class: "muted start__step-line", textContent: step.line }) : null,
        step.id === "spool" && phoneOpen && step.state !== "done"
          ? el("p", { class: "muted start__step-note", textContent: t("start_do_from_phone") })
          : null,
      ];
      const acts = [];
      if (step.state !== "done") {
        const keep = keepControl(step, errBox);
        if (keep) acts.push(keep);
        const done = doneControl(step, errBox);
        if (done) acts.push(done);
        acts.push(actionControl(step));
      }
      return el(
        "li",
        { class: classes.join(" "), "data-step": step.id, "data-state": step.state },
        el("div", { class: "start__step-body" }, ...metaKids),
        acts.length ? el("div", { class: "start__step-actions" }, ...acts) : null
      );
    }

    function paintHidden(data) {
      const errBox = el("div", { class: "result result--block", role: "status" });
      const row = el(
        "div",
        { class: "start__hidden" },
        el("span", { class: "muted start__hidden-line", textContent: t("start_line", { done: data.done, total: data.total }) }),
        button(t("start_show"), {
          cls: "btn--ghost btn--small start__show",
          action: "start-show",
          run: (ev) => post({ hide: false }, ev.currentTarget, errBox),
        }),
        errBox
      );
      mount.replaceChildren(row);
    }

    function paint(data) {
      if (hideTimer) {
        clearTimeout(hideTimer);
        hideTimer = null;
      }
      if (!data) {
        mount.replaceChildren();
        return;
      }
      if (!data.show) {
        if (data.hidden && !data.finished) paintHidden(data);
        else mount.replaceChildren();
        return;
      }
      const steps = Array.isArray(data.steps) ? data.steps : [];
      const allSet = data.total > 0 && data.done >= data.total;
      const errBox = el("div", { class: "result result--block", role: "status" });
      const phoneOpen = steps.some((s) => s.id === "phone" && s.state !== "done");
      const head = el(
        "div",
        { class: "start__head" },
        el(
          "div",
          { class: "start__head-text" },
          el("h2", { class: "start__title", tabindex: "-1", textContent: t("start_title") }),
          el("span", { class: "muted start__count", textContent: t("start_count", { done: data.done, total: data.total }) })
        ),
        !allSet
          ? button(t("start_hide"), {
              cls: "btn--ghost btn--small start__hide",
              action: "start-hide",
              run: (ev) => post({ hide: true }, ev.currentTarget, errBox),
            })
          : null
      );
      const restore = data.restore_offer
        ? el(
            "div",
            { class: "start__restore" },
            el("span", { class: "muted", textContent: t("start_restore_row") }),
            button(t("start_restore_button"), {
              cls: "btn--ghost btn--small",
              action: "start-restore",
              run: () => { location.hash = "#settings/backups"; },
            })
          )
        : null;
      const doneBanner = allSet
        ? el("div", { class: "start__allset" }, statusTag("ok", t("start_all_set")))
        : null;
      const list = allSet ? null : el("ol", { class: "start__steps" }, ...steps.map((s) => stepRow(s, phoneOpen, errBox)));
      const card = el(
        "section",
        { class: allSet ? "card start start--allset" : "card start", "aria-label": t("start_title") },
        head,
        restore,
        doneBanner,
        errBox,
        allSet ? null : firstRunRow(data),
        list,
        allSet || data.first_run ? null : demoRow()
      );
      mount.replaceChildren(card);
      if (allSet) {
        hideTimer = setTimeout(() => {
          hideTimer = null;
          const titleEl = pageTitleHook();
          if (mount.contains(document.activeElement) && titleEl && titleEl.isConnected) {
            titleEl.focus({ preventScroll: true });
          }
          mount.replaceChildren();
        }, completeDelayMs);
      }
    }

    async function load() {
      mount.replaceChildren(skeletonCard());
      try {
        const data = await askApi(options);
        paint(data);
        notify(data);
        return data;
      } catch (e) {
        const s = sw();
        if (typeof s.errorState === "function") {
          mount.replaceChildren(s.errorState({ title: t("start_title"), text: (e && e.message) || t("common_hub_no_answer"), onTry: load }));
        } else {
          mount.replaceChildren();
        }
        notify(null);
        return null;
      }
    }

    load();
    return { refresh: load };
  }

  globalThis.gettingStartedCard = gettingStartedCard;
  globalThis.startDemoBar = demoBar;
  globalThis.startDemoSend = demoSend;
  globalThis.startDemoLeave = demoLeave;
  globalThis.startDemoRefusal = demoRefusal;

export { gettingStartedCard, demoBar as startDemoBar, demoSend as startDemoSend, demoLeave as startDemoLeave, demoRefusal as startDemoRefusal };
