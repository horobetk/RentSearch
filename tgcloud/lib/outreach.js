/**
 * Personalized Landlord Outreach Message Generator (PL / IT) for Telegram Serverless.
 */

export function generateOutreachMessage({
  title = "Mieszkanie",
  country = "Poland",
  tenantName = "Kirill",
  peopleCount = 1,
  moveInDate = "od zaraz / ASAP",
  hasPets = false,
} = {}) {
  const c = String(country || "Poland").toLowerCase();
  const isItaly = c.includes("ital") || c === "it";

  if (isItaly) {
    const ppl = peopleCount > 1 ? `${peopleCount} persone` : "una persona";
    const petsLine = hasPets ? " Abbiamo anche un piccolo animale domestico educato." : " Non fumatori e senza animali.";
    return (
      `Buongiorno!\n\n` +
      `Ho visto il Suo annuncio relativo all'immobile "${title}".\n` +
      `Mi chiamo ${tenantName}, cerchiamo per ${ppl}, ingresso previsto: ${moveInDate}.${petsLine}\n` +
      `Sarebbe possibile concordare una visita nei prossimi giorni?\n\n` +
      `Cordiali saluti,\n${tenantName}`
    );
  }

  const ppl = peopleCount > 1 ? `${peopleCount} osoby` : "1 osoby";
  const petsLine = hasPets ? " (ze spokojnym zwierzakiem)" : " (bez zwierząt)";
  return (
    `Dzień dobry!\n\n` +
    `Zauważyłem Państwa ogłoszenie dot. wynajmu lokalu: "${title}".\n` +
    `Szukam mieszkania dla ${ppl}${petsLine}, termin wprowadzenia: ${moveInDate}.\n` +
    `Czy byłaby możliwość umówienia się na obejrzenie mieszkania w najbliższych dniach?\n\n` +
    `Pozdrawiam serdecznie,\n${tenantName}`
  );
}
