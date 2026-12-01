import { useCallback, useEffect, useState } from "react";

export type Basis = "actual" | "reconciled" | "estimated" | "unknown" | "approximate";

export interface UnitRow {
  code: string; kind: string; status: string | null; final_s: number | null;
  attempts: number; video: number; accepted: number; rejected: number; superseded: number; undecided: number;
  credits: number | null; usd: number | null; usd_est: boolean; waste_credits: number | null; waste_usd: number | null;
  claude_s: number; external_s: number; local_s: number; production_s: number; owner_wait_s: number;
}
export interface OpRow { op: string; provider: string; total: number; seconds: number | null; [status: string]: number | string | null }
export interface DayRow { day: string; claude_s: number; external_s: number; local_s: number; production_s: number; owner_wait_s: number }
export interface Budget { scope: string; resource: string; component: string | null; limit: number; spent: number; remaining: number; unknown: number; statement: string | null }
export interface CompareRow { feature: string; model: string | null; value: string | null; attempts: number; accepted: number; rejected: number; failed: number; credits: number | null; attempts_per_accepted: number | null; enough_data: boolean }
export interface Metrics { video_acceptance_rate: number | null; video_attempts_per_accepted_clip: number | null; wasted: Record<string, number>; kling_credits_total: number | null; credits_per_accepted_generated_second: number | null }
export interface TimeSummary { production_s: number; claude_s: number; claude_tool_s: number; external_s: number; local_s: number; owner_wait_s: number; calendar: { from: string | null; to: string | null; seconds: number | null } }
export interface Overview { units: UnitRow[]; metrics: Metrics; time: TimeSummary; ops: OpRow[]; days: DayRow[]; budgets: Budget[]; compare: CompareRow[] }
export interface ShotRow {
  code: string; scene: number | null; description: string | null; status: string | null;
  ops: Record<string, { total: number; accepted: number; rejected: number }>;
  credits: number | null; usd: number | null; op_seconds: number | null; attempts: number; final: string[];
}
export interface UnitView {
  unit: { code: string; kind: string; status: string | null; final_duration_s: number | null };
  summary: UnitRow; metrics: Metrics; time: TimeSummary; shots: ShotRow[];
  clips: { clip: string; status: string; n: number }[]; ops: OpRow[]; days: DayRow[];
  top: { started_at: string; category: string; label: string; duration_s: number; basis: string }[];
  budgets: Budget[]; compare: CompareRow[];
}
export interface Charge { resource: string; amount: number | null; basis: Basis; note: string | null }
export interface Attempt {
  id: number; natural_key: string; provider: string; external_id: string | null; op_type: string; model: string | null;
  clip: string | null; attempt_no: number | null; requested_duration_s: number | null; requested_resolution: string | null;
  output_duration_s: number | null; output_resolution: string | null; started_at: string | null; finished_at: string | null;
  duration_s: number | null; duration_basis: Basis; status: string; failure_kind: string | null; rejection_reason: string | null;
  output_path: string | null; provenance: string | null; historical: number; charges: Charge[];
  inputs: { role: string; path: string }[]; has_output: boolean;
}
export interface ShotView { unit: string; shot: { code: string; scene: number | null; description: string | null; status: string | null }; attempts: Attempt[]; final: string[]; features: { clip: string; name: string; value: string | null }[] }
export interface LogRow { id: number; op_type: string; provider: string; model: string | null; status: string; failure_kind: string | null; rejection_reason: string | null; clip: string | null; attempt_no: number | null; started_at: string | null; finished_at: string | null; duration_s: number | null; historical: number; unit: string | null; shot: string | null; credits: number | null; usd: number | null; usd_basis: Basis | null }
export interface Meta { units: { code: string; kind: string; attempts: number }[]; seasons: number[]; updated_at: string | null; title?: string; locale?: "en" | "ru"; active_unit?: string | null; resources?: string[] }

/** Fetch JSON, re-fetching every `refreshMs` (data are synced in the background after each production step). */
export function useApi<T>(url: string, refreshMs = 30000): { data: T | null; error: string | null; reload: () => void } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(() => {
    fetch(url)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`${r.status} ${r.statusText}`))))
      .then((d) => { setData(d); setError(null); })
      .catch((e) => setError(String(e)));
  }, [url]);
  useEffect(() => {
    setData(null);
    load();
    const id = window.setInterval(load, refreshMs);
    return () => window.clearInterval(id);
  }, [load, refreshMs]);
  return { data, error, reload: load };
}

export const previewUrl = (p: string) => `/preview?path=${encodeURIComponent(p)}`;
export const posterUrl = (p: string) => `/poster?path=${encodeURIComponent(p)}`;
export const mediaUrl = (p: string) => `/media?path=${encodeURIComponent(p)}`;
