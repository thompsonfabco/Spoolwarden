"""Exercise the Apps Script quota helper with a deterministic competing writer."""

import subprocess
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "google_apps_script_feedback.js"  # the Apps Script that takes in feedback


class FeedbackQuotaTests(unittest.TestCase):
    def test_shared_quota(self):
        subprocess.run(["node", "-e", HARNESS, str(SCRIPT)], check=True)


# Node script: runs it with fake Google services and a second request in the middle of the first
HARNESS = r"""
const assert = require("assert").strict;
const vm = require("vm");
const source = require("fs").readFileSync(process.argv[1], "utf8");
const today = "2026-12-16";
const state = { QUOTA_DATE: today, QUOTA_COUNT: "49", QUOTA_BYTES: "100" };
let owner = null;
let competing;
let writes = 0;
const props = {
  getProperty(key) { return state[key]; },
  setProperties(values) {
    // Interrupt the first request after its reads, just before it commits.
    if (++writes === 1) competing = reserve(8);
    Object.assign(state, values);
  },
};
const context = {
  Date: class extends Date { constructor() { super(today + "T12:00:00Z"); } },
  PropertiesService: { getScriptProperties: () => props },
  LockService: {
    getScriptLock() {
      return {
        tryLock() {
          if (owner) return false;
          owner = this;
          return true;
        },
        releaseLock() {
          assert.equal(owner, this);
          owner = null;
        },
      };
    },
  },
};
const reserve = vm.runInNewContext(source + "\ncheckAndUpdateDailyQuota", context);
assert.equal(reserve(8).ok, true);
assert.equal(competing.ok, false, "both requests were granted the last slot");
assert.equal(owner, null);
assert.equal(writes, 1);
assert.equal(state.QUOTA_COUNT, "50");
assert.equal(state.QUOTA_BYTES, "108");

assert.match(reserve(8).error, /count cap/);
assert.equal(owner, null);
state.QUOTA_COUNT = "1";
state.QUOTA_BYTES = String(200 * 1024 * 1024);
assert.match(reserve(8).error, /byte cap/);
assert.equal(owner, null);
assert.equal(writes, 1);

state.QUOTA_DATE = "2026-12-15";
assert.equal(reserve(8).ok, true);
assert.deepEqual(state, { QUOTA_DATE: today, QUOTA_COUNT: "1", QUOTA_BYTES: "8" });
assert.equal(owner, null);

props.setProperties = () => { throw new Error("storage unavailable"); };
assert.throws(() => reserve(8), /storage unavailable/);
assert.equal(owner, null);
"""
