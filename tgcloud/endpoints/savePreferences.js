import { db } from "sdk";
import { eq } from "sdk/db";
import { preferences } from "../schema.js";

export default async function (input = {}, ctx = {}) {
  const chatId = String(ctx?.user?.id || input.chat_id || "");
  if (!chatId) return { status: "error", error: "Missing chat_id" };

  const now = new Date().toISOString();
  const polyJson = Array.isArray(input.boundary_polygon) && input.boundary_polygon.length >= 3
    ? JSON.stringify(input.boundary_polygon)
    : null;

  const values = {
    chatId,
    city: String(input.city || "warsaw").toLowerCase(),
    country: String(input.country || (input.city === "venezia" ? "italy" : "poland")).toLowerCase(),
    dealType: String(input.deal_type || "rent").toLowerCase(),
    propertyType: String(input.property_type || "apartment").toLowerCase(),
    minPrice: input.min_price != null ? Number(input.min_price) : null,
    maxPrice: input.max_price != null ? Number(input.max_price) : null,
    currency: String(input.currency || (input.city === "venezia" ? "EUR" : "PLN")),
    maxCommuteMin: input.max_commute_min != null ? Number(input.max_commute_min) : 30,
    maxSupermarketWalkMin: input.max_supermarket_walk_min != null ? Number(input.max_supermarket_walk_min) : 10,
    petsRequired: input.pets_required ? 1 : 0,
    scheduleIntervalHours: Number(input.schedule_interval_hours ?? 2),
    tenantName: String(input.tenant_name || "Kirill").slice(0, 80),
    peopleCount: Math.max(1, Math.min(20, Number(input.people_count || 1))),
    moveInDate: String(input.move_in_date || "ASAP").slice(0, 100),
    boundaryPolygonJson: polyJson,
    updatedAt: now,
  };

  const existing = await db.select().from(preferences).where(eq(preferences.chatId, chatId));
  if (existing && existing.length > 0) {
    await db.update(preferences).set(values).where(eq(preferences.chatId, chatId)).run();
  } else {
    await db.insert(preferences).values(values).run();
  }

  return { status: "ok", preferences: { ...values, boundary_polygon: polyJson ? JSON.parse(polyJson) : null } };
}
