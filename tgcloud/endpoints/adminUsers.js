import { db } from "sdk";
import { users } from "../schema.js";
import { isAdminChat } from "../lib/auth.js";

export default async function (input = {}, ctx = {}) {
  const chatId = String(ctx?.user?.id || input.chat_id || "");
  if (!isAdminChat(chatId)) {
    return { status: "error", error: "Forbidden: admin only" };
  }

  const rows = await db.select().from(users);
  return {
    status: "ok",
    users: rows.map((u) => ({
      chat_id: u.chatId,
      username: u.username,
      status: u.status,
      request_count: u.requestCount,
      registered_at: u.registeredAt,
    })),
  };
}
