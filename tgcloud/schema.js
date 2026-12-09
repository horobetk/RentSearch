import { table, integer, text, real, sql } from "sdk/db";

export const users = table("users", {
  chatId: text("chat_id").primaryKey(),
  username: text("username"),
  status: text("status").notNull().default("pending"), // pending | active | banned
  requestCount: integer("request_count").notNull().default(0),
  registeredAt: text("registered_at").notNull(),
  updatedAt: text("updated_at").notNull(),
});

export const preferences = table("preferences", {
  chatId: text("chat_id").primaryKey(),
  city: text("city").notNull().default("warsaw"),
  country: text("country").notNull().default("poland"),
  dealType: text("deal_type").notNull().default("rent"), // rent | buy | all
  propertyType: text("property_type").notNull().default("apartment"), // apartment | house | all
  minPrice: real("min_price"),
  maxPrice: real("max_price").default(5000),
  currency: text("currency").notNull().default("PLN"),
  maxCommuteMin: real("max_commute_min").default(30),
  maxSupermarketWalkMin: real("max_supermarket_walk_min").default(10),
  petsRequired: integer("pets_required").notNull().default(0),
  scheduleIntervalHours: integer("schedule_interval_hours").notNull().default(2),
  tenantName: text("tenant_name").notNull().default("Kirill"),
  peopleCount: integer("people_count").notNull().default(1),
  moveInDate: text("move_in_date").notNull().default("ASAP"),
  boundaryPolygonJson: text("boundary_polygon_json"),
  onboardingStep: text("onboarding_step"),
  updatedAt: text("updated_at").notNull(),
});

export const listings = table("listings", {
  compositeId: text("composite_id").primaryKey(),
  id: text("id").notNull(),
  source: text("source").notNull(),
  country: text("country").notNull(),
  city: text("city").notNull(),
  title: text("title").notNull(),
  url: text("url").notNull(),
  dealType: text("deal_type").notNull().default("rent"),
  propertyType: text("property_type").notNull().default("apartment"),
  pricePln: real("price_pln"),
  priceEur: real("price_eur"),
  effectivePrice: real("effective_price").notNull().default(0),
  currency: text("currency").notNull().default("PLN"),
  adminFee: real("admin_fee").default(0),
  areaSqm: real("area_sqm").default(0),
  rooms: integer("rooms").default(1),
  latitude: real("latitude"),
  longitude: real("longitude"),
  description: text("description"),
  photosJson: text("photos_json"),
  centerDurationMin: real("center_duration_min"),
  transitDurationMin: real("transit_duration_min"),
  supermarketName: text("supermarket_name"),
  supermarketWalkMin: real("supermarket_walk_min"),
  parksCount: integer("parks_count").default(0),
  hazardFlags: text("hazard_flags"),
  trueMonthlyCost: real("true_monthly_cost"),
  renovationGrade: text("renovation_grade"),
  petPolicy: text("pet_policy"),
  suitabilityScore: integer("suitability_score").default(0),
  aiSummary: text("ai_summary"),
  pricePerSqm: real("price_per_sqm"),
  previousPrice: real("previous_price"),
  priceDrop: real("price_drop"),
  priceDropPercent: real("price_drop_percent"),
  createdAt: integer("created_at", { mode: "timestamp" }).default(sql`(unixepoch())`),
  updatedAt: text("updated_at").notNull(),
});

export const userDecisions = table("user_decisions", {
  id: integer("id").primaryKey({ autoIncrement: true }),
  chatId: text("chat_id").notNull(),
  compositeId: text("composite_id").notNull(),
  state: text("state").notNull(), // wishlist | archived | new
  notes: text("notes"),
  updatedAt: text("updated_at").notNull(),
});

export const priceHistory = table("price_history", {
  id: integer("id").primaryKey({ autoIncrement: true }),
  compositeId: text("composite_id").notNull(),
  price: real("price").notNull(),
  currency: text("currency").notNull(),
  recordedAt: text("recorded_at").notNull(),
});
