/**
 * Anti-scam & dumping price detector for Telegram Serverless.
 */

const SCAM_PATTERNS = [
  ["zaliczka przed obejrzeniem", "Требование предоплаты до осмотра (риск мошенничества)"],
  ["przedpłata przed", "Требование аванса до показа"],
  ["opłata za rezerwację przed", "Плата за бронирование до показа"],
  ["western union", "Подозрительный перевод (Western Union)"],
  ["moneygram", "Подозрительный перевод (MoneyGram)"],
  ["caparra prima della visita", "Требование залога до осмотра (caparra prima della visita)"],
  ["bonifico anticipato prima", "Перевод до просмотра (bonifico anticipato)"],
  ["wysyłka kluczy kurierem", "Отправка ключей курьером (классическая схема обмана)"],
  ["spedizione chiavi", "Отправка ключей курьером (схема обмана)"],
];

export function detectScamWarnings(listing) {
  if (!listing) return [];
  const title = String(listing.title || "");
  const desc = String(listing.description || "");
  const country = String(listing.country || "Poland").toLowerCase();
  const dealType = String(listing.dealType || listing.deal_type || "rent").toLowerCase();
  const area = Number(listing.areaSqm ?? listing.area_sqm ?? 0);
  const price = Number(
    listing.effectivePrice ?? listing.effective_price ?? listing.pricePln ?? listing.price_pln ?? listing.priceEur ?? listing.price_eur ?? 0
  );

  const warnings = [];
  const combined = `${title} ${desc}`.toLowerCase();

  for (const [phrase, reason] of SCAM_PATTERNS) {
    if (combined.includes(phrase)) {
      warnings.push(reason);
    }
  }

  if (area >= 25 && price > 0) {
    const sqm = price / area;
    const isItaly = country === "italy" || country === "italia" || country === "it";
    if (dealType === "rent") {
      if (!isItaly && sqm < 30) {
        warnings.push(`Аномально низкая цена аренды (${sqm.toFixed(1)} zł/m² < 30 zł/m²) — проверьте подлинность`);
      } else if (isItaly && sqm < 7) {
        warnings.push(`Аномально низкая цена аренды (${sqm.toFixed(1)} EUR/m² < 7 EUR/m²) — проверьте подлинность`);
      }
    } else if (dealType === "buy") {
      if (!isItaly && sqm < 4500) {
        warnings.push(`Аномально низкая цена продажи (${sqm.toFixed(0)} zł/m²) — проверьте юридический статус`);
      } else if (isItaly && sqm < 900) {
        warnings.push(`Аномально низкая цена продажи (${sqm.toFixed(0)} EUR/m²) — проверьте юридический статус`);
      }
    }
  }

  return warnings;
}
