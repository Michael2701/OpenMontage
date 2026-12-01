import { Link } from "react-router-dom";
import type { EChartsOption } from "echarts";
import { Budget, CompareRow, DayRow, OpRow, UnitRow } from "../api";
import { Col, DataTable, sum } from "../components/DataTable";
import { Tag } from "../components/ui";
import { COLORS, DASH, ST_COLOR, dur, featL, hours, kindL, num, opL, pct, provL, resL, stL, usd } from "../format";
import { t } from "../i18n";
import { creditsResource } from "../meta";

const N = (x: number | null | undefined, d = 0) => (x ? num(x, d) : x === 0 ? <span className="zero">0</span> : DASH);
const total = () => t("c.total");

export function UnitsTable({ rows }: { rows: UnitRow[] }) {
  const cols: Col<UnitRow>[] = [
    { header: t("tbl.unit"), accessorKey: "code", cell: (c) => <Link to={`/unit/${c.getValue()}`}><b>{c.getValue() as string}</b></Link>, meta: { foot: () => total() } },
    { header: t("tbl.type"), accessorFn: (r) => kindL(r.kind) },
    { header: resL(creditsResource()), accessorKey: "credits", cell: (c) => N(c.getValue() as number), meta: { num: true, foot: (r) => num(sum(r, (x) => x.credits)) } },
    { header: "USD", accessorKey: "usd", cell: (c) => <>{usd(c.getValue() as number)}{c.row.original.usd_est && <Tag tone="b-estimated">{t("basis.estimated_short")}</Tag>}</>, meta: { num: true, foot: (r) => usd(sum(r, (x) => x.usd)) } },
    { header: t("tbl.attempts"), accessorKey: "attempts", cell: (c) => N(c.getValue() as number), meta: { num: true, foot: (r) => num(sum(r, (x) => x.attempts)) } },
    { header: t("tbl.outcome"), id: "outcome", accessorFn: (r) => r.accepted / Math.max(r.attempts, 1), cell: (c) => <Outcome r={c.row.original} />, enableSorting: true },
    { header: t("st.ACCEPTED"), accessorKey: "accepted", cell: (c) => N(c.getValue() as number), meta: { num: true, foot: (r) => num(sum(r, (x) => x.accepted)) } },
    { header: t("tbl.rejected_failed_short"), accessorKey: "rejected", cell: (c) => N(c.getValue() as number), meta: { num: true, foot: (r) => num(sum(r, (x) => x.rejected)) } },
    { header: t("tbl.waste_cr"), accessorKey: "waste_credits", cell: (c) => c.getValue() ? <span className="bad-n">{num(c.getValue() as number)}</span> : DASH, meta: { num: true, foot: (r) => num(sum(r, (x) => x.waste_credits)) } },
    { header: t("tbl.production"), accessorKey: "production_s", cell: (c) => <b>{dur(c.getValue() as number)}</b>, meta: { num: true, foot: (r) => dur(sum(r, (x) => x.production_s)) } },
    { header: t("time.claude"), accessorKey: "claude_s", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.claude_s)) } },
    { header: t("tbl.services"), accessorKey: "external_s", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.external_s)) } },
    { header: t("tbl.local"), accessorKey: "local_s", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.local_s)) } },
    { header: t("time.owner_wait"), accessorKey: "owner_wait_s", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.owner_wait_s)) } },
  ];
  return <DataTable data={rows} columns={cols} columnChooser />;
}

function Outcome({ r }: { r: UnitRow }) {
  const tot = Math.max(r.attempts, 1);
  const parts: [number, string, string][] = [
    [r.accepted, ST_COLOR.ACCEPTED, t("st.ACCEPTED")], [r.superseded, ST_COLOR.SUPERSEDED, t("st.SUPERSEDED")],
    [r.rejected, ST_COLOR.REJECTED, t("st.rejected_failed")], [r.undecided, ST_COLOR.COMPLETED, t("st.COMPLETED")],
  ];
  return (
    <div className="mini-bar" title={parts.map((p) => `${p[2]}: ${p[0]}`).join(" · ")}>
      {parts.map(([v, c, l]) => v ? <i key={l} style={{ width: `${(v / tot) * 100}%`, background: c }} /> : null)}
    </div>
  );
}

