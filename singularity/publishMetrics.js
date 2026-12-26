import { db } from "sdk";
import { dashboard } from "../schema.js";
import snapshot from "../lib/snapshot.js";

export default async function () {
  const { ownerId, metrics } = snapshot;
  const fields = {
    ownerId,
    receivedAt: Date.now(),
    payload: JSON.stringify(metrics),
  };
  await db.insert(dashboard).values({ id: 1, ...fields })
    .onConflictDoUpdate({ target: dashboard.id, set: fields }).run();
  return true;
}
