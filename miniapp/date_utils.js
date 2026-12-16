/**
 * Nail Atelier — Mini App HTML escaping, URL sanitization, and salon timezone date helpers
 */

function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

function sanitizeImageUrl(url) {
  if (!url || typeof url !== "string") return null;
  try {
    const parsed = new URL(url, window.location.origin);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.href;
    }
  } catch (_) {}
  return null;
}

function getSalonTimezone() {
  const appObj = (typeof window !== "undefined" && window.app)
    ? window.app
    : (typeof globalThis !== "undefined" ? globalThis.app : null);
  const tz = appObj?.state?.salonInfo?.salon?.timezone || appObj?.state?.salonInfo?.timezone;
  return (typeof tz === "string" && tz.trim()) ? tz.trim() : "Europe/Moscow";
}

function getLocalDateString(d = new Date(), timeZone = getSalonTimezone()) {
  try {
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(d);
    const map = {};
    for (const part of parts) {
      if (part.type === "year" || part.type === "month" || part.type === "day") {
        map[part.type] = part.value;
      }
    }
    if (map.year && map.month && map.day) {
      return `${map.year}-${map.month}-${map.day}`;
    }
  } catch (_) {}
  const year = d.getFullYear();
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function addDaysToIsoDate(isoDate, offsetDays) {
  const [y, m, d] = isoDate.split("-").map(Number);
  const utc = new Date(Date.UTC(y, m - 1, d + offsetDays));
  const year = utc.getUTCFullYear();
  const month = String(utc.getUTCMonth() + 1).padStart(2, "0");
  const day = String(utc.getUTCDate()).padStart(2, "0");
  return {
    iso: `${year}-${month}-${day}`,
    weekdayIndex: utc.getUTCDay(),
    day: utc.getUTCDate(),
    monthIndex: utc.getUTCMonth(),
  };
}
