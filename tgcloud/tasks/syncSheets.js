import { api, db } from "sdk";
import { eq } from "sdk/db";
import { fetch } from "sdk/fetch";
import { users } from "../schema.js";
import { MSG_ACTIVATED } from "../lib/auth.js";
import { RUNTIME_CONFIG } from "../lib/config_loader.js";

/**
 * Scheduled task (*/30 * * * *): pulls user statuses from Google Sheets 'Users & Access'
 * into tgcloud SQLite and notifies newly approved users.
 */
export default async function () {
  const url = String(RUNTIME_CONFIG.SHEETS_WEBHOOK_URL || "");
  if (!url || url.includes("YOUR_SCRIPT_ID")) {
    return { status: "skipped", reason: "SHEETS_WEBHOOK_URL not configured" };
  }

  const resp = await fetch(`${url}?action=get_users`, { method: "GET" });
  if (!resp.ok) {
    return { status: "error", httpStatus: resp.status };
  }

  const data = await resp.json();
  const remoteUsers = data?.users || {};
  let updated = 0;
  const now = new Date().toISOString();

  for (const [chatId, status] of Object.entries(remoteUsers)) {
    const norm = String(status || "").trim().toLowerCase();
    if (!["pending", "active", "banned"].includes(norm)) continue;

    const existing = await db.select().from(users).where(eq(users.chatId, chatId));
    if (!existing || existing.length === 0) {
      await db
        .insert(users)
        .values({ chatId, username: "", status: norm, requestCount: 0, registeredAt: now, updatedAt: now })
        .run();
      updated++;
    } else if (existing[0].status !== norm) {
      const prev = existing[0].status;
      await db.update(users).set({ status: norm, updatedAt: now }).where(eq(users.chatId, chatId)).run();
      updated++;
      if (prev === "pending" && norm === "active") {
        try {
          await api.sendMessage({ chat_id: chatId, text: MSG_ACTIVATED, parse_mode: "HTML" });
        } catch (_) {}
      }
    }
  }

  return { status: "ok", updated };
}
