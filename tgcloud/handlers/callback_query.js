import { api, db } from "sdk";
import { and, eq } from "sdk/db";
import { preferences, userDecisions } from "../schema.js";
import { checkUserAccess, isAdminChat, setUserStatus } from "../lib/auth.js";
import { triggerGitHubScan } from "./message.js";

export default async function (query) {
  if (!query) return;
  const qid = query.id;
  const data = String(query.data || "");
  const chatId = String(query.message?.chat?.id || query.from?.id || "");
  const messageId = query.message?.message_id;
  const username = query.from?.username || "";

  const access = await checkUserAccess(chatId, username, { isCallback: true, queryId: qid });
  if (!access.allowed) return;

  if (qid) {
    await api.answerCallbackQuery({ callback_query_id: qid });
  }

  const now = new Date().toISOString();

  if (data.startsWith("admin:")) {
    if (!isAdminChat(chatId)) {
      await api.sendMessage({ chat_id: chatId, text: "⛔ Только администратор может управлять доступом." });
      return;
    }
    const [, action, targetId] = data.split(":");
    if (action === "approve" && targetId) {
      await setUserStatus(chatId, targetId, "active");
      await api.sendMessage({ chat_id: chatId, text: `✅ Пользователь <code>${targetId}</code> одобрен.`, parse_mode: "HTML" });
    } else if (action === "ban" && targetId) {
      await setUserStatus(chatId, targetId, "banned");
      await api.sendMessage({ chat_id: chatId, text: `⛔ Пользователь <code>${targetId}</code> заблокирован.`, parse_mode: "HTML" });
    }
    return;
  }

  if (data.startsWith("fav:") || data.startsWith("pass:")) {
    const [kind, listingId] = data.split(":", 2);
    const state = kind === "fav" ? "wishlist" : "archived";
    const existing = await db
      .select()
      .from(userDecisions)
      .where(and(eq(userDecisions.chatId, chatId), eq(userDecisions.compositeId, listingId)));
    if (existing && existing.length > 0) {
      await db
        .update(userDecisions)
        .set({ state, updatedAt: now })
        .where(and(eq(userDecisions.chatId, chatId), eq(userDecisions.compositeId, listingId)))
        .run();
    } else {
      await db
        .insert(userDecisions)
        .values({ chatId, compositeId: listingId, state, updatedAt: now })
        .run();
    }

    if (state === "archived" && messageId) {
      try {
        await api.editMessageCaption({
          chat_id: chatId,
          message_id: messageId,
          caption: "❌ <i>Объявление скрыто в архив.</i>",
          parse_mode: "HTML",
        });
      } catch (_) {}
    } else {
      await api.sendMessage({ chat_id: chatId, text: "❤️ Сохранено в /wishlist!" });
    }
    return;
  }

  if (data.startsWith("filter:deal:") || data.startsWith("filter:prop:")) {
    const [, field, val] = data.split(":");
    const updatePatch = field === "deal" ? { dealType: val, updatedAt: now } : { propertyType: val, updatedAt: now };
    await db.update(preferences).set(updatePatch).where(eq(preferences.chatId, chatId)).run();
    await api.sendMessage({ chat_id: chatId, text: `✅ Фильтр обновлён: <b>${val}</b>`, parse_mode: "HTML" });
    return;
  }

  if (data.startsWith("onboard:city:")) {
    const city = data.split(":")[2];
    const currency = city === "venezia" ? "EUR" : "PLN";
    const country = city === "venezia" ? "italy" : "poland";
    await db.update(preferences).set({ city, currency, country, updatedAt: now }).where(eq(preferences.chatId, chatId)).run();
    await api.sendMessage({
      chat_id: chatId,
      text: `📍 Выбран город: <b>${city}</b> ✅\n\nИспользуйте /settings для выбора бюджета и полигона на карте или /check_now для поиска.`,
      parse_mode: "HTML",
    });
    return;
  }

  if (data === "cmd:check_now") {
    const rows = await db.select().from(preferences).where(eq(preferences.chatId, chatId));
    const city = rows?.[0]?.city || "all";
    await triggerGitHubScan(city);
    await api.sendMessage({ chat_id: chatId, text: `🔍 Скан для <b>${city}</b> поставлен в очередь!`, parse_mode: "HTML" });
  }
}
