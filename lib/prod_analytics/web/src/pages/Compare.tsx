import { useMemo } from "react";
import { Link } from "react-router-dom";
import type { EChartsOption } from "echarts";
import { Overview, useApi } from "../api";
import { Card, Chart, Loading, PageHead, Section } from "../components/ui";
import { COLORS, featL } from "../format";
import { t } from "../i18n";
import { CompareTable } from "./shared";

export function ComparePage() {
  const { data, error } = useApi<Overview>("/api/overview");
  const charts = useMemo(() => {
    if (!data) return [];
    const feats = [...new Set(data.compare.map((r) => r.feature))];
    return feats.map((f) => {
      const rows = data.compare.filter((r) => r.feature === f && r.attempts);
      const opt: EChartsOption = {
        xAxis: { type: "category", data: rows.map((r) => `${r.value ?? "—"}${r.enough_data ? "" : " *"}`) },
        yAxis: { type: "value", name: t("cmp.attempts_per_clip_axis") },
        tooltip: { trigger: "axis" },
        series: [{ name: t("cmp.attempts_per_accepted"), type: "bar", data: rows.map((r) => r.attempts_per_accepted ?? 0),
          itemStyle: { color: COLORS.accent, borderRadius: [5, 5, 0, 0] }, barMaxWidth: 48,
          label: { show: true, position: "top", formatter: (p: any) => (p.value ? Number(p.value).toFixed(2) : "—") } }],
      };
      return { f, opt };
    });
  }, [data]);
  if (!data) return <Loading error={error} />;
  return (
    <>
      <PageHead title={t("cmp.title")} crumb={<><Link to="/">{t("nav.overview")}</Link> / {t("cmp.crumb")}</>}
        meta={t("cmp.meta")} />
      <div className="grid g3">
        {charts.map(({ f, opt }) => <Card key={f} title={featL(f)}><Chart option={opt} height={240} /></Card>)}
      </div>
      <Section title={t("cmp.table")}><CompareTable rows={data.compare} /></Section>
    </>
  );
}
