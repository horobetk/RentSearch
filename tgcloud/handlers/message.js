import { api, db } from "sdk";
import { eq } from "sdk/db";
import { fetch } from "sdk/fetch";
import { preferences, userDecisions, listings, users } from "../schema.js";
import { checkUserAccess, isAdminChat, setUserStatus } from "../lib/auth.js";
import { RUNTIME_CONFIG } from "../lib/config_loader.js";

function escapeHtml(str) {
  return String(str == null ? "" : str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

async function getOrCreatePrefs(chatId) {
  const rows = await db.select().from(preferences).where(eq(preferences.chatId, chatId));
  if (rows && rows.length > 0) return rows[0];
  const now = new Date().toISOString();
  const def = {
    chatId,
    city: "warsaw",
    country: "poland",
    dealType: "rent",
    propertyType: "apartment",
    minPrice: null,
    maxPrice: 5000,
    currency: "PLN",
    maxCommuteMin: 30,
    maxSupermarketWalkMin: 10,
    petsRequired: 0,
    scheduleIntervalHours: 2,
    tenantName: "Kirill",
    peopleCount: 1,
    moveInDate: "ASAP",
    boundaryPolygonJson: null,
    onboardingStep: null,
    updatedAt: now,
  };
  await db.insert(preferences).values(def).run();
  return def;
}

export async function triggerGitHubScan(city = "all", config = RUNTIME_CONFIG, fetchFn = fetch) {
  if (!config.GITHUB_REPO || !config.GITHUB_TOKEN || config.GITHUB_TOKEN.includes("your_workflow")) {
    return { dispatched: false, reason: "GITHUB_REPO or GITHUB_TOKEN not configured" };
  }
  const url = `https://api.github.com/repos/${config.GITHUB_REPO}/actions/workflows/scheduled-scan.yml/dispatches`;
  const resp = await fetchFn(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${config.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "User-Agent": "RentSearch-tgcloud",
    },
    body: JSON.stringify({ ref: "main", inputs: { city: String(city || "all"), limit: "10" } }),
  });
  return { dispatched: resp.ok, status: resp.status };
}

export default async function (message) {
  if (!message || !message.chat) return;
  const chatId = String(message.chat.id);
  const username = message.from?.username || "";
  const text = String(message.text || "").trim();

  const access = await checkUserAccess(chatId, username, { isCallback: false });
  if (!access.allowed) return;

  if (message.web_app_data?.data) {
    try {
      const payload = JSON.parse(message.web_app_data.data);
      const now = new Date().toISOString();
      await getOrCreatePrefs(chatId);
      await db
        .update(preferences)
        .set({
          city: String(payload.city || "warsaw").toLowerCase(),
          country: String(payload.country || "poland").toLowerCase(),
          dealType: String(payload.deal_type || "rent").toLowerCase(),
          propertyType: String(payload.property_type || "apartment").toLowerCase(),
          minPrice: payload.min_price ?? null,
          maxPrice: payload.max_price ?? 5000,
          currency: String(payload.currency || "PLN"),
          maxCommuteMin: payload.max_commute_min ?? 30,
          maxSupermarketWalkMin: payload.max_supermarket_walk_min ?? 10,
          petsRequired: payload.pets_required ? 1 : 0,
          scheduleIntervalHours: Number(payload.schedule_interval_hours ?? 2),
          tenantName: String(payload.tenant_name || "Kirill"),
          peopleCount: Number(payload.people_count || 1),
          moveInDate: String(payload.move_in_date || "ASAP"),
          boundaryPolygonJson: Array.isArray(payload.boundary_polygon)
            ? JSON.stringify(payload.boundary_polygon)
            : null,
          updatedAt: now,
        })
        .where(eq(preferences.chatId, chatId))
        .run();
      await api.sendMessage({
        chat_id: chatId,
        text: "✅ <b>Настройки и полигон карты сохранены!</b>",
        parse_mode: "HTML",
      });
    } catch (e) {
      await api.sendMessage({ chat_id: chatId, text: `❌ Ошибка настроек: ${escapeHtml(e.message)}`, parse_mode: "HTML" });
    }
    return;
  }

  const parts = text.split(/\s+/);
  const cmd = (parts[0] || "").split("@")[0].toLowerCase();

  if (cmd === "/start") {
    const appKb = RUNTIME_CONFIG.MINIAPP_URL
      ? [[{ text: "🚀 Открыть Mini App 2.0", web_app: { url: RUNTIME_CONFIG.MINIAPP_URL } }]]
      : [];
    await api.sendMessage({
      chat_id: chatId,
      text:
        "👋 <b>Добро пожаловать в RentSearch (Telegram Serverless)!</b>\n\n" +
        "<b>Шаг 1 из 4:</b> Выберите город поиска 📍:",
      parse_mode: "HTML",
      reply_markup: {
        inline_keyboard: [
          ...appKb,
          [
            { text: "🇵🇱 Варшава", callback_data: "onboard:city:warsaw" },
            { text: "🇮🇹 Венеция / Местре", callback_data: "onboard:city:venezia" },
          ],
        ],
      },
    });
    return;
  }

  if (cmd === "/settings" || cmd === "/filters") {
    const prefs = await getOrCreatePrefs(chatId);
    const polyPts = prefs.boundaryPolygonJson ? JSON.parse(prefs.boundaryPolygonJson).length : 0;
    await api.sendMessage({
      chat_id: chatId,
      text:
        `⚙️ <b>Настройки поиска:</b>\n\n` +
        `📍 Город: <b>${escapeHtml(prefs.city)}</b>\n` +
        `🔑 Сделка: <b>${escapeHtml(prefs.dealType)}</b> | 🏢 Тип: <b>${escapeHtml(prefs.propertyType)}</b>\n` +
        `💰 Макс. цена: <b>${prefs.maxPrice || "без лимита"} ${escapeHtml(prefs.currency)}</b>\n` +
        `🗺️ Полигон: <b>${polyPts >= 3 ? polyPts + " точек" : "весь город"}</b>`,
      parse_mode: "HTML",
      reply_markup: {
        inline_keyboard: [
          [
            { text: (prefs.dealType === "rent" ? "✅ " : "") + "Аренда", callback_data: "filter:deal:rent" },
            { text: (prefs.dealType === "buy" ? "✅ " : "") + "Покупка", callback_data: "filter:deal:buy" },
            { text: (prefs.dealType === "all" ? "✅ " : "") + "Все", callback_data: "filter:deal:all" },
          ],
          [
            { text: (prefs.propertyType === "apartment" ? "✅ " : "") + "Квартира", callback_data: "filter:prop:apartment" },
            { text: (prefs.propertyType === "house" ? "✅ " : "") + "Дом", callback_data: "filter:prop:house" },
            { text: (prefs.propertyType === "all" ? "✅ " : "") + "Все", callback_data: "filter:prop:all" },
          ],
          [{ text: "🔍 Запустить скан сейчас", callback_data: "cmd:check_now" }],
        ],
      },
    });
    return;
  }

  if (cmd === "/wishlist" || cmd === "/favorites") {
    const favRows = await db.select().from(userDecisions).where(eq(userDecisions.chatId, chatId));
    const favIds = new Set(favRows.filter((r) => r.state === "wishlist").map((r) => r.compositeId));
    if (favIds.size === 0) {
      await api.sendMessage({ chat_id: chatId, text: "❤️ <b>Ваш список избранного пуст.</b>", parse_mode: "HTML" });
      return;
    }
    const allItems = await db.select().from(listings);
    const items = allItems.filter((l) => favIds.has(l.compositeId) || favIds.has(l.id));
    const textOut = items
      .slice(0, 15)
      .map((it, idx) => `${idx + 1}. ❤️ <b>${escapeHtml(it.title)}</b>\n💰 ${it.effectivePrice} ${it.currency} — <a href="${escapeHtml(it.url)}">Открыть</a>`)
      .join("\n\n");
    await api.sendMessage({ chat_id: chatId, text: `❤️ <b>Избранное:</b>\n\n${textOut}`, parse_mode: "HTML" });
    return;
  }

  if (cmd === "/check_now" || cmd === "/search") {
    const prefs = await getOrCreatePrefs(chatId);
    const res = await triggerGitHubScan(prefs.city);
    await api.sendMessage({
      chat_id: chatId,
      text: res.dispatched
        ? `🔍 <b>Запущен фоновый Python+Vision скан для ${escapeHtml(prefs.city)}!</b> Новые карточки придут сюда через 1–2 минуты.`
        : `ℹ️ <b>Запрос принят.</b> Настройте GITHUB_TOKEN в <code>tgcloud/lib/config.js</code> для запуска GitHub Actions по кнопке (${escapeHtml(res.reason || "")}).`,
      parse_mode: "HTML",
    });
    return;
  }

  if (cmd === "/admin" || cmd === "/users") {
    if (!isAdminChat(chatId)) {
      await api.sendMessage({ chat_id: chatId, text: "⛔ <b>Доступ только для администратора.</b>", parse_mode: "HTML" });
      return;
    }
    const allUsers = await db.select().from(users);
    const lines = allUsers.slice(0, 20).map((u) => `• <code>${u.chatId}</code> ${u.username ? "(@" + escapeHtml(u.username) + ")" : ""} — <b>${u.status}</b> (${u.requestCount} запр.)`);
    const buttons = allUsers
      .filter((u) => !isAdminChat(u.chatId))
      .slice(0, 10)
      .map((u) => [
        { text: `✅ Одобрить ${u.chatId}`, callback_data: `admin:approve:${u.chatId}` },
        { text: `⛔ Бан ${u.chatId}`, callback_data: `admin:ban:${u.chatId}` },
      ]);
    await api.sendMessage({
      chat_id: chatId,
      text: `🛡️ <b>Админ-панель RentSearch</b>\n\n${lines.join("\n")}`,
      parse_mode: "HTML",
      reply_markup: { inline_keyboard: buttons },
    });
    return;
  }

  if ((cmd === "/approve" || cmd === "/ban") && parts[1]) {
    if (!isAdminChat(chatId)) {
      await api.sendMessage({ chat_id: chatId, text: "⛔ Только администратор может управлять доступом.", parse_mode: "HTML" });
      return;
    }
    const targetStatus = cmd === "/approve" ? "active" : "banned";
    await setUserStatus(chatId, parts[1], targetStatus);
    await api.sendMessage({
      chat_id: chatId,
      text: `✅ Статус <code>${escapeHtml(parts[1])}</code> изменён на <b>${targetStatus}</b>.`,
      parse_mode: "HTML",
    });
    return;
  }

  await api.sendMessage({
    chat_id: chatId,
    text: "👋 Команды:\n• /start — мастер настройки\n• /settings — фильтры и полигон\n• /wishlist — избранное\n• /check_now — свежий поиск" + (isAdminChat(chatId) ? "\n• /admin — управление доступом" : ""),
    parse_mode: "HTML",
  });
}
