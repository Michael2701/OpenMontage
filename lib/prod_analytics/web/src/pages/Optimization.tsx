import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import type { EChartsOption } from "echarts";
import { Meta, useApi } from "../api";
import { Col, DataTable, sum } from "../components/DataTable";
import { Card, Chart, Kpi, Loading, PageHead, Pill, Section, Tag } from "../components/ui";
import { COLORS, DASH, dur, num, opL, pct, provL, resL, usd, utc } from "../format";
import { t, tOr } from "../i18n";
import { creditsResource } from "../meta";

type B = { op_type: string; provider: string; n: number; acc_outputs: number; attempts_per_accepted: number | null; rejection_rate: number | null;
  retries: number; credits: number | null; usd: number | null; secs: number | null; waste_credits: number | null; waste_secs: number | null; enough_data: boolean };
type Rej = { op_type: string; failure_kind: string | null; rejection_reason: string; clip: string | null; status: string; credits: number | null; usd: number | null;
  remedies: { code: string; action: string; action_kind: string; outcome: string }[] };
type Rem = { natural_key: string; problem: string; action: string; action_kind: string; outcome: string; cost_note: string | null; knowledge_code: string | null;
  problem_attempts: Ev[]; result_attempts: Ev[] };
type RS = { action_kind: string; solved: number; partly: number; failed: number; pending: number; success_rate: number | null; n: number };
const actionL = (k: string) => tOr("opt.act.", k);
// remedy outcome -> status class of its pill
const OUTC_CLASS: Record<string, string> = { solved: "ACCEPTED", partly: "SUPERSEDED", failed: "REJECTED", pending: "COMPLETED" };
const outcL = (k: string) => tOr("opt.outc.", k);
type Trend = { unit: string; kind: string; final_minutes: number | null; credits: number | null; usd: number | null; credits_per_finished_minute: number | null;
  attempts_per_accepted_clip: number | null; first_attempt_rate: number | null; production_hours: number; lipsync_rejection_rate: number | null; waste_credits: number | null };
type Exp = { id: number; code: string; title: string; problem: string; stage: string; hypothesis: string; proposed_change: string; test_scope: string;
  status: string; outcome: string | null; quality_eval: string | null; cost_delta: string | null; time_delta: string | null; approved_statement: string | null; updated_at: string };
type Ev = { kind: string; key?: string; path?: string; selector?: string; status?: string; clip?: string; unit?: string; shot?: string };
type K = { code: string; category: string; stage: string; title: string; body: string; confidence: string; evidence: Ev[] };
type Rep = { id: number; created_at: string; scope: string; path: string; interpreted_by: string | null };
type Cfg = { component: string; version: string; effective_from: string; effective_to: string | null; source: string; content_json: string };
interface Opt { bottlenecks: B[]; first_attempt: { clips: number; first_attempt_accepted: number; rate: number | null }; rework_seconds: number;
  rejections: Rej[]; trends: Trend[]; remediations: Rem[]; remedy_stats: RS[]; experiments: Exp[]; knowledge: K[]; configs: Cfg[]; reports: Rep[] }

