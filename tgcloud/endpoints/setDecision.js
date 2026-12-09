import { db } from "sdk";
import { and, eq } from "sdk/db";
import { userDecisions } from "../schema.js";

export default async function (input = {}, ctx = {}) {
  const chatId = String(ctx?.user?.id || input.chat_id || "");
  const listingId = String(input.listing_id || "").trim();
  const state = String(input.state || "wishlist").trim().toLowerCase();
  const notes = input.notes ? String(input.notes) : null;

  if (!chatId || !listingId || !["new", "wishlist", "archived"].includes(state)) {
    return { status: "error", error: "Invalid chat_id, listing_id, or state" };
  }

  const now = new Date().toISOString();
  const existing = await db
    .select()
    .from(userDecisions)
    .where(and(eq(userDecisions.chatId, chatId), eq(userDecisions.compositeId, listingId)));

  if (existing && existing.length > 0) {
    await db
      .update(userDecisions)
      .set({ state, notes, updatedAt: now })
      .where(and(eq(userDecisions.chatId, chatId), eq(userDecisions.compositeId, listingId)))
      .run();
  } else {
    await db
      .insert(userDecisions)
      .values({ chatId, compositeId: listingId, state, notes, updatedAt: now })
      .run();
  }

  return { status: "ok", listing_id: listingId, state };
}
