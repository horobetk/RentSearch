import { db } from "sdk";
import { eq } from "sdk/db";
import { preferences } from "../schema.js";

export default async function (input = {}, ctx = {}) {
  const chatId = String(ctx?.user?.id || input.chat_id || "");
  if (!chatId) return { status: "error", error: "Missing chat_id" };

  const rows = await db.select().from(preferences).where(eq(preferences.chatId, chatId));
  const row = rows?.[0];
  if (!row) {
    return {
      status: "ok",
      preferences: {
        chat_id: chatId,
        city: "warsaw",
        country: "poland",
        deal_type: "rent",
        property_type: "apartment",
        max_price: 5000,
        currency: "PLN",
        max_commute_min: 30,
        max_supermarket_walk_min: 10,
        pets_required: false,
        schedule_interval_hours: 2,
        tenant_name: "Kirill",
        people_count: 1,
        move_in_date: "ASAP",
        boundary_polygon: null,
      },
    };
  }

  let polygon = null;
  try {
    polygon = row.boundaryPolygonJson ? JSON.parse(row.boundaryPolygonJson) : null;
  } catch (_) {}

  return {
    status: "ok",
    preferences: {
      chat_id: row.chatId,
      city: row.city,
      country: row.country,
      deal_type: row.dealType,
      property_type: row.propertyType,
      min_price: row.minPrice,
      max_price: row.maxPrice,
      currency: row.currency,
      max_commute_min: row.maxCommuteMin,
      max_supermarket_walk_min: row.maxSupermarketWalkMin,
      pets_required: Boolean(row.petsRequired),
      schedule_interval_hours: row.scheduleIntervalHours,
      tenant_name: row.tenantName,
      people_count: row.peopleCount,
      move_in_date: row.moveInDate,
      boundary_polygon: polygon,
    },
  };
}
