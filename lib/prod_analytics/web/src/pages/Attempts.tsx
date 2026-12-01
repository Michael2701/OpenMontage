import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { LogRow, useApi } from "../api";
import { Col, DataTable, sum } from "../components/DataTable";
import { BasisTag, Loading, PageHead, Pill } from "../components/ui";
import { DASH, dur, num, opL, provL, resL, stL, usd, utc } from "../format";
import { t } from "../i18n";
import { creditsResource } from "../meta";

export function AttemptsPage() {
  const { data, error } = useApi<LogRow[]>("/api/attempts?limit=5000");
  const [unit, setUnit] = useState(""), [op, setOp] = useState(""), [st, setSt] = useState(""), [hideLib, setHideLib] = useState(true);
  const rows = useMemo(() => (data ?? []).filter((r) =>
    (!unit || r.unit === unit) && (!op || r.op_type === op) && (!st || r.status === st) && (!hideLib || r.unit !== "library")), [data, unit, op, st, hideLib]);
  if (!data) return <Loading error={error} />;
  const uniq = (f: (r: LogRow) => string | null) => [...new Set(data.map(f).filter(Boolean) as string[])].sort();

  const cols: Col<LogRow>[] = [
    { header: t("shot.finished_utc"), id: "t", accessorFn: (r) => r.finished_at ?? r.started_at, cell: (c) => utc(c.getValue() as string), meta: { foot: () => t("att.total_filtered") } },
    { header: t("tbl.unit"), accessorKey: "unit", cell: (c) => c.getValue() ? <Link to={`/unit/${c.getValue()}`}>{c.getValue() as string}</Link> : DASH },
    { header: t("shot.clip"), id: "clip", accessorFn: (r) => r.clip ?? r.shot, cell: (c) => {
      const r = c.row.original;
      return r.shot ? <Link to={`/unit/${r.unit}/shot/${r.shot}`}>{r.clip ?? r.shot}</Link> : DASH;
    } },
    { header: t("tbl.operation"), accessorFn: (r) => opL(r.op_type) },
    { header: t("tbl.provider"), accessorFn: (r) => provL(r.provider) },
    { header: t("att.status"), accessorKey: "status", cell: (c) => <Pill status={c.getValue() as string} /> },
    { header: t("att.reason"), accessorKey: "rejection_reason", cell: (c) => <div className="why">{(c.getValue() as string) ?? ""}</div>, meta: { wrap: true } },
    { header: resL(creditsResource()), accessorKey: "credits", cell: (c) => (c.getValue() !== null ? num(c.getValue() as number) : DASH), meta: { num: true, foot: (r) => num(sum(r, (x) => x.credits)) } },
    { header: "USD", accessorKey: "usd", cell: (c) => (c.getValue() ? <>{usd(c.getValue() as number)}<BasisTag basis={c.row.original.usd_basis} /></> : DASH), meta: { num: true, foot: (r) => usd(sum(r, (x) => x.usd)) } },
    { header: t("unit.duration"), accessorKey: "duration_s", cell: (c) => dur(c.getValue() as number), meta: { num: true, foot: (r) => dur(sum(r, (x) => x.duration_s)) } },
  ];
  const toolbar = (
    <>
      <select className="search" style={{ minWidth: 0 }} value={unit} onChange={(e) => setUnit(e.target.value)}>
        <option value="">{t("att.all_units")}</option>{uniq((r) => r.unit).map((u) => <option key={u}>{u}</option>)}
      </select>
      <select className="search" style={{ minWidth: 0 }} value={op} onChange={(e) => setOp(e.target.value)}>
        <option value="">{t("att.all_ops")}</option>{uniq((r) => r.op_type).map((o) => <option key={o} value={o}>{opL(o)}</option>)}
      </select>
      <select className="search" style={{ minWidth: 0 }} value={st} onChange={(e) => setSt(e.target.value)}>
        <option value="">{t("att.all_statuses")}</option>{uniq((r) => r.status).map((s) => <option key={s} value={s}>{stL(s)}</option>)}
      </select>
      <label className="dt-count" style={{ display: "flex", gap: 6, alignItems: "center" }}>
        <input type="checkbox" checked={hideLib} onChange={(e) => setHideLib(e.target.checked)} /> {t("att.hide_library")}
      </label>
    </>
  );
  return (
    <>
      <PageHead title={t("att.title")} crumb={<><Link to="/">{t("nav.overview")}</Link> / {t("att.crumb")}</>}
        meta={t("att.meta", { n: num(data.length) })} />
      <DataTable data={rows} columns={cols} search pageSize={50} toolbar={toolbar} initialSort={[{ id: "t", desc: true }]} />
    </>
  );
}
