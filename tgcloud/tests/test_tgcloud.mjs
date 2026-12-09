import { register } from "node:module";
import test from "node:test";
import assert from "node:assert/strict";

register("./sdk_loader.mjs", import.meta.url);

const { resetMockState, getMockState } = await import("./sdk_mock.mjs");
const { isPointInPolygon } = await import("../lib/geo.js");
const { detectScamWarnings } = await import("../lib/scam.js");
const { generateOutreachMessage } = await import("../lib/outreach.js");
const { checkUserAccess, setUserStatus } = await import("../lib/auth.js");
const { handleIngest, computePriceDrop } = await import("../endpoints/ingestListings.js");
const getListingsEndpoint = (await import("../endpoints/getListings.js")).default;
const savePrefsEndpoint = (await import("../endpoints/savePreferences.js")).default;
const getPrefsEndpoint = (await import("../endpoints/getPreferences.js")).default;
const setDecisionEndpoint = (await import("../endpoints/setDecision.js")).default;
const messageHandler = (await import("../handlers/message.js")).default;
const callbackHandler = (await import("../handlers/callback_query.js")).default;
const { RUNTIME_CONFIG } = await import("../lib/config_loader.js");

test("Geo Ray-Casting filters interior, exterior, and concave polygons", () => {
  const wolaPoly = [
    [52.22, 20.97],
    [52.25, 20.97],
    [52.25, 21.02],
    [52.22, 21.02],
  ];
  assert.equal(isPointInPolygon(52.235, 20.99, wolaPoly), true);
  assert.equal(isPointInPolygon(52.32, 21.05, wolaPoly), false);

  // L-shaped concave polygon
  const concave = [
    [0, 0],
    [10, 0],
    [10, 4],
    [4, 4],
    [4, 10],
    [0, 10],
  ];
  assert.equal(isPointInPolygon(2, 8, concave), true);
  assert.equal(isPointInPolygon(8, 8, concave), false);
});

test("Anti-scam detector flags advance-fee phrases and dumping price/m²", () => {
  const scam = detectScamWarnings({
    title: "Super okazja Śródmieście",
    description: "Wymagana zaliczka przed obejrzeniem i wysyłka kluczy kurierem",
    country: "Poland",
    deal_type: "rent",
    area_sqm: 60,
    effective_price: 1200,
  });
  assert.ok(scam.length >= 3);

  const normal = detectScamWarnings({
    title: "Ładne 2 pokoje",
    description: "Spokojna okolica, czynsz 600 zł",
    country: "Poland",
    deal_type: "rent",
    area_sqm: 45,
    effective_price: 3600,
  });
  assert.equal(normal.length, 0);
});

test("Outreach generator builds localized PL and IT messages", () => {
  const pl = generateOutreachMessage({ title: "Wola 2p", country: "Poland", tenantName: "Kirill", peopleCount: 2 });
  assert.match(pl, /Dzień dobry/);
  assert.match(pl, /Kirill/);

  const it = generateOutreachMessage({ title: "Mestre", country: "Italy", tenantName: "Kirill", peopleCount: 1 });
  assert.match(it, /Buongiorno/);
  assert.match(it, /Kirill/);
});

