import assert from "node:assert/strict";
import test from "node:test";
import { troubleshootingGuide, guidedSteps } from "../server/spoolwarden/setup_static/setup_troubleshooting.js";

test("failed checks use a fixed diagnostic guide while healthy and disabled checks add no instructions", () => {
  assert.equal(troubleshootingGuide("hub.inventory", "fail", true).step, "guide_inventory");
  assert.equal(troubleshootingGuide("spoolman.reachable", "fail", true).step, "guide_unknown");
  assert.equal(troubleshootingGuide("label-reader.local", "info", true), null);
  assert.equal(troubleshootingGuide("hub.storage", "ok", true), null);
});

test("unknown failures use the protected report flow without exposing supplied text or commands", () => {
  const h = (tag, props, ...children) => ({ tag, props, children, append(...kids) { this.children.push(...kids); } });
  globalThis.SW = { h, t: key => key };
  const row = { state: "fail", key: "https://untrusted.invalid", text: "sensitive-details", fix: "dangerous-command" };
  const guide = JSON.stringify(guidedSteps(row, true));
  assert.match(guide, /guide_unknown/);
  assert.match(guide, /#logs/);
  assert.doesNotMatch(guide, /untrusted|sensitive-details|dangerous-command|report\/download/);
  assert.doesNotMatch(JSON.stringify(guidedSteps(row, false)), /#logs/);
  const storage = JSON.stringify(guidedSteps({ key: "hub.storage", state: "fail" }, true));
  assert.match(storage, /--directory \/path\/to\/test-directory --samples 2000 --batch-size 16/);
  assert.doesNotMatch(storage, /"button"/);
});

test("a failed storage locations check names its own steps without a command or a telemetry step", () => {
  const h = (tag, props, ...children) => ({ tag, props, children, append(...kids) { this.children.push(...kids); } });
  globalThis.SW = { h, t: key => key };
  const guide = JSON.stringify(guidedSteps({ key: "hub.storage-locations", state: "fail" }, true));
  assert.match(guide, /guide_locations/);
  assert.doesNotMatch(guide, /"code"|guide_qualifier|guide_storage|guide_unknown/);
  assert.equal(troubleshootingGuide("hub.storage-locations", "ok", true), null);
  assert.equal(troubleshootingGuide("hub.invented", "fail", true).step, "guide_unknown");
});
