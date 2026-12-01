import { useMemo } from "react";
import { Link, useParams } from "react-router-dom";
import { ShotRow, UnitView, useApi } from "../api";
import { Col, DataTable, sum } from "../components/DataTable";
import { BasisTag, Card, Chart, Kpi, Loading, Media, PageHead, Section, Tag } from "../components/ui";
import { DASH, catL, dur, kindL, num, pct, resL, usd, utc } from "../format";
import { t } from "../i18n";
import { creditsResource } from "../meta";
import { BudgetsTable, CompareTable, DaysTable, OpsTable, daysBars, statusBars, timeDonut } from "./shared";

const Frac = ({ a, t: tot }: { a: number; t: number }) => (tot ? <span className="frac"><b>{a}</b><span> / {tot}</span></span> : <span className="zero">—</span>);

export function UnitPage() {
  const { code = "" } = useParams();
  const { data, error } = useApi<UnitView>(`/api/unit/${code}`);
  const cres = creditsResource();
  const charts = useMemo(() => {
    if (!data) return null;
    const clips = [...new Set(data.clips.map((c) => c.clip))].filter(Boolean);
    const st: Record<string, number[]> = {};
    for (const s of ["ACCEPTED", "SUPERSEDED", "REJECTED", "FAILED", "COMPLETED"])
      st[s] = clips.map((cl) => data.clips.filter((c) => c.clip === cl && c.status === s).reduce((a, c) => a + c.n, 0));
    return { clips: statusBars(clips, st), days: daysBars(data.days), donut: timeDonut(data.time.claude_s, data.time.external_s, data.time.local_s) };
  }, [data]);
  if (!data || !charts) return <Loading error={error} />;
  const s = data.summary, m = data.metrics, tm = data.time;
  const kb = data.budgets.find((b) => b.resource === cres);
  const fb = data.budgets.find((b) => b.resource === "usd");

  const shotCols: Col<ShotRow>[] = [
    { header: t("unit.shot"), accessorKey: "code", cell: (c) => <Link to={`/unit/${code}/shot/${c.getValue()}`} onClick={(e) => e.stopPropagation()}><b>{c.getValue() as string}</b></Link>, meta: { foot: () => t("c.total") } },
    { header: t("unit.scene"), accessorKey: "scene", meta: { num: true } },
    { header: t("unit.action"), accessorKey: "description", cell: (c) => <span className="why" style={{ color: "inherit" }}>{(c.getValue() as string) ?? DASH}</span>, meta: { wrap: true } },
    { header: t("unit.video_acc_total"), id: "video", accessorFn: (r) => r.ops.video.total, cell: (c) => <Frac a={c.row.original.ops.video.accepted} t={c.row.original.ops.video.total} />, meta: { num: true, foot: (r) => num(sum(r, (x) => x.ops.video.total)) } },
    { header: t("unit.video_rejected"), id: "vrej", accessorFn: (r) => r.ops.video.rejected, cell: (c) => (c.getValue() ? <span className="bad-n">{c.getValue() as number}</span> : <span className="zero">0</span>), meta: { num: true, foot: (r) => num(sum(r, (x) => x.ops.video.rejected)) } },
    { header: t("unit.frames"), id: "frames", accessorFn: (r) => r.ops.frame_image.total, meta: { num: true, foot: (r) => num(sum(r, (x) => x.ops.frame_image.total)) } },
    { header: t("unit.lips_acc_total"), id: "lips", accessorFn: (r) => r.ops.lipsync.total, cell: (c) => <Frac a={c.row.original.ops.lipsync.accepted} t={c.row.original.ops.lipsync.total} />, meta: { num: true, foot: (r) => num(sum(r, (x) => x.ops.lipsync.total)) } },
    { header: resL(cres), accessorKey: "credits", cell: (c) => num(c.getValue() as number), meta: { num: true, foot: (r) => num(sum(r, (x) => x.credits)) } },
    { header: "USD", accessorKey: "usd", cell: (c) => usd(c.getValue() as number), meta: { num: true, foot: (r) => usd(sum(r, (x) => x.usd)) } },
    { header: t("tbl.op_time"), accessorKey: "op_seconds", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.op_seconds)) } },
    { header: t("unit.in_edit"), id: "final", accessorFn: (r) => r.final.length, cell: (c) => c.row.original.final.length ? c.row.original.final.map((f) => <Tag key={f}>{f.split("/").pop()!.replace(/_fal_composite|\.mov|\.mp4/g, "")}</Tag>) : <span className="zero">—</span> },
  ];
  type Top = UnitView["top"][number];
  const topCols: Col<Top>[] = [
    { header: t("unit.start_utc"), accessorKey: "started_at", cell: (c) => utc(c.getValue() as string), meta: { foot: () => t("c.total") } },
    { header: t("unit.category"), accessorFn: (r) => catL(r.category) },
    { header: t("unit.what"), accessorKey: "label" },
    { header: t("unit.duration"), accessorKey: "duration_s", cell: (c) => <b>{dur(c.getValue() as number)}</b>, meta: { num: true, foot: (r) => dur(sum(r, (x) => x.duration_s)) } },
    { header: t("unit.basis"), accessorKey: "basis", cell: (c) => <BasisTag basis={c.getValue() as string} /> },
  ];

  return (
    <>
      <PageHead title={code} crumb={<><Link to="/">{t("nav.overview")}</Link> / {t("unit.crumb")}</>}
        meta={<>{kindL(data.unit.kind)}{data.unit.status ? ` · ${t("unit.status", { s: data.unit.status })}` : ""}</>} />
      <div className="grid g4">
        <Kpi label={resL(cres)} value={num(s.credits)} sub={kb ? t("unit.budget_sub", { spent: num(kb.spent), limit: num(kb.limit), left: num(kb.remaining) }) : t("unit.no_budget")} progress={kb ? kb.spent / kb.limit : null} />
        <Kpi label="USD" value={usd(s.usd)} sub={fb ? `${t("unit.paid_services", { spent: usd(fb.spent), limit: usd(fb.limit) })}${s.usd_est ? ` · ${t("basis.estimated_short")}` : ""}` : t("unit.no_budget")} progress={fb ? fb.spent / fb.limit : null} />
        <Kpi label={t("tbl.attempts")} value={num(s.attempts)} sub={t("unit.attempts_sub", { acc: s.accepted, rej: s.rejected, sup: s.superseded })} />
        <Kpi label={t("unit.attempts_per_clip")} value={num(m.video_attempts_per_accepted_clip, 2)} sub={t("unit.accept_rate", { p: pct(m.video_acceptance_rate) })} />
        <Kpi label={t("kpi.waste")} value={`${num(s.waste_credits)} ${t("u.cr")}`} sub={s.waste_usd ? `+ ${usd(s.waste_usd)}` : t("unit.waste_sub")} tone={s.waste_credits ? "bad" : undefined} />
        <Kpi label={t("kpi.production_time")} value={dur(tm.production_s)} sub={t("unit.union")} />
        <Kpi label={t("unit.claude_services_local")} value={dur(tm.claude_s)} sub={t("ov.ext_local_sub", { ext: dur(tm.external_s), local: dur(tm.local_s) })} />
        <Kpi label={t("time.owner_wait")} value={dur(tm.owner_wait_s)} sub={t("basis.approximate_short")} />
      </div>

      <Section title={t("unit.shots_summary")} hint={t("unit.shots_hint")}>
        <DataTable data={data.shots.filter((x) => x.attempts)} columns={shotCols} columnChooser
          expand={(r) => <ShotExpand unit={code} row={r} />} />
      </Section>

      <div className="grid g3 section">
        <Card title={t("unit.video_by_clip")}><Chart option={charts.clips} height={300} /></Card>
        <Card title={t("sec.time_by_day")}><Chart option={charts.days} height={300} /></Card>
        <Card title={t("ov.time_spent")}><Chart option={charts.donut} height={300} /></Card>
      </div>

      <Section title={t("sec.ops_by_status")}><OpsTable rows={data.ops} /></Section>
      <Section title={t("sec.time_by_day")}><DaysTable rows={data.days} /></Section>
      <Section title={t("unit.longest")}><DataTable data={data.top} columns={topCols} dense /></Section>
      {data.budgets.length > 0 && <Section title={t("bud.title")}><BudgetsTable rows={data.budgets} /></Section>}
      {data.compare.length > 0 && <Section title={t("unit.model_feature")} hint={t("unit.model_feature_hint")}><CompareTable rows={data.compare} /></Section>}
    </>
  );
}

function ShotExpand({ unit, row }: { unit: string; row: ShotRow }) {
  return (
    <div style={{ display: "flex", gap: 16, flexWrap: "wrap", alignItems: "flex-start" }}>
      {row.final.length ? row.final.map((f) => (
        <div key={f}><Media path={f} /><div className="why">{f.split("/").pop()}</div></div>
      )) : <span className="zero">{t("unit.nothing_in_edit")}</span>}
      <div className="why" style={{ maxWidth: 420 }}>
        {row.description}<br />
        {t("unit.shot_line", { status: row.status ?? DASH, n: row.attempts, credits: num(row.credits), usd: usd(row.usd) })}<br />
        <Link to={`/unit/${unit}/shot/${row.code}`}>{t("unit.all_attempts", { code: row.code })}</Link>
      </div>
    </div>
  );
}
