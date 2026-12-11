// Runs before the Hub page's own scripts. Wraps fetch so a test can hold back the page's real Hub answer for one route
// until it says so (window.__hold["METHOD /path"] = [] arms it; each held call pushes its release function). The bytes
// are the Hub's own answer: only the time it reaches the page is controlled. Also records each overview answer.
(() => {
  const realFetch = window.fetch.bind(window);
  window.__hold = {};          // armed holds, "METHOD /path" -> list of release functions
  window.__seen = [];          // overview answers as the page received them: {key, body}
  window.fetch = function (input, init) {
    const url = new URL(typeof input === "string" ? input : input.url, location.href);
    const key = ((init && init.method) || "GET").toUpperCase() + " " + url.pathname;
    const p = realFetch(input, init).then((r) => {
      if (url.pathname.endsWith("/setup/api/overview")) r.clone().json().then((body) => window.__seen.push({ key, body }), () => {});
      return r;
    });
    const list = window.__hold[key];
    if (!list) return p;
    return new Promise((res, rej) => list.push(() => p.then(res, rej)));
  };
})();
