import { api, db } from "sdk";
import { eq, sql } from "sdk/db";
import { fetch } from "sdk/fetch";
import { users } from "../schema.js";
import { RUNTIME_CONFIG } from "./config_loader.js";

export const MSG_PENDING =
  "⏳ <b>Ваш аккаунт ожидает подтверждения администратора (статус: pending).</b>\n\n" +
  "Пожалуйста, подождите, пока доступ будет одобрен. " +
  "После активации вам станет доступен полный функционал поиска квартир.";

export const MSG_BANNED =
  "⛔ <b>Доступ запрещён.</b>\n\nВаш аккаунт заблокирован администратором.";

export const MSG_ACTIVATED =
  "🎉 <b>Ваш аккаунт успешно активирован!</b>\n\n" +
  "Добро пожаловать в RentSearch. Нажмите /start для настройки параметров поиска.";

export function isAdminChat(chatId, config = RUNTIME_CONFIG) {
  const cid = String(chatId || "").trim();
  const adminId = String(config?.ADMIN_CHAT_ID || "").trim();
  return Boolean(cid && adminId && cid === adminId);
}

export async function pushUserToSheets(userRow, config = RUNTIME_CONFIG, fetchFn = fetch) {
  const url = String(config?.SHEETS_WEBHOOK_URL || "");
  if (!url || url.includes("YOUR_SCRIPT_ID")) return false;
  try {
    await fetchFn(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "sync_users",
        sheet_tab: "Users & Access",
        items: [userRow],
      }),
    });
    return true;
  } catch (_) {
    return false;
  }
}

export async function ensureAdminActive(chatId, username = "", deps = {}) {
  const dbConn = deps.db || db;
  const config = deps.config || RUNTIME_CONFIG;
  if (!isAdminChat(chatId, config)) return false;

  const cid = String(chatId).trim();
  const now = new Date().toISOString();
  const existing = await dbConn.select().from(users).where(eq(users.chatId, cid));
  if (!existing || existing.length === 0) {
    await dbConn
      .insert(users)
      .values({
        chatId: cid,
        username: username || "admin",
        status: "active",
        requestCount: 0,
        registeredAt: now,
        updatedAt: now,
      })
      .run();
  } else if (existing[0].status !== "active") {
    await dbConn
      .update(users)
      .set({ status: "active", updatedAt: now })
      .where(eq(users.chatId, cid))
      .run();
  }
  return true;
}

