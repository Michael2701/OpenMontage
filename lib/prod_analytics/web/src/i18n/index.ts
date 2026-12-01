import en from "./en";
import ru from "./ru";

export type Locale = "en" | "ru";
export type Key = keyof typeof en;

const DICT: Record<Locale, Record<string, string>> = { en, ru };
let current: Locale = "en";

export const getLocale = (): Locale => current;
export function setLocale(l: string | null | undefined) {
  current = l === "ru" ? "ru" : "en";
}

function fill(s: string, params?: Record<string, string | number>): string {
  return params ? s.replace(/\{(\w+)\}/g, (m, k) => (k in params ? String(params[k]) : m)) : s;
}

/** Translate a known key (typo-checked at compile time); `{name}` placeholders are filled from `params`. */
export function t(key: Key, params?: Record<string, string | number>): string {
  return fill(DICT[current][key] ?? en[key] ?? key, params);
}

/** Translate `prefix + raw` when such a key exists, else return `raw` (labels for open-ended values from the data). */
export function tOr(prefix: string, raw: string | null | undefined): string {
  if (raw === null || raw === undefined) return "";
  const k = prefix + raw;
  const s = DICT[current][k] ?? (en as Record<string, string>)[k];
  return s === undefined ? raw : s;
}
