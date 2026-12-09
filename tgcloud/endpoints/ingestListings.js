import { db } from "sdk";
import { eq } from "sdk/db";
import { listings, priceHistory } from "../schema.js";
import { RUNTIME_CONFIG } from "../lib/config_loader.js";

export function computePriceDrop(prevPrice, prevCurrency, newPrice, newCurrency) {
  if (
    prevPrice != null &&
    prevPrice > 0 &&
    newPrice > 0 &&
    String(prevCurrency || "").toUpperCase() === String(newCurrency || "").toUpperCase() &&
    newPrice < prevPrice
  ) {
    const drop = Math.round((prevPrice - newPrice) * 100) / 100;
    const dropPct = Math.round((drop / prevPrice) * 1000) / 10;
    return { previousPrice: prevPrice, priceDrop: drop, priceDropPercent: dropPct };
  }
  return { previousPrice: null, priceDrop: null, priceDropPercent: null };
}

export async function handleIngest(input = {}, deps = {}) {
  const dbConn = deps.db || db;
  const config = deps.config || RUNTIME_CONFIG;
  const secret = String(input.secret || "");

  if (!config.INGEST_SECRET || secret !== config.INGEST_SECRET) {
    return { status: "error", error: "Unauthorized ingest secret" };
  }

  const items = Array.isArray(input.items) ? input.items : [];
  const now = new Date().toISOString();
  let upserted = 0;

  for (const item of items) {
    const source = String(item.source || "unknown").toLowerCase();
    const lid = String(item.id || "");
    const compositeId = String(item.composite_id || `${source}:${lid}`);
    const effPrice = Number(item.effective_price || item.price_pln || item.price_eur || 0);
    const currency = String(item.currency || (String(item.country || "").toLowerCase().includes("ital") ? "EUR" : "PLN"));
    const areaSqm = Number(item.area_sqm || 0);
    const pricePerSqm = areaSqm > 0 && effPrice > 0 ? Math.round((effPrice / areaSqm) * 100) / 100 : null;

    const existing = await dbConn.select().from(listings).where(eq(listings.compositeId, compositeId));
    let dropInfo = { previousPrice: null, priceDrop: null, priceDropPercent: null };

    if (existing && existing.length > 0) {
      const prev = existing[0];
      dropInfo = computePriceDrop(prev.effectivePrice, prev.currency, effPrice, currency);
      if (effPrice > 0 && effPrice !== prev.effectivePrice) {
        await dbConn.insert(priceHistory).values({ compositeId, price: effPrice, currency, recordedAt: now }).run();
      }
      await dbConn
        .update(listings)
        .set({
          title: String(item.title || prev.title),
          effectivePrice: effPrice,
          pricePln: item.price_pln ?? prev.pricePln,
          priceEur: item.price_eur ?? prev.priceEur,
          adminFee: item.admin_fee ?? prev.adminFee,
          trueMonthlyCost: item.true_monthly_cost ?? prev.trueMonthlyCost,
          pricePerSqm: pricePerSqm ?? prev.pricePerSqm,
          previousPrice: dropInfo.previousPrice ?? prev.previousPrice,
          priceDrop: dropInfo.priceDrop ?? prev.priceDrop,
          priceDropPercent: dropInfo.priceDropPercent ?? prev.priceDropPercent,
          suitabilityScore: item.suitability_score ?? prev.suitabilityScore,
          aiSummary: item.ai_summary ?? prev.aiSummary,
          updatedAt: now,
        })
        .where(eq(listings.compositeId, compositeId))
        .run();
    } else {
      await dbConn
        .insert(listings)
        .values({
          compositeId,
          id: lid || compositeId,
          source,
          country: String(item.country || "Poland"),
          city: String(item.city || "Warsaw"),
          title: String(item.title || "Listing"),
          url: String(item.url || ""),
          dealType: String(item.deal_type || "rent").toLowerCase(),
          propertyType: String(item.property_type || "apartment").toLowerCase(),
          pricePln: item.price_pln ?? null,
          priceEur: item.price_eur ?? null,
          effectivePrice: effPrice,
          currency,
          adminFee: Number(item.admin_fee || 0),
          areaSqm,
          rooms: Number(item.rooms || 1),
          latitude: item.latitude != null ? Number(item.latitude) : null,
          longitude: item.longitude != null ? Number(item.longitude) : null,
          description: String(item.description || ""),
          photosJson: JSON.stringify(Array.isArray(item.photos) ? item.photos : []),
          centerDurationMin: item.center_duration_min ?? null,
          transitDurationMin: item.transit_duration_min ?? null,
          supermarketName: item.supermarket_name ?? null,
          supermarketWalkMin: item.supermarket_walk_min ?? null,
          parksCount: Number(item.parks_count || 0),
          hazardFlags: item.hazard_flags ? String(item.hazard_flags) : null,
          trueMonthlyCost: item.true_monthly_cost ?? effPrice,
          renovationGrade: item.renovation_grade ?? null,
          petPolicy: item.pet_policy ?? null,
          suitabilityScore: Number(item.suitability_score || 0),
          aiSummary: item.ai_summary ?? null,
          pricePerSqm,
          previousPrice: null,
          priceDrop: null,
          priceDropPercent: null,
          updatedAt: now,
        })
        .run();

      if (effPrice > 0) {
        await dbConn.insert(priceHistory).values({ compositeId, price: effPrice, currency, recordedAt: now }).run();
      }
    }
    upserted++;
  }

  return { status: "ok", upserted };
}

export default async function (input = {}) {
  return await handleIngest(input);
}
