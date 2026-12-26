import { integer, table, text } from "sdk/db";

export const dashboard = table("hotaru_dashboard", {
  id: integer("id").primaryKey(),
  ownerId: integer("owner_id").notNull(),
  receivedAt: integer("received_at").notNull(),
  payload: text("payload").notNull(),
});
