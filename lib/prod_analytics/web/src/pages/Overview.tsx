import { useMemo } from "react";
import type { EChartsOption } from "echarts";
import { Overview, useApi } from "../api";
import { Card, Chart, Kpi, Loading, PageHead, Section } from "../components/ui";
import { COLORS, dur, num, opL, pct, resL, usd } from "../format";
import { t } from "../i18n";
import { creditsResource, getMeta } from "../meta";
import { DaysTable, OpsTable, UnitsTable, daysBars, statusBars, timeDonut } from "./shared";

export function OverviewPage() {
  const { data, error } = useApi<Overview>("/api/overview");
  const cres = creditsResource();
  const charts = useMemo(() => {
    if (!data) return null;
    const act = data.units.filter((u) => u.attempts || u.credits);
    const credits: EChartsOption = {
      xAxis: { type: "category", data: act.map((u) => u.code) }, yAxis: { type: "value" },
      series: [
        { name: t("ov.on_accepted"), type: "bar", stack: "c", data: act.map((u) => (u.credits ?? 0) - (u.waste_credits ?? 0)), itemStyle: { color: COLORS.accent } },
        { name: t("ov.on_waste"), type: "bar", stack: "c", data: act.map((u) => u.waste_credits ?? 0), itemStyle: { color: "#ef4444", borderRadius: [4, 4, 0, 0] } },
      ],
    };
    const ops = data.ops.filter((o) => o.op !== "reference_image");
    const st = statusBars(ops.map((o) => opL(o.op)), Object.fromEntries(
      ["ACCEPTED", "SUPERSEDED", "REJECTED", "FAILED", "COMPLETED"].map((s) => [s, ops.map((o) => o[s] as number)])), true);
    return { credits, st, donut: timeDonut(data.time.claude_s, data.time.external_s, data.time.local_s), days: daysBars(data.days) };
  }, [data]);
  if (!data || !charts) return <Loading error={error} />;

  const au = getMeta().active_unit;
  const budget = (res: string) => data.budgets.find((b) => (!au || b.scope === au) && b.resource === res);
  const kb = budget(cres);
  const fb = budget("usd");
  const credits = data.units.reduce((a, u) => a + (u.credits ?? 0), 0);
  const money = data.units.reduce((a, u) => a + (u.usd ?? 0), 0);
  const waste = data.units.reduce((a, u) => a + (u.waste_credits ?? 0), 0);
  const m = data.metrics, tm = data.time;
  return (
    <>
      <PageHead title={t("ov.title")} crumb={t("ov.crumb")}
        meta={`${tm.calendar.from?.slice(0, 10) ?? ""} — ${tm.calendar.to?.slice(0, 10) ?? ""}`} />
      <div className="grid g4">
        <Kpi label={resL(cres)} value={num(credits)} sub={kb ? t("ov.budget_sub", { scope: kb.scope, spent: num(kb.spent), limit: num(kb.limit), left: num(kb.remaining) }) : ""} progress={kb ? kb.spent / kb.limit : null} />
        <Kpi label={t("ov.paid_usd")} value={usd(money)} sub={fb ? t("ov.usd_budget_sub", { scope: fb.scope, spent: usd(fb.spent), limit: usd(fb.limit) }) : t("ov.price_estimate")} progress={fb ? fb.spent / fb.limit : null} />
        <Kpi label={t("ov.accept_rate")} value={pct(m.video_acceptance_rate)} sub={t("ov.attempts_per_clip", { n: num(m.video_attempts_per_accepted_clip, 2) })} />
        <Kpi label={t("kpi.waste")} value={`${num(waste)} ${t("u.cr")}`} sub={t("ov.waste_share", { p: pct(credits ? waste / credits : null) })} tone={waste ? "bad" : undefined} />
        <Kpi label={t("kpi.production_time")} value={dur(tm.production_s)} sub={t("ov.union_intervals")} />
        <Kpi label={t("ov.claude_working")} value={dur(tm.claude_s)} sub={t("ov.claude_tools", { d: dur(tm.claude_tool_s) })} />
        <Kpi label={t("ov.ext_local")} value={dur(tm.external_s + tm.local_s)} sub={t("ov.ext_local_sub", { ext: dur(tm.external_s), local: dur(tm.local_s) })} />
        <Kpi label={t("time.owner_wait")} value={dur(tm.owner_wait_s)} sub={t("ov.between_turns")} />
      </div>

      <Section title={t("ov.units_summary")} hint={t("ov.units_hint")}>
        <UnitsTable rows={data.units} />
      </Section>

      <div className="grid g3 section">
        <Card title={t("ov.credits_by_unit", { res: resL(cres) })} hint={t("ov.on_accepted_and_waste")}><Chart option={charts.credits} /></Card>
        <Card title={t("ov.time_spent")}><Chart option={charts.donut} /></Card>
        <Card title={t("ov.attempts_by_status")} hint={t("ov.no_library")}><Chart option={charts.st} /></Card>
      </div>

      <Section title={t("sec.ops_by_status")}><OpsTable rows={data.ops} /></Section>

      <div className="grid g21 section">
        <Card title={t("sec.time_by_day")}><Chart option={charts.days} height={300} /></Card>
        <div><DaysTable rows={data.days} /></div>
      </div>
    </>
  );
}
