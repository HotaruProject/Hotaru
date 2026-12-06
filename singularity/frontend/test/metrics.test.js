import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import { test } from "node:test";
import { MetricsStore, readServerlessMetrics } from "../src/telemetry/store.js";

test("loads data through the Telegram Mini App endpoint", async () => {
  const metrics = { system: { cpuPercent: 20 } };
  globalThis.Telegram = { WebApp: { initData: "present", Serverless: {
    call(name, callback) {
      assert.equal(name, "readMetrics");
      callback(null, { metrics });
    },
  } } };
  try {
    assert.deepEqual(await readServerlessMetrics(), { metrics });
  } finally {
    delete globalThis.Telegram;
  }
  await assert.rejects(readServerlessMetrics(), { type: "UNAUTHORIZED" });
});

test("reports live, stale, and denied states, clearing prior telemetry", async (t) => {
  const states = [
    { metrics: { timestamp: 10, system: { cpuPercent: 20 } } },
    { metrics: null },
    { error: { type: "ENDPOINT_ERROR", parameters: { code: "OWNER_ONLY" } } },
  ];
  const store = new MetricsStore({
    autoStart: false,
    pollIntervalMs: 1,
    async readMetrics() {
      const current = states.shift();
      if (current.error) throw current.error;
      return current;
    },
  });
  t.after(() => store.destroy());
  assert.equal(store.getSnapshot().system, undefined);
  const snapshots = await new Promise((resolve) => {
    const seen = [];
    store.subscribe((snapshot) => {
      seen.push(snapshot);
      if (seen.length === 3) resolve(seen);
    });
    store.start();
  });
  assert.deepEqual(snapshots.map((value) => value.connectionStatus), ["connected", "offline", "locked"]);
  assert.equal(snapshots[0].system.cpuPercent, 20);
  assert.equal(snapshots[1].system, undefined);
  assert.equal(snapshots[2].system, undefined);
});

test("stopping an in-flight call prevents late data from updating the dashboard", async () => {
  let complete;
  const store = new MetricsStore({
    readMetrics: () => new Promise((resolve) => { complete = resolve; }),
  });
  store.stop();
  complete({ metrics: { timestamp: 10 } });
  await setImmediate();
  assert.equal(store.getStatus(), "connecting");
});
