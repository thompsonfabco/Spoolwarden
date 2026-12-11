// MR-AT-X0134: the whole (code) read of the Overview is still out when the page locks again; when it lands late it must
// not paint the unredacted rows over the redacted ones.
const out = {};
location.hash = "#overview";
await until(() => $(".overview__checks") && chip() && !$(".chip--lock .skeleton__line") && window.__seen.some((s) => s.key.startsWith("GET")), "the Overview and its first read");
await until(() => !$('main [aria-busy="true"]:not(button)'), "the first read to settle");
window.__hold["POST /setup/api/overview"] = [];
await unlockWithCode();
await until(() => window.__hold["POST /setup/api/overview"].length, "the whole read to start");
await clickLockNow();
out.state_after_click = SW.lock.state;
await sleep(1500);                                        // the redacted read Lock started comes back and is painted
const held = window.__hold["POST /setup/api/overview"];      // the whole read, still out
delete window.__hold["POST /setup/api/overview"];
out.held_reads = held.length;
held.forEach((f) => f());                                 // the whole answer lands after the relock
await until(() => window.__seen.some((s) => s.key.startsWith("POST")), "the whole answer to arrive");
await sleep(1500);
const words = secretWords();      // what only the whole answer says
if (!words || !words.length) throw new Error("PRECONDITION: the whole answer says nothing the redacted one does not; no oracle");
out.secret_words = words.slice(0, 12);
out.state_at_end = SW.lock.state;
out.leaked_after_late_answer = leaked(words).slice(0, 12);
return out;
