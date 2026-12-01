import { useMemo } from "react";
import { Link, useParams } from "react-router-dom";
import type { EChartsOption } from "echarts";
import { UnitRow, useApi } from "../api";
import { Card, Chart, Loading, PageHead, Section } from "../components/ui";
import { COLORS, hours, ST_COLOR, dur } from "../format";
import { t } from "../i18n";
import { UnitsTable } from "./shared";

export function SeasonPage() {
  const { n = "1" } = useParams();
  const { data, error } = useApi<{ season: number; units: UnitRow[] }>(`/api/season/${n}`);
  const charts = useMemo(() => {
    if (!data) return null;
    const act = data.units.filter((u) => u.attempts);
    const outcome: EChartsOption = {
      xAxis: { type: "category", data: act.map((u) => u.code) }, yAxis: { type: "value", minInterval: 1 },
      series: [
        { name: t("st.ACCEPTED"), type: "bar", stack: "s", data: act.map((u) => u.accepted), itemStyle: { color: ST_COLOR.ACCEPTED } },
        { name: t("st.SUPERSEDED"), type: "bar", stack: "s", data: act.map((u) => u.superseded), itemStyle: { color: ST_COLOR.SUPERSEDED } },
        { name: t("st.rejected_failed"), type: "bar", stack: "s", data: act.map((u) => u.rejected), itemStyle: { color: ST_COLOR.REJECTED } },
        { name: t("st.COMPLETED"), type: "bar", stack: "s", data: act.map((u) => u.undecided), itemStyle: { color: ST_COLOR.COMPLETED } },
      ],
    };
    const time: EChartsOption = {
      xAxis: { type: "category", data: act.map((u) => u.code) }, yAxis: { type: "value", name: t("u.h_short") },
      tooltip: { trigger: "axis", valueFormatter: (v: any) => dur(Number(v) * 3600) },
      series: [
        { name: t("time.claude"), type: "bar", stack: "t", data: act.map((u) => hours(u.claude_s)), itemStyle: { color: COLORS.claude } },
        { name: t("time.external"), type: "bar", stack: "t", data: act.map((u) => hours(u.external_s)), itemStyle: { color: COLORS.external } },
        { name: t("time.local"), type: "bar", stack: "t", data: act.map((u) => hours(u.local_s)), itemStyle: { color: COLORS.local } },
      ],
    };
    return { outcome, time };
  }, [data]);
  if (!data || !charts) return <Loading error={error} />;
  const eps = data.units.filter((u) => u.kind === "episode");
  return (
    <>
      <PageHead title={t("season.title", { n })} crumb={<><Link to="/">{t("nav.overview")}</Link> / {t("season.crumb")}</>}
        meta={t("season.meta", { n: eps.length })} />
      <UnitsTable rows={data.units} />
      <div className="grid g2 section">
        <Card title={t("season.outcome_by_unit")}><Chart option={charts.outcome} height={320} /></Card>
        <Card title={t("season.time_by_unit")}><Chart option={charts.time} height={320} /></Card>
      </div>
      <Section title={t("season.per_minute")}>
        <div className="callout">{t("season.per_minute_note")}</div>
      </Section>
    </>
  );
}
