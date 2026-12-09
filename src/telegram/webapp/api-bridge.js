/**
 * Universal API Bridge for RentSearch Telegram Mini App.
 * Automatically detects and routes calls to:
 *   1. Telegram Serverless (`Telegram.WebApp.Serverless.call`) when hosted on tgcloud.ai
 *   2. Cloud HTTP API (Google Apps Script Web App or custom URL) via ?api=, localStorage, or window.RENTSEARCH_API_URL
 *   3. Local MiniAppServer REST API (`/api/*`)
 */
(function (global) {
  "use strict";

  const STORAGE_KEY_API = "rentsearch_api_url";
  const DEFAULT_ADMIN_CHAT_ID = "741845719";

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function sanitizeUrl(url) {
    const s = String(url == null ? "" : url).trim();
    if (/^https?:\/\//i.test(s)) return s;
    return "#";
  }

  function getQueryParam(name) {
    try {
      return new URLSearchParams(global.location.search).get(name);
    } catch (_) {
      return null;
    }
  }

  function getTelegramWebApp() {
    return global.Telegram && global.Telegram.WebApp ? global.Telegram.WebApp : null;
  }

  function isLocalHost() {
    try {
      const h = (global.location && global.location.hostname) ? String(global.location.hostname).toLowerCase() : "";
      return h === "127.0.0.1" || h === "localhost" || h === "0.0.0.0" || h === "";
    } catch (_) {
      return false;
    }
  }

  function getTelegramUser() {
    const tg = getTelegramWebApp();
    const u = tg && tg.initDataUnsafe && tg.initDataUnsafe.user ? tg.initDataUnsafe.user : null;
    if (u && u.id) {
      return {
        chat_id: String(u.id),
        username: u.username || "",
        first_name: u.first_name || "",
        initData: tg.initData || "",
      };
    }
    const qCid = getQueryParam("chat_id");
    const savedCid = (() => {
      try {
        return global.localStorage ? global.localStorage.getItem("rentsearch_chat_id") : null;
      } catch (_) {
        return null;
      }
    })();
    const fallbackCid = isLocalHost() ? DEFAULT_ADMIN_CHAT_ID : "";
    return {
      chat_id: (qCid || savedCid || fallbackCid).trim(),
      username: getQueryParam("username") || "",
      first_name: "",
      initData: tg ? tg.initData || "" : "",
    };
  }

  function getConfiguredCloudApiUrl() {
    const fromQuery = getQueryParam("api");
    if (fromQuery && /^https?:\/\//i.test(fromQuery.trim())) {
      try {
        if (global.localStorage) {
          global.localStorage.setItem(STORAGE_KEY_API, fromQuery.trim());
        }
      } catch (_) {}
      return fromQuery.trim();
    }
    if (global.RENTSEARCH_API_URL && /^https?:\/\//i.test(String(global.RENTSEARCH_API_URL))) {
      return String(global.RENTSEARCH_API_URL).trim();
    }
    try {
      const saved = global.localStorage ? global.localStorage.getItem(STORAGE_KEY_API) : "";
      if (saved && /^https?:\/\//i.test(saved)) return saved.trim();
    } catch (_) {}
    return "";
  }

  function detectMode() {
    const tg = getTelegramWebApp();
    const host = (global.location && global.location.hostname) || "";
    const isTgCloudOrigin = host === "tgcloud.ai" || host.endsWith(".tgcloud.ai") || getQueryParam("mode") === "tgcloud";
    if (
      isTgCloudOrigin &&
      tg &&
      tg.initData &&
      tg.initData.length > 0 &&
      tg.Serverless &&
      typeof tg.Serverless.call === "function"
    ) {
      return "tgcloud";
    }
    if (getConfiguredCloudApiUrl()) {
      return "cloud";
    }
    return "local";
  }

  function callServerless(endpointName, payload) {
    return new Promise((resolve, reject) => {
      const tg = getTelegramWebApp();
      if (!tg || !tg.Serverless || typeof tg.Serverless.call !== "function") {
        reject(new Error("Telegram.WebApp.Serverless not available"));
        return;
      }
      try {
        const res = tg.Serverless.call(endpointName, payload || {}, (data) => {
          resolve(data || {});
        });
        if (res && typeof res.then === "function") {
          res.then(resolve).catch(reject);
        }
      } catch (err) {
        reject(err);
      }
    });
  }

  async function callCloudHttp(action, method, paramsOrBody) {
    const baseUrl = getConfiguredCloudApiUrl();
    if (!baseUrl) throw new Error("Cloud API URL not configured");

    if (method === "GET") {
      const url = new URL(baseUrl);
      url.searchParams.set("action", action);
      if (paramsOrBody) {
        Object.keys(paramsOrBody).forEach((k) => {
          if (paramsOrBody[k] !== undefined && paramsOrBody[k] !== null && paramsOrBody[k] !== "") {
            url.searchParams.set(k, String(paramsOrBody[k]));
          }
        });
      }
      const resp = await fetch(url.toString(), { method: "GET" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      return await resp.json();
    } else {
      const user = getTelegramUser();
      const bodyPayload = Object.assign(
        {},
        paramsOrBody || {},
        { action, chat_id: user.chat_id, initData: user.initData }
      );
      // text/plain avoids CORS preflight OPTIONS on Google Apps Script Web Apps
      const resp = await fetch(baseUrl, {
        method: "POST",
        keepalive: true,
        headers: { "Content-Type": "text/plain;charset=utf-8" },
        body: JSON.stringify(bodyPayload),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      return await resp.json();
    }
  }

  async function callLocalHttp(path, method, body) {
    const opts = { method };
    if (body && method !== "GET") {
      opts.keepalive = true;
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  const RentSearchAPI = {
    getMode: detectMode,
    getModeLabel() {
      const m = detectMode();
      if (m === "tgcloud") return "Telegram Serverless";
      if (m === "cloud") return "Cloud API";
      return "Local API";
    },
    getTelegramUser,
    getConfiguredCloudApiUrl,
    setCloudApiUrl(url) {
      try {
        if (global.localStorage) {
          if (url && /^https?:\/\//i.test(url.trim())) {
            global.localStorage.setItem(STORAGE_KEY_API, url.trim());
          } else {
            global.localStorage.removeItem(STORAGE_KEY_API);
          }
        }
      } catch (_) {}
    },
    escapeHtml,
    sanitizeUrl,

    async getListings(filters) {
      const f = filters || {};
      const user = getTelegramUser();
      const mode = detectMode();
      if (mode === "tgcloud") {
        return await callServerless("getListings", Object.assign({ chat_id: user.chat_id }, f));
      }
      if (mode === "cloud") {
        return await callCloudHttp("get_listings", "GET", Object.assign({ chat_id: user.chat_id }, f));
      }
      const qs = new URLSearchParams();
      if (f.city && f.city !== "all") qs.set("city", f.city);
      if (f.deal_type && f.deal_type !== "all") qs.set("deal_type", f.deal_type);
      if (f.property_type && f.property_type !== "all") qs.set("property_type", f.property_type);
      if (f.max_price) qs.set("max_price", f.max_price);
      qs.set("limit", f.limit || 50);
      qs.set("chat_id", user.chat_id);
      return await callLocalHttp(`/api/listings?${qs.toString()}`, "GET");
    },

    async getWishlist() {
      const user = getTelegramUser();
      const mode = detectMode();
      if (mode === "tgcloud") {
        const res = await callServerless("getListings", { chat_id: user.chat_id, state: "wishlist" });
        return res;
      }
      if (mode === "cloud") {
        return await callCloudHttp("get_wishlist", "GET", { chat_id: user.chat_id });
      }
      return await callLocalHttp(`/api/wishlist?chat_id=${encodeURIComponent(user.chat_id)}`, "GET");
    },

    async getPreferences() {
      const user = getTelegramUser();
      const mode = detectMode();
      if (mode === "tgcloud") {
        return await callServerless("getPreferences", { chat_id: user.chat_id });
      }
      if (mode === "cloud") {
        return await callCloudHttp("get_preferences", "GET", { chat_id: user.chat_id });
      }
      return await callLocalHttp(`/api/preferences?chat_id=${encodeURIComponent(user.chat_id)}`, "GET");
    },

    async savePreferences(payload) {
      const user = getTelegramUser();
      const body = Object.assign({ chat_id: user.chat_id }, payload || {});
      const mode = detectMode();
      if (mode === "tgcloud") {
        return await callServerless("savePreferences", body);
      }
      if (mode === "cloud") {
        return await callCloudHttp("save_preferences", "POST", body);
      }
      return await callLocalHttp("/api/preferences", "POST", body);
    },

    async setDecision(listingId, state, notes) {
      const user = getTelegramUser();
      const body = { chat_id: user.chat_id, listing_id: listingId, state, notes: notes || "" };
      const mode = detectMode();
      if (mode === "tgcloud") {
        return await callServerless("setDecision", body);
      }
      if (mode === "cloud") {
        return await callCloudHttp("set_decision", "POST", body);
      }
      return await callLocalHttp("/api/decisions", "POST", body);
    },

    async getAdminUsers() {
      const user = getTelegramUser();
      const mode = detectMode();
      if (mode === "tgcloud") {
        return await callServerless("adminUsers", { chat_id: user.chat_id });
      }
      if (mode === "cloud") {
        return await callCloudHttp("get_users", "GET", { chat_id: user.chat_id });
      }
      return await callLocalHttp(`/api/admin/users?chat_id=${encodeURIComponent(user.chat_id)}`, "GET");
    },

    async setAdminUserStatus(targetChatId, status) {
      const user = getTelegramUser();
      const body = {
        chat_id: user.chat_id,
        admin_chat_id: user.chat_id,
        target_chat_id: String(targetChatId),
        status,
      };
      const mode = detectMode();
      if (mode === "tgcloud") {
        return await callServerless("adminSetStatus", body);
      }
      if (mode === "cloud") {
        return await callCloudHttp("admin_set_status", "POST", body);
      }
      return await callLocalHttp("/api/admin/status", "POST", body);
    },

    async triggerScan(city) {
      const user = getTelegramUser();
      const body = { chat_id: user.chat_id, city: city || "all" };
      const mode = detectMode();
      if (mode === "tgcloud") {
        return await callServerless("triggerScan", body);
      }
      if (mode === "cloud") {
        return await callCloudHttp("trigger_scan", "POST", body);
      }
      return { status: "info", message: "Запустите main.py --live --city " + (city || "all") };
    },
  };

  global.RentSearchAPI = RentSearchAPI;
})(window);
