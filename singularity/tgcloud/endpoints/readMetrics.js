import { db, EndpointError } from "sdk";
import { eq } from "sdk/db";
import { dashboard } from "../schema.js";

export default async function (_input, ctx) {
  const userId = ctx?.initData?.user?.id;
  if (!Number.isSafeInteger(userId) || userId <= 0) {
    throw new EndpointError("Owner access required", { code: "OWNER_ONLY" });
  }
  const row = await db.select().from(dashboard).where(eq(dashboard.id, 1)).get();
  if (!row || row.ownerId !== userId) {
    throw new EndpointError("Owner access required", { code: "OWNER_ONLY" });
  }
  if (Date.now() - row.receivedAt > 45_000) {
    return { metrics: null };
  }
  return { metrics: JSON.parse(row.payload) };
}
