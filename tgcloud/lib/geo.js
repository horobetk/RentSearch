/**
 * Pure ES module Ray-Casting geospatial utilities for Telegram Serverless (V8 sandbox).
 */

export function getPolygonBoundingBox(polygon) {
  if (!Array.isArray(polygon) || polygon.length < 3) return null;
  let minLat = Infinity;
  let maxLat = -Infinity;
  let minLon = Infinity;
  let maxLon = -Infinity;
  for (const pt of polygon) {
    if (!Array.isArray(pt) || pt.length < 2) return null;
    const lat = Number(pt[0]);
    const lon = Number(pt[1]);
    if (Number.isNaN(lat) || Number.isNaN(lon)) return null;
    if (lat < minLat) minLat = lat;
    if (lat > maxLat) maxLat = lat;
    if (lon < minLon) minLon = lon;
    if (lon > maxLon) maxLon = lon;
  }
  return [minLat, maxLat, minLon, maxLon];
}

export function isPointInPolygon(lat, lon, polygon) {
  const latNum = Number(lat);
  const lonNum = Number(lon);
  if (Number.isNaN(latNum) || Number.isNaN(lonNum)) return false;

  const bbox = getPolygonBoundingBox(polygon);
  if (!bbox) return false;
  const [minLat, maxLat, minLon, maxLon] = bbox;
  if (latNum < minLat || latNum > maxLat || lonNum < minLon || lonNum > maxLon) {
    return false;
  }

  let inside = false;
  const n = polygon.length;
  for (let i = 0, j = n - 1; i < n; j = i++) {
    const xi = Number(polygon[i][0]);
    const yi = Number(polygon[i][1]);
    const xj = Number(polygon[j][0]);
    const yj = Number(polygon[j][1]);

    // Check exact vertex or edge boundary
    if ((xi === latNum && yi === lonNum) || (xj === latNum && yj === lonNum)) {
      return true;
    }

    const intersect =
      yi > lonNum !== yj > lonNum &&
      latNum <= ((xj - xi) * (lonNum - yi)) / (yj - yi) + xi;
    if (intersect) inside = !inside;
  }
  return inside;
}
