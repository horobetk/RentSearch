import { db } from "sdk";
import { eq } from "sdk/db";
import { listings, preferences, userDecisions } from "../schema.js";
import { isPointInPolygon } from "../lib/geo.js";
import { detectScamWarnings } from "../lib/scam.js";

export default async function (input = {}, ctx = {}) {
  const chatId = String(ctx?.user?.id || input.chat_id || "");
  const stateFilter = input.state ? String(input.state).toLowerCase() : null;
  const limit = Math.max(1, Math.min(100, Number(input.limit || 50)));

  const allListings = await db.select().from(listings);
  let userPrefs = null;
  if (chatId) {
    const prefRows = await db.select().from(preferences).where(eq(preferences.chatId, chatId));
    userPrefs = prefRows?.[0] || null;
  }

  const decisions = chatId
    ? await db.select().from(userDecisions).where(eq(userDecisions.chatId, chatId))
    : [];
  const decisionMap = new Map(decisions.map((d) => [d.compositeId, d.state]));

  let polygon = null;
  if (input.polygon) polygon = input.polygon;
  else if (userPrefs?.boundaryPolygonJson) {
    try {
      polygon = JSON.parse(userPrefs.boundaryPolygonJson);
    } catch (_) {}
  }

  const cityFilter = String(input.city || "all").toLowerCase();
  const dealFilter = String(input.deal_type || "all").toLowerCase();
  const propFilter = String(input.property_type || "all").toLowerCase();

  const filtered = [];
  for (const row of allListings) {
    const dec = decisionMap.get(row.compositeId) || decisionMap.get(row.id) || "new";
    if (stateFilter === "wishlist") {
      if (dec !== "wishlist") continue;
    } else if (dec === "archived") {
      continue;
    }

    if (cityFilter !== "all") {
      const c = String(row.city || "").toLowerCase();
      if (cityFilter === "warsaw" && !c.includes("warsaw") && !c.includes("warszawa")) continue;
      if (cityFilter === "venezia" && !c.includes("venez") && !c.includes("mestre")) continue;
    }
    if (dealFilter !== "all" && String(row.dealType || "rent").toLowerCase() !== dealFilter) continue;
    if (propFilter !== "all" && String(row.propertyType || "apartment").toLowerCase() !== propFilter) continue;
    if (Array.isArray(polygon) && polygon.length >= 3 && stateFilter !== "wishlist") {
      if (!isPointInPolygon(row.latitude, row.longitude, polygon)) continue;
    }

    let photos = [];
    try {
      photos = row.photosJson ? JSON.parse(row.photosJson) : [];
    } catch (_) {}

    filtered.push({
      composite_id: row.compositeId,
      id: row.id,
      source: row.source,
      country: row.country,
      city: row.city,
      title: row.title,
      url: row.url,
      deal_type: row.dealType,
      property_type: row.propertyType,
      price_pln: row.pricePln,
      price_eur: row.priceEur,
      effective_price: row.effectivePrice,
      currency: row.currency,
      admin_fee: row.adminFee,
      area_sqm: row.areaSqm,
      rooms: row.rooms,
      latitude: row.latitude,
      longitude: row.longitude,
      description: row.description,
      photos,
      center_duration_min: row.centerDurationMin,
      transit_duration_min: row.transitDurationMin,
      supermarket_name: row.supermarketName,
      supermarket_walk_min: row.supermarketWalkMin,
      parks_count: row.parksCount,
      hazard_flags: row.hazardFlags,
      true_monthly_cost: row.trueMonthlyCost,
      renovation_grade: row.renovationGrade,
      pet_policy: row.petPolicy,
      suitability_score: row.suitabilityScore,
      ai_summary: row.aiSummary,
      price_per_sqm: row.pricePerSqm,
      previous_price: row.previousPrice,
      price_drop: row.priceDrop,
      price_drop_percent: row.priceDropPercent,
      scam_warnings: detectScamWarnings(row),
    });
    if (filtered.length >= limit) break;
  }

  return { status: "ok", count: filtered.length, listings: filtered };
}
