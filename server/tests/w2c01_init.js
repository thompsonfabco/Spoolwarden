// Runs before the Hub page's own scripts. Wraps fetch so a test can watch the page's requests, hold one real Hub answer back,
// change a field of a real answer, or put a fault in place of an answer the test Hub cannot make (the real answer of that
// route needs PostgreSQL, a failing disk, a second listener). Each use is armed by the test's own arm script, after this one.
(() => {
  const realFetch = window.fetch.bind(window);
  window.__calls = [];          // every request the page made: {key, url, origin, headers, body}
  window.__hold = {};           // "METHOD /path" -> list of release functions (armed: the answer waits for the test)
  window.__fake = {};           // "METHOD /path" or "METHOD origin/path" -> (call) => {status, json} | {reject: true} | {opaque: true} | null
  window.__patch = {};          // "METHOD /path" -> (json) => json: the real answer with a field changed
  const answer = (status, json) => new Response(JSON.stringify(json), { status, headers: { "Content-Type": "application/json" } });
  window.fetch = function (input, init) {
    const url = new URL(typeof input === "string" ? input : input.url, location.href);
    const method = ((init && init.method) || "GET").toUpperCase();
    const key = method + " " + url.pathname;
    const call = { key, url: url.pathname + url.search, origin: url.origin, headers: { ...((init && init.headers) || {}) }, body: init && init.body ? String(init.body) : "" };
    window.__calls.push(call);
    const fake = window.__fake[method + " " + url.origin + url.pathname] || window.__fake[key];
    const made = fake ? fake(call) : null;
    call.answer = made ? Object.keys(made).join() : "real";      // what the page got: a test answer (its fields) or the Hub's own
    let p;
    if (made && made.reject) p = Promise.reject(new TypeError("Failed to fetch"));
    else if (made && made.opaque) p = Promise.resolve(new Response(""));
    else if (made) p = Promise.resolve(answer(made.status || 200, made.json));
    else {
      p = realFetch(input, init);
      const patch = window.__patch[key];
      if (patch) p = p.then((r) => r.clone().json().then((json) => answer(r.status, patch(json))));
    }
    const list = window.__hold[key];
    if (!list) return p;
    return new Promise((res, rej) => list.push(() => p.then(res, rej)));
  };
})();