const STS = ["ACCEPTED", "SUPERSEDED", "REJECTED", "FAILED", "COMPLETED"] as const;

export function OpsTable({ rows }: { rows: OpRow[] }) {
  const decided = (r: OpRow) => (r.total as number) - (r.COMPLETED as number);
  const cols: Col<OpRow>[] = [
    { header: t("tbl.operation"), accessorFn: (r) => opL(r.op), cell: (c) => <b>{c.getValue() as string}</b>, meta: { foot: () => total() } },
    { header: t("tbl.provider"), accessorFn: (r) => provL(r.provider) },
    { header: t("tbl.all"), accessorKey: "total", meta: { num: true, foot: (r) => num(sum(r, (x) => x.total as number)) } },
    ...STS.map((s): Col<OpRow> => ({ header: stL(s), accessorKey: s, cell: (c) => N(c.getValue() as number),
      meta: { num: true, foot: (r) => num(sum(r, (x) => x[s] as number)) } })),
    { header: t("tbl.accept_rate"), id: "rate", accessorFn: (r) => (decided(r) ? ((r.ACCEPTED as number) + (r.SUPERSEDED as number)) / decided(r) : null),
      cell: (c) => pct(c.getValue() as number), meta: { num: true, foot: (r) => {
        const d = sum(r, (x) => decided(x)); return d ? pct(sum(r, (x) => (x.ACCEPTED as number) + (x.SUPERSEDED as number)) / d) : DASH; } } },
    { header: t("tbl.op_time"), accessorKey: "seconds", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.seconds as number)) } },
  ];
  return <DataTable data={rows} columns={cols} initialSort={[{ id: "total", desc: true }]} />;
}

export function DaysTable({ rows }: { rows: DayRow[] }) {
  const cols: Col<DayRow>[] = [
    { header: t("tbl.day_utc"), accessorKey: "day", cell: (c) => <b>{c.getValue() as string}</b>, meta: { foot: () => total() } },
    { header: t("tbl.production"), accessorKey: "production_s", cell: (c) => <b>{dur(c.getValue() as number)}</b>, meta: { num: true, foot: (r) => dur(sum(r, (x) => x.production_s)) } },
    { header: t("time.claude"), accessorKey: "claude_s", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.claude_s)) } },
    { header: t("time.external"), accessorKey: "external_s", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.external_s)) } },
    { header: t("time.local"), accessorKey: "local_s", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.local_s)) } },
    { header: t("time.owner_wait"), accessorKey: "owner_wait_s", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.owner_wait_s)) } },
  ];
  return <DataTable data={rows} columns={cols} initialSort={[{ id: "day", desc: false }]} dense />;
}

export function CompareTable({ rows }: { rows: CompareRow[] }) {
  const cols: Col<CompareRow>[] = [
    { header: t("tbl.feature"), accessorFn: (r) => featL(r.feature), cell: (c) => <b>{c.getValue() as string}</b> },
    { header: t("tbl.value"), accessorFn: (r) => r.value ?? DASH },
    { header: t("tbl.model"), accessorFn: (r) => r.model ?? DASH },
    { header: t("tbl.attempts"), accessorKey: "attempts", meta: { num: true } },
    { header: t("st.ACCEPTED"), accessorKey: "accepted", meta: { num: true } },
    { header: t("st.REJECTED"), accessorKey: "rejected", cell: (c) => N(c.getValue() as number), meta: { num: true } },
    { header: t("tbl.failures"), accessorKey: "failed", cell: (c) => N(c.getValue() as number), meta: { num: true } },
    { header: t("tbl.attempts_per_clip"), accessorKey: "attempts_per_accepted", cell: (c) => c.getValue() ? <b>{num(c.getValue() as number, 2)}</b> : DASH, meta: { num: true } },
    { header: resL(creditsResource()), accessorKey: "credits", cell: (c) => N(c.getValue() as number), meta: { num: true } },
    { header: t("tbl.conclusion"), accessorKey: "enough_data", cell: (c) => (c.getValue() ? <Tag tone="b-actual">{t("tbl.enough_data")}</Tag> : <Tag>{t("tbl.little_data")}</Tag>) },
  ];
  return <DataTable data={rows} columns={cols} search />;
}

