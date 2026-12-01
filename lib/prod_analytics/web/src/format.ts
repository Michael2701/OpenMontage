import { getLocale, t, tOr } from "./i18n";

const cache = new Map<string, Intl.NumberFormat>();
const nfmt = (o: Intl.NumberFormatOptions): Intl.NumberFormat => {
  const k = getLocale() + JSON.stringify(o);
  let f = cache.get(k);
  if (!f) { f = new Intl.NumberFormat(getLocale(), o); cache.set(k, f); }
  return f;
};

export const DASH = "—";
export const num = (x: number | null | undefined, d = 0) =>
  x === null || x === undefined ? DASH : nfmt({ maximumFractionDigits: d, minimumFractionDigits: d }).format(x);
export const usd = (x: number | null | undefined) =>
  (x === null || x === undefined ? DASH : `$${nfmt({ minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(x)}`);
export const pct = (x: number | null | undefined) => (x === null || x === undefined ? DASH : `${Math.round(x * 100)}%`);

export function dur(s: number | null | undefined): string {
  if (!s) return DASH;
  const sec = Math.round(s);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  if (h >= 48) return `${Math.floor(h / 24)} ${t("u.d")} ${h % 24} ${t("u.h")}`;
  if (h) return `${h} ${t("u.h")} ${String(m).padStart(2, "0")} ${t("u.min")}`;
  if (m) return `${m} ${t("u.min")}`;
  return `${sec} ${t("u.s")}`;
}
export const hours = (s: number | null | undefined) => (s ? Math.round((s / 3600) * 100) / 100 : 0);
export const utc = (v: string | null | undefined) => (v ? v.slice(0, 16).replace("T", " ") : DASH);

// Label lookups: translated when the value is known, the raw value otherwise.
export const opL = (k: string) => tOr("op.", k);
export const stL = (k: string) => tOr("st.", k);
export const basisL = (k: string) => tOr("basis.", k);
export const kindL = (k: string) => tOr("kind.", k);
export const provL = (k: string) => tOr("prov.", k);
export const resL = (k: string) => tOr("res.", k);
export const catL = (k: string) => tOr("cat.", k);
export const featL = (k: string) => tOr("feat.", k);

export const ST_COLOR: Record<string, string> = {
  ACCEPTED: "#16a34a", SUPERSEDED: "#d97706", REJECTED: "#dc2626", FAILED: "#7f1d1d", COMPLETED: "#94a3b8",
  RUNNING: "#60a5fa", QUEUED: "#93c5fd", CANCELLED: "#64748b",
};
export const COLORS = { claude: "#6366f1", external: "#0ea5e9", local: "#10b981", owner: "#cbd5e1", accent: "#6366f1" };