export async function checkUserAccess(chatId, username = "", opts = {}, deps = {}) {
  const dbConn = deps.db || db;
  const botApi = deps.api || api;
  const fetchFn = deps.fetch || fetch;
  const config = deps.config || RUNTIME_CONFIG;

  const cid = String(chatId || "").trim();
  if (!cid) return { allowed: false, status: "banned" };

  if (isAdminChat(cid, config)) {
    await ensureAdminActive(cid, username, { db: dbConn, config });
    await dbConn
      .update(users)
      .set({ requestCount: sql`${users.requestCount} + 1`, updatedAt: new Date().toISOString() })
      .where(eq(users.chatId, cid))
      .run();
    return { allowed: true, status: "active", isAdmin: true };
  }

  const rows = await dbConn.select().from(users).where(eq(users.chatId, cid));
  const now = new Date().toISOString();

  if (!rows || rows.length === 0) {
    await dbConn
      .insert(users)
      .values({
        chatId: cid,
        username: username || "",
        status: "pending",
        requestCount: 0,
        registeredAt: now,
        updatedAt: now,
      })
      .run();

    await pushUserToSheets(
      { chat_id: cid, user_id: cid, username: username || "", status: "pending", request_count: 0, registered_at: now },
      config,
      fetchFn
    );

    if (config.ADMIN_CHAT_ID) {
      const unameStr = username ? ` (@${username})` : "";
      await botApi.sendMessage({
        chat_id: config.ADMIN_CHAT_ID,
        text: `🔔 <b>Новый запрос на доступ к боту!</b>\n\n👤 Пользователь: <code>${cid}</code>${unameStr}\n📋 Статус: <b>pending</b>`,
        parse_mode: "HTML",
        reply_markup: {
          inline_keyboard: [[
            { text: "✅ Одобрить доступ", callback_data: `admin:approve:${cid}` },
            { text: "⛔ Заблокировать", callback_data: `admin:ban:${cid}` },
          ]],
        },
      });
    }

    if (opts.isCallback && opts.queryId) {
      await botApi.answerCallbackQuery({
        callback_query_id: opts.queryId,
        text: "⏳ Аккаунт ожидает подтверждения администратора",
        show_alert: true,
      });
    } else {
      await botApi.sendMessage({ chat_id: cid, text: MSG_PENDING, parse_mode: "HTML" });
    }
    return { allowed: false, status: "pending", isAdmin: false };
  }

  const currentStatus = String(rows[0].status || "pending").toLowerCase();
  if (currentStatus === "banned") {
    if (opts.isCallback && opts.queryId) {
      await botApi.answerCallbackQuery({
        callback_query_id: opts.queryId,
        text: "⛔ Доступ запрещён. Ваш аккаунт заблокирован",
        show_alert: true,
      });
    } else {
      await botApi.sendMessage({ chat_id: cid, text: MSG_BANNED, parse_mode: "HTML" });
    }
    return { allowed: false, status: "banned", isAdmin: false };
  }

  if (currentStatus !== "active") {
    if (opts.isCallback && opts.queryId) {
      await botApi.answerCallbackQuery({
        callback_query_id: opts.queryId,
        text: "⏳ Аккаунт ожидает подтверждения администратора",
        show_alert: true,
      });
    } else {
      await botApi.sendMessage({ chat_id: cid, text: MSG_PENDING, parse_mode: "HTML" });
    }
    return { allowed: false, status: "pending", isAdmin: false };
  }

  await dbConn
    .update(users)
    .set({ requestCount: sql`${users.requestCount} + 1`, updatedAt: now })
    .where(eq(users.chatId, cid))
    .run();

  return { allowed: true, status: "active", isAdmin: false };
}

export async function setUserStatus(adminChatId, targetChatId, newStatus, deps = {}) {
  const dbConn = deps.db || db;
  const botApi = deps.api || api;
  const fetchFn = deps.fetch || fetch;
  const config = deps.config || RUNTIME_CONFIG;

  if (!isAdminChat(adminChatId, config)) {
    throw new Error("Forbidden: admin access required");
  }
  const targetId = String(targetChatId || "").trim();
  const statusNorm = String(newStatus || "").trim().toLowerCase();
  if (!["pending", "active", "banned"].includes(statusNorm)) {
    throw new Error(`Invalid status: ${newStatus}`);
  }

  const existing = await dbConn.select().from(users).where(eq(users.chatId, targetId));
  const prevStatus = existing && existing[0] ? existing[0].status : null;
  const now = new Date().toISOString();

  if (!existing || existing.length === 0) {
    await dbConn
      .insert(users)
      .values({ chatId: targetId, username: "", status: statusNorm, requestCount: 0, registeredAt: now, updatedAt: now })
      .run();
  } else {
    await dbConn
      .update(users)
      .set({ status: statusNorm, updatedAt: now })
      .where(eq(users.chatId, targetId))
      .run();
  }

  await pushUserToSheets(
    { chat_id: targetId, user_id: targetId, status: statusNorm, updated_at: now },
    config,
    fetchFn
  );

  if (prevStatus !== "active" && statusNorm === "active" && targetId !== String(adminChatId)) {
    try {
      await botApi.sendMessage({ chat_id: targetId, text: MSG_ACTIVATED, parse_mode: "HTML" });
    } catch (_) {}
  }

  return { prevStatus, newStatus: statusNorm, targetId };
}