export function BudgetsTable({ rows }: { rows: Budget[] }) {
  const cols: Col<Budget>[] = [
    { header: t("tbl.unit"), accessorKey: "scope", cell: (c) => <Link to={`/unit/${c.getValue()}`}><b>{c.getValue() as string}</b></Link> },
    { header: t("tbl.resource"), accessorFn: (r) => resL(r.resource) + (r.component ? ` · ${r.component}` : "") },
    { header: t("tbl.spent"), accessorKey: "spent", cell: (c) => fmtRes(c.row.original.resource, c.getValue() as number), meta: { num: true } },
    { header: t("tbl.limit"), accessorKey: "limit", cell: (c) => fmtRes(c.row.original.resource, c.getValue() as number), meta: { num: true } },
    { header: t("tbl.remaining"), accessorKey: "remaining", cell: (c) => <b>{fmtRes(c.row.original.resource, c.getValue() as number)}</b>, meta: { num: true } },
    { header: t("tbl.used"), id: "used", accessorFn: (r) => r.spent / r.limit, cell: (c) => {
      const p = c.getValue() as number;
      return <div style={{ display: "flex", gap: 8, alignItems: "center" }}><div className="prog" style={{ margin: 0, width: 140 }}><i className={p > 1 ? "over" : p > 0.8 ? "hot" : ""} style={{ width: `${Math.min(p, 1) * 100}%` }} /></div>{pct(p)}</div>;
    } },
    { header: t("tbl.owner_approval"), accessorKey: "statement", cell: (c) => <div className="why">«{c.getValue() as string}»</div>, meta: { wrap: true } },
  ];
  return <DataTable data={rows} columns={cols} />;
}

export const fmtRes = (res: string, v: number) => (res === "usd" ? usd(v) : num(v));

// ------------------------------------------------------------------ chart options

export const timeDonut = (claude: number, ext: number, local: number): EChartsOption => ({
  tooltip: { trigger: "item", formatter: (p: any) => `${p.name}: ${dur(p.value * 3600)} (${p.percent}%)` },
  series: [{ type: "pie", radius: ["55%", "80%"], center: ["50%", "45%"], itemStyle: { borderRadius: 6, borderColor: "transparent", borderWidth: 2 },
    label: { show: false },
    data: [
      { name: t("time.claude"), value: hours(claude), itemStyle: { color: COLORS.claude } },
      { name: t("time.external"), value: hours(ext), itemStyle: { color: COLORS.external } },
      { name: t("time.local"), value: hours(local), itemStyle: { color: COLORS.local } },
    ] }],
});

export const daysBars = (rows: DayRow[]): EChartsOption => ({
  xAxis: { type: "category", data: rows.map((d) => d.day) },
  yAxis: { type: "value", name: t("u.h_short") },
  tooltip: { trigger: "axis", valueFormatter: (v: any) => dur(Number(v) * 3600) },
  series: [
    { name: t("time.claude"), type: "bar", stack: "w", data: rows.map((d) => hours(d.claude_s)), itemStyle: { color: COLORS.claude } },
    { name: t("time.external"), type: "bar", stack: "w", data: rows.map((d) => hours(d.external_s)), itemStyle: { color: COLORS.external } },
    { name: t("time.local"), type: "bar", stack: "w", data: rows.map((d) => hours(d.local_s)), itemStyle: { color: COLORS.local, borderRadius: [4, 4, 0, 0] } },
    { name: t("time.owner_wait"), type: "line", smooth: true, data: rows.map((d) => hours(d.owner_wait_s)), itemStyle: { color: "#94a3b8" }, lineStyle: { type: "dashed" } },
  ],
});

export const statusBars = (labels: string[], data: Record<string, number[]>, horizontal = false): EChartsOption => {
  const cat = { type: "category" as const, data: labels };
  const val = { type: "value" as const, minInterval: 1 };
  return {
    xAxis: horizontal ? val : cat, yAxis: horizontal ? { ...cat, inverse: true } : val,
    series: STS.map((s) => ({ name: stL(s), type: "bar", stack: "s", data: data[s], itemStyle: { color: ST_COLOR[s] }, barMaxWidth: 46 })),
  };
};
