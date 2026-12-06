import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";

const sql = new DatabaseSync(":memory:");
sql.exec("CREATE TABLE snapshots (id INTEGER PRIMARY KEY, ownerId INTEGER, receivedAt INTEGER, payload TEXT)");
const now = Date.now();

const schema = {
  integer: (name) => ({ name, primaryKey() { return this; }, notNull() { return this; } }),
  text: (name) => ({ name, notNull() { return this; } }),
  table: (_, fields) => fields,
  eq: (_, id) => id,
};

const sdk = {
  EndpointError: class EndpointError extends Error {
    constructor(message, parameters) {
      super(message);
      this.parameters = parameters;
    }
  },
  api: { getMe: async () => ({ id: 1234 }) },
  db: {
    select: () => ({ from: () => ({
      where: (id) => ({ get: async () => sql.prepare("SELECT * FROM snapshots WHERE id = ?").get(id) }),
    }) }),
    insert: () => ({ values: ({ id, ownerId, receivedAt, payload }) => ({
      onConflictDoUpdate: () => ({ run: async () => sql.prepare(
        "INSERT INTO snapshots VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET ownerId = excluded.ownerId, receivedAt = excluded.receivedAt, payload = excluded.payload",
      ).run(id, ownerId, receivedAt, payload) }),
    }) }),
  },
};

const publisherURL = new URL("../publishMetrics.js", import.meta.url).href;
const schemaURL = new URL("../tgcloud/schema.js", import.meta.url).href;
const snapshot = { ownerId: 9234567890, metrics: { timestamp: now, system: { cpuPercent: 23 } } };
const dataURL = (source) => `data:text/javascript,${encodeURIComponent(source)}`;

globalThis.testServerlessBindings = { ...sdk, ...schema };
const hook = registerHooks({
  resolve(specifier, context, next) {
    if (specifier === "sdk" || specifier === "sdk/db") {
      const names = specifier === "sdk" ? "api, db, EndpointError" : "integer, text, table, eq";
      return { shortCircuit: true, url: dataURL(`export const { ${names} } = globalThis.testServerlessBindings;`) };
    }
    if (context.parentURL === publisherURL && specifier === "../schema.js") {
      return { shortCircuit: true, url: schemaURL };
    }
    if (context.parentURL === publisherURL && specifier === "../lib/snapshot.js") {
      return { shortCircuit: true, url: dataURL(`export default ${JSON.stringify(snapshot)};`) };
    }
    return next(specifier, context);
  },
});
const { default: readMetrics } = await import("../tgcloud/endpoints/readMetrics.js");
const { default: verifyBot } = await import("../verifyBot.js");
const { default: publisher } = await import(publisherURL);
hook.deregister();
delete globalThis.testServerlessBindings;

test("publish and read a private snapshot with a 64-bit Telegram owner id", async () => {
  const owner = { initData: { user: { id: 9234567890 } } };
  const denial = { parameters: { code: "OWNER_ONLY" } };
  await assert.rejects(readMetrics({}, owner), denial);
  await assert.rejects(readMetrics({}, { initData: {} }), denial);
  assert.equal(await publisher(), true);
  await assert.rejects(readMetrics({ ownerId: 9234567890 }, { initData: { user: { id: 1 } } }), denial);
  assert.deepEqual(await readMetrics({}, owner), { metrics: { timestamp: now, system: { cpuPercent: 23 } } });
  sql.prepare("UPDATE snapshots SET receivedAt = ?").run(Date.now() - 45_001);
  assert.deepEqual(await readMetrics({}, owner), { metrics: null });
  await publisher();
  assert.equal((await readMetrics({}, owner)).metrics.system.cpuPercent, 23);
  assert.equal(sql.prepare("SELECT COUNT(*) AS count FROM snapshots").get().count, 1);
});

test("the project must belong to Hotaru's existing inline bot", async () => {
  assert.equal(await verifyBot({ botId: 1234 }), true);
  await assert.rejects(verifyBot({ botId: 42 }), /different bot/);
});