test("Whitelist gatekeeper blocks strangers as pending, alerts admin, approves and bans", async () => {
  resetMockState();
  const state = getMockState();

  // Stranger writes /start
  await messageHandler({ chat: { id: 999111 }, from: { username: "stranger" }, text: "/start" });
  const pendingMsgs = state.apiCalls.filter((c) => String(c.payload.chat_id) === "999111");
  const adminAlerts = state.apiCalls.filter((c) => String(c.payload.chat_id) === "741845719");
  assert.ok(pendingMsgs.some((c) => c.payload.text.includes("ожидает подтверждения")));
  assert.ok(adminAlerts.some((c) => c.payload.text.includes("999111")));

  // Admin approves via callback button
  state.apiCalls.length = 0;
  await callbackHandler({
    id: "q1",
    from: { id: 741845719, username: "kucheryaviij" },
    message: { chat: { id: 741845719 }, message_id: 10 },
    data: "admin:approve:999111",
  });
  assert.ok(state.apiCalls.some((c) => String(c.payload.chat_id) === "999111" && c.payload.text.includes("активирован")));

  // Now stranger is active
  const access = await checkUserAccess("999111", "stranger");
  assert.equal(access.allowed, true);

  // Admin bans stranger via /ban command
  await messageHandler({ chat: { id: 741845719 }, from: { username: "kucheryaviij" }, text: "/ban 999111" });
  const accessBanned = await checkUserAccess("999111", "stranger");
  assert.equal(accessBanned.allowed, false);
  assert.equal(accessBanned.status, "banned");
});

test("Ingest listings computes Price Drop, respects polygon filter and wishlist lifecycle", async () => {
  resetMockState();
  const prevSecret = RUNTIME_CONFIG.INGEST_SECRET;
  RUNTIME_CONFIG.INGEST_SECRET = "test-secret-123";

  try {
    // Unauthorized ingest rejected
    const bad = await handleIngest({ secret: "wrong", items: [] });
    assert.equal(bad.status, "error");

    // Ingest inside and outside polygon
    const res1 = await handleIngest({
      secret: "test-secret-123",
      items: [
        {
          id: "wola_1",
          source: "otodom",
          country: "Poland",
          city: "Warszawa",
          title: "Inside Polygon Flat",
          url: "https://otodom.pl/1",
          deal_type: "rent",
          property_type: "apartment",
          price_pln: 4500,
          area_sqm: 50,
          latitude: 52.232,
          longitude: 20.99,
        },
        {
          id: "out_1",
          source: "otodom",
          country: "Poland",
          city: "Warszawa",
          title: "Outside Polygon House",
          url: "https://otodom.pl/2",
          deal_type: "rent",
          property_type: "house",
          price_pln: 4800,
          area_sqm: 100,
          latitude: 52.35,
          longitude: 21.1,
        },
      ],
    });
    assert.equal(res1.upserted, 2);

    // Price Drop re-ingest: 4500 -> 3960 (-540 PLN, -12%)
    await handleIngest({
      secret: "test-secret-123",
      items: [
        {
          id: "wola_1",
          source: "otodom",
          country: "Poland",
          city: "Warszawa",
          title: "Inside Polygon Flat",
          url: "https://otodom.pl/1",
          price_pln: 3960,
          area_sqm: 50,
        },
      ],
    });

    // Save preferences with polygon
    await savePrefsEndpoint(
      {
        city: "warsaw",
        deal_type: "rent",
        property_type: "apartment",
        boundary_polygon: [
          [52.21, 20.96],
          [52.25, 20.96],
          [52.25, 21.02],
          [52.21, 21.02],
        ],
      },
      { user: { id: 741845719 } }
    );
    const loadedPrefs = await getPrefsEndpoint({}, { user: { id: 741845719 } });
    assert.equal(loadedPrefs.preferences.boundary_polygon.length, 4);

    // Query listings with user's polygon from DB
    const listRes = await getListingsEndpoint({}, { user: { id: 741845719 } });
    assert.equal(listRes.count, 1);
    assert.equal(listRes.listings[0].id, "wola_1");
    assert.equal(listRes.listings[0].price_drop, 540);
    assert.equal(listRes.listings[0].price_drop_percent, 12);

    // Mark as wishlist and confirm query returns it in state=wishlist
    await setDecisionEndpoint({ listing_id: "otodom:wola_1", state: "wishlist" }, { user: { id: 741845719 } });
    const wlRes = await getListingsEndpoint({ state: "wishlist" }, { user: { id: 741845719 } });
    assert.equal(wlRes.count, 1);
  } finally {
    RUNTIME_CONFIG.INGEST_SECRET = prevSecret;
  }
});