export function OptimizationPage() {
  const meta = useApi<Meta>("/api/meta", 60000);
  const [unit, setUnit] = useState("");
  const { data, error, reload } = useApi<Opt>(`/api/optimization${unit ? `?units=${unit}` : ""}`);
  const [report, setReport] = useState<{ markdown: string; scope: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const cres = creditsResource();
  const chart = useMemo((): EChartsOption | null => {
    if (!data) return null;
    const b = data.bottlenecks.filter((x) => x.n);
    return {
      xAxis: { type: "value", name: t("u.h_short") }, yAxis: { type: "category", data: b.map((x) => opL(x.op_type)), inverse: true },
      tooltip: { trigger: "axis", valueFormatter: (v: any) => dur(Number(v) * 3600) },
      series: [
        { name: t("opt.time_accepted"), type: "bar", stack: "t", data: b.map((x) => Math.max(0, ((x.secs ?? 0) - (x.waste_secs ?? 0)) / 3600)), itemStyle: { color: COLORS.accent } },
        { name: t("opt.time_waste"), type: "bar", stack: "t", data: b.map((x) => (x.waste_secs ?? 0) / 3600), itemStyle: { color: "#ef4444" } },
      ],
    };
  }, [data]);
  if (!data || !chart) return <Loading error={error} />;
  const units = (meta.data?.units ?? []).filter((u) => u.kind !== "library" && u.attempts);

  const makeReport = async () => {
    const us = unit || units.map((u) => u.code).join(",");
    if (!us) return;
    setBusy(true);
    await fetch(`/api/report?units=${us}`, { method: "POST" });
    setBusy(false);
    reload();
  };
  const openReport = async (id: number) => setReport(await (await fetch(`/api/report/${id}`)).json());

  const bCols: Col<B>[] = [
    { header: t("opt.stage"), accessorFn: (r) => opL(r.op_type), cell: (c) => <b>{c.getValue() as string}</b>, meta: { foot: () => t("c.total") } },
    { header: t("tbl.provider"), accessorFn: (r) => provL(r.provider) },
    { header: t("tbl.attempts"), accessorKey: "n", meta: { num: true, foot: (r) => num(sum(r, (x) => x.n)) } },
    { header: t("opt.accepted_results"), accessorKey: "acc_outputs", meta: { num: true, foot: (r) => num(sum(r, (x) => x.acc_outputs)) } },
    { header: t("opt.retries"), accessorKey: "retries", meta: { num: true, foot: (r) => num(sum(r, (x) => x.retries)) } },
    { header: t("opt.attempts_per_result"), accessorKey: "attempts_per_accepted", cell: (c) => num(c.getValue() as number, 2), meta: { num: true } },
    { header: t("opt.rejection_rate"), accessorKey: "rejection_rate", cell: (c) => pct(c.getValue() as number), meta: { num: true } },
    { header: resL(cres), accessorKey: "credits", cell: (c) => num(c.getValue() as number), meta: { num: true, foot: (r) => num(sum(r, (x) => x.credits)) } },
    { header: "USD", accessorKey: "usd", cell: (c) => usd(c.getValue() as number), meta: { num: true, foot: (r) => usd(sum(r, (x) => x.usd)) } },
    { header: t("opt.time"), accessorKey: "secs", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.secs)) } },
    { header: t("tbl.waste_cr"), accessorKey: "waste_credits", cell: (c) => (c.getValue() ? <span className="bad-n">{num(c.getValue() as number)}</span> : DASH), meta: { num: true, foot: (r) => num(sum(r, (x) => x.waste_credits)) } },
    { header: t("opt.data"), accessorKey: "enough_data", cell: (c) => (c.getValue() ? <Tag tone="b-actual">{t("opt.enough")}</Tag> : <Tag>{t("opt.little")}</Tag>) },
  ];
  const rCols: Col<Rej>[] = [
    { header: t("opt.stage"), accessorFn: (r) => opL(r.op_type), meta: { foot: () => t("c.total") } },
    { header: t("shot.clip"), accessorKey: "clip" },
    { header: t("att.status"), accessorKey: "status", cell: (c) => <Pill status={c.getValue() as string} /> },
    { header: t("opt.kind"), accessorFn: (r) => (r.failure_kind ? tOr("opt.fk.", r.failure_kind) : DASH) },
    { header: t("att.reason"), accessorKey: "rejection_reason", cell: (c) => <div className="why" style={{ color: "inherit" }}>{c.getValue() as string}</div>, meta: { wrap: true } },
    { header: t("opt.how_resolved"), id: "rem", accessorFn: (r) => r.remedies.map((x) => x.code).join(" "), cell: (c) => c.row.original.remedies.length
      ? <div>{c.row.original.remedies.map((x) => <div key={x.code} className="why" style={{ color: "inherit" }}><b>{x.code}</b> {actionL(x.action_kind)}: {x.action} <span className={`pill p-${OUTC_CLASS[x.outcome]}`}>{outcL(x.outcome)}</span></div>)}</div>
      : <span className="zero">{t("opt.not_recorded")}</span>, meta: { wrap: true } },
    { header: resL(cres), accessorKey: "credits", cell: (c) => num(c.getValue() as number), meta: { num: true, foot: (r) => num(sum(r, (x) => x.credits)) } },
    { header: "USD", accessorKey: "usd", cell: (c) => usd(c.getValue() as number), meta: { num: true, foot: (r) => usd(sum(r, (x) => x.usd)) } },
  ];
  const rsCols: Col<RS>[] = [
    { header: t("opt.action"), accessorFn: (r) => actionL(r.action_kind), cell: (c) => <b>{c.getValue() as string}</b>, meta: { foot: () => t("c.total") } },
    { header: t("opt.cases"), accessorKey: "n", meta: { num: true, foot: (r) => num(sum(r, (x) => x.n)) } },
    { header: t("opt.outc.solved"), accessorKey: "solved", meta: { num: true, foot: (r) => num(sum(r, (x) => x.solved)) } },
    { header: t("opt.outc.partly"), accessorKey: "partly", meta: { num: true, foot: (r) => num(sum(r, (x) => x.partly)) } },
    { header: t("opt.outc.failed"), accessorKey: "failed", cell: (c) => (c.getValue() ? <span className="bad-n">{c.getValue() as number}</span> : <span className="zero">0</span>), meta: { num: true, foot: (r) => num(sum(r, (x) => x.failed)) } },
    { header: t("opt.outc.pending"), accessorKey: "pending", meta: { num: true } },
    { header: t("opt.success_rate"), accessorKey: "success_rate", cell: (c) => <>{pct(c.getValue() as number)}{c.row.original.n < 3 && <Tag>{t("opt.little_data")}</Tag>}</>, meta: { num: true } },
  ];
  const evLink = (e: Ev) => {
    if (e.kind === "attempt") return e.unit && e.shot
      ? <Link key={e.key} to={`/unit/${e.unit}/shot/${e.shot}`}><Tag>{e.clip ?? e.shot} · {e.status}</Tag></Link>
      : <Tag key={e.key}>{e.key?.slice(0, 24)}</Tag>;
    if (e.kind === "file") return <Tag key={e.path}>{e.path?.split("/").pop()}</Tag>;
    return <Tag key={e.selector} tone="b-estimated">{t("opt.not_found", { sel: e.selector ?? "" })}</Tag>;
  };
  const remCols: Col<Rem>[] = [
    { header: "ID", accessorKey: "natural_key", cell: (c) => <b>{c.getValue() as string}</b> },
    { header: t("opt.problem"), accessorKey: "problem", cell: (c) => <><div className="why" style={{ color: "inherit" }}>{c.getValue() as string}</div><div style={{ marginTop: 4 }}>{c.row.original.problem_attempts.map(evLink)}</div></>, meta: { wrap: true } },
    { header: t("opt.what_done"), accessorKey: "action", cell: (c) => <><Tag>{actionL(c.row.original.action_kind)}</Tag><div className="why" style={{ color: "inherit" }}>{c.getValue() as string}</div></>, meta: { wrap: true } },
    { header: t("opt.result"), id: "res", cell: (c) => <div>{c.row.original.result_attempts.map(evLink)}</div> },
    { header: t("opt.verdict"), accessorKey: "outcome", cell: (c) => <span className={`pill p-${OUTC_CLASS[c.getValue() as string]}`}>{outcL(c.getValue() as string)}</span> },
    { header: t("opt.cost"), accessorKey: "cost_note", cell: (c) => <div className="why">{(c.getValue() as string) ?? DASH}</div>, meta: { wrap: true } },
    { header: t("opt.lesson"), accessorKey: "knowledge_code", cell: (c) => (c.getValue() as string) ?? DASH },
  ];
  const tCols: Col<Trend>[] = [
    { header: t("tbl.unit"), accessorKey: "unit", cell: (c) => <Link to={`/unit/${c.getValue()}`}><b>{c.getValue() as string}</b></Link> },
    { header: t("opt.finished_min"), accessorKey: "final_minutes", cell: (c) => num(c.getValue() as number, 1), meta: { num: true } },
    { header: t("opt.credits_per_min", { res: resL(cres) }), accessorKey: "credits_per_finished_minute", cell: (c) => num(c.getValue() as number), meta: { num: true } },
    { header: t("tbl.attempts_per_clip"), accessorKey: "attempts_per_accepted_clip", cell: (c) => num(c.getValue() as number, 2), meta: { num: true } },
    { header: t("opt.first_attempt"), accessorKey: "first_attempt_rate", cell: (c) => pct(c.getValue() as number), meta: { num: true } },
    { header: t("opt.production_hours"), accessorKey: "production_hours", cell: (c) => num(c.getValue() as number, 1), meta: { num: true } },
    { header: t("opt.lipsync_rejections"), accessorKey: "lipsync_rejection_rate", cell: (c) => pct(c.getValue() as number), meta: { num: true } },
    { header: t("tbl.waste_cr"), accessorKey: "waste_credits", cell: (c) => num(c.getValue() as number), meta: { num: true } },
  ];
  const eCols: Col<Exp>[] = [
    { header: "ID", accessorKey: "code", cell: (c) => <b>{c.getValue() as string}</b> },
    { header: t("opt.experiment"), accessorKey: "title", cell: (c) => <><b>{c.getValue() as string}</b><div className="why">{c.row.original.problem}</div></>, meta: { wrap: true } },
    { header: t("opt.stage"), accessorFn: (r) => opL(r.stage) },
    { header: t("att.status"), accessorKey: "status", cell: (c) => <Tag>{tOr("opt.exp.", c.getValue() as string)}</Tag> },
    { header: t("opt.verdict"), accessorKey: "outcome", cell: (c) => (c.getValue() ? tOr("opt.out.", c.getValue() as string) : DASH) },
    { header: t("opt.cost_delta"), accessorKey: "cost_delta", cell: (c) => (c.getValue() as string) ?? DASH },
    { header: t("opt.time_delta"), accessorKey: "time_delta", cell: (c) => (c.getValue() as string) ?? DASH },
    { header: t("opt.updated"), accessorKey: "updated_at", cell: (c) => utc(c.getValue() as string) },
  ];
  const fa = data.first_attempt;
  const waste = sum(data.bottlenecks, (b) => b.waste_credits);
  const top = data.bottlenecks.filter((b) => b.credits || b.usd || b.secs)[0];

  return (
    <>
      <PageHead title={t("opt.title")} crumb={<><Link to="/">{t("nav.overview")}</Link> / {t("opt.crumb")}</>}
        meta={t("opt.meta")}>
        <select className="search" style={{ minWidth: 0 }} value={unit} onChange={(e) => setUnit(e.target.value)}>
          <option value="">{t("att.all_units")}</option>{units.map((u) => <option key={u.code}>{u.code}</option>)}
        </select>
        <button className="btn" onClick={makeReport} disabled={busy}>{busy ? t("opt.generating") : t("opt.make_report")}</button>
      </PageHead>

      <div className="grid g4">
        <Kpi label={t("opt.video_first_try")} value={pct(fa.rate)} sub={t("opt.of_clips", { a: fa.first_attempt_accepted, n: fa.clips })} />
        <Kpi label={t("opt.rework_time")} value={dur(data.rework_seconds)} sub={t("opt.rework_note")} />
        <Kpi label={t("kpi.waste")} value={`${num(waste)} ${t("u.cr")}`} sub={t("opt.waste_note")} tone={waste ? "bad" : undefined} />
        <Kpi label={t("opt.top_bottleneck")} value={top ? opL(top.op_type) : DASH} sub={top ? `${num(top.credits)} ${t("u.cr")} · ${usd(top.usd)} · ${dur(top.secs)}` : ""} />
      </div>

      {data.trends.length < 2 && (
        <div className="callout section">{t("opt.baseline_a")} <b>{t("opt.baseline_b")}</b> {t("opt.baseline_c")}</div>
      )}

      <div className="grid g21 section">
        <Section title={t("opt.bottlenecks")} hint={t("opt.bottlenecks_hint")}><DataTable data={data.bottlenecks} columns={bCols} /></Section>
        <Card title={t("opt.time_by_stage")} hint={t("ov.on_accepted_and_waste")}><Chart option={chart} height={320} /></Card>
      </div>

      <Section title={t("opt.trends")}><DataTable data={data.trends} columns={tCols} /></Section>
      <Section title={t("opt.rejections")}><DataTable data={data.rejections} columns={rCols} search pageSize={25} /></Section>

      <Section title={t("opt.what_works")} hint={t("opt.what_works_hint")}>
        <DataTable data={data.remedy_stats} columns={rsCols} />
      </Section>
      <Section title={t("opt.history")} hint={t("opt.history_hint")}>
        <DataTable data={data.remediations} columns={remCols} search pageSize={25} />
      </Section>

      <Section title={t("opt.experiments")} hint={t("opt.experiments_hint")}>
        <DataTable data={data.experiments} columns={eCols} empty={t("opt.no_experiments")} />
      </Section>

      <Section title={t("opt.knowledge")} hint={t("opt.knowledge_hint")}>
        <div className="grid g2">
          {data.knowledge.map((k) => (
            <Card key={k.code}>
              <div style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 6 }}>
                <b>{k.code}</b><Tag>{tOr("opt.cat.", k.category)}</Tag><Tag tone={k.confidence === "observed_once" ? "b-estimated" : "b-actual"}>{tOr("opt.conf.", k.confidence)}</Tag>
              </div>
              <h3 style={{ margin: "0 0 6px" }}>{k.title}</h3>
              <div className="why" style={{ color: "inherit", maxWidth: "none" }}>{k.body}</div>
              <div style={{ marginTop: 8, display: "flex", flexWrap: "wrap", gap: 4 }}>{k.evidence.map(evLink)}</div>
            </Card>
          ))}
        </div>
      </Section>

      <Section title={t("opt.configs")} hint={t("opt.configs_hint")}>
        <DataTable data={data.configs} dense columns={[
          { header: t("opt.component"), accessorKey: "component", cell: (c) => <b>{c.getValue() as string}</b> },
          { header: t("opt.version"), accessorKey: "version" },
          { header: t("opt.from"), accessorKey: "effective_from" },
          { header: t("opt.source"), accessorKey: "source", cell: (c) => <code>{c.getValue() as string}</code> },
          { header: t("opt.content"), accessorKey: "content_json", cell: (c) => <div className="why">{c.getValue() as string}</div>, meta: { wrap: true } },
        ]} />
      </Section>

      <Section title={t("opt.reports")} hint={t("opt.reports_hint")}>
        <DataTable data={data.reports} dense empty={t("opt.no_reports")} columns={[
          { header: t("opt.created_utc"), accessorKey: "created_at", cell: (c) => utc(c.getValue() as string) },
          { header: t("opt.scope"), accessorKey: "scope" },
          { header: t("opt.interpretation"), accessorKey: "interpreted_by", cell: (c) => (c.getValue() ? t("opt.interp_yes") : t("opt.interp_no")) },
          { header: "", id: "open", cell: (c) => <button className="btn ghost" onClick={() => openReport(c.row.original.id)}>{t("opt.open")}</button> },
        ]} />
        {report && <Card className="section"><h3>{t("opt.report_title", { scope: report.scope })}</h3><pre className="report">{report.markdown}</pre></Card>}
      </Section>
    </>
  );
}
