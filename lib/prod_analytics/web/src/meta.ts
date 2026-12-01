import { setLocale } from "./i18n";

/** Project settings from GET /api/meta, loaded once at app start. Defaults apply when the call fails. */
export interface ProjectMeta { title: string; locale: "en" | "ru"; active_unit: string | null; resources: string[] }

export const DEFAULT_TITLE = "Production analytics";
let meta: ProjectMeta = { title: DEFAULT_TITLE, locale: "en", active_unit: null, resources: [] };

export const getMeta = (): ProjectMeta => meta;

/** The resource behind the "credits" figures: Kling credits when present, else the first non-USD resource. */
export function creditsResource(): string {
  const r = meta.resources;
  return r.includes("kling_credits") || !r.some((x) => x !== "usd") ? "kling_credits" : (r.find((x) => x !== "usd") as string);
}

export async function loadMeta(): Promise<ProjectMeta> {
  try {
    const r = await fetch("/api/meta");
    if (!r.ok) throw new Error(String(r.status));
    const d = await r.json();
    meta = {
      title: typeof d.title === "string" && d.title ? d.title : DEFAULT_TITLE,
      locale: d.locale === "ru" ? "ru" : "en",
      active_unit: typeof d.active_unit === "string" ? d.active_unit : null,
      resources: Array.isArray(d.resources) ? d.resources.filter((x: unknown) => typeof x === "string") : [],
    };
  } catch {
    /* keep defaults */
  }
  setLocale(meta.locale);
  document.documentElement.lang = meta.locale;
  document.title = meta.title;
  return meta;
}
