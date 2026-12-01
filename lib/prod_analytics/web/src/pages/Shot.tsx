import { Link, useParams } from "react-router-dom";
import { Attempt, ShotView, useApi } from "../api";
import { Col, DataTable, sum } from "../components/DataTable";
import { BasisTag, Card, Kpi, Loading, Media, PageHead, Pill, Section } from "../components/ui";
import { DASH, dur, featL, num, opL, provL, resL, stL, usd, utc } from "../format";
import { t } from "../i18n";
import { creditsResource } from "../meta";

export function ShotPage() {
  const { code = "", shot = "" } = useParams();
  const { data, error } = useApi<ShotView>(`/api/unit/${code}/shot/${shot}`);
  if (!data) return <Loading error={error} />;
  const cres = creditsResource();
  const credits = (a: Attempt) => a.charges.find((c) => c.resource === cres)?.amount ?? null;
  const dollars = (a: Attempt) => a.charges.find((c) => c.resource === "usd")?.amount ?? null;
  const a = data.attempts;
  const cr = sum(a, credits), us = sum(a, dollars);
  const accCr = sum(a.filter((x) => x.status === "ACCEPTED"), credits);
  const counts = (s: string) => a.filter((x) => x.status === s).length;

  const cols: Col<Attempt>[] = [
    { header: t("shot.clip"), accessorKey: "clip", cell: (c) => <b>{(c.getValue() as string) ?? DASH}</b>, meta: { foot: () => t("c.total") } },
    { header: t("shot.result"), id: "media", enableSorting: false, cell: (c) => <Media path={c.row.original.output_path} status={c.row.original.status} /> },
    { header: t("tbl.operation"), accessorFn: (r) => opL(r.op_type) },
    { header: t("shot.provider_model"), accessorFn: (r) => `${provL(r.provider)} ${r.model ?? ""}`,
      cell: (c) => <>{provL(c.row.original.provider)}<div className="why">{c.row.original.model ?? ""}</div></> },
    { header: "№", accessorKey: "attempt_no", meta: { num: true } },
    { header: t("shot.status_reason"), accessorKey: "status", cell: (c) => (
      <><Pill status={c.row.original.status} />{c.row.original.rejection_reason && <div className="why">{c.row.original.rejection_reason}</div>}</>
    ), meta: { wrap: true } },
    { header: resL(cres), id: "cr", accessorFn: credits, cell: (c) => {
      const ch = c.row.original.charges.find((x) => x.resource === cres);
      return ch ? <>{num(ch.amount)}<BasisTag basis={ch.basis} /></> : DASH;
    }, meta: { num: true, foot: (r) => num(sum(r, credits)) } },
    { header: "USD", id: "usd", accessorFn: dollars, cell: (c) => {
      const ch = c.row.original.charges.find((x) => x.resource === "usd");
      return ch && ch.amount ? <>{usd(ch.amount)}<BasisTag basis={ch.basis} /></> : DASH;
    }, meta: { num: true, foot: (r) => usd(sum(r, dollars)) } },
    { header: t("unit.duration"), accessorKey: "duration_s", cell: (c) => <>{dur(c.getValue() as number)}<BasisTag basis={c.row.original.duration_basis} /></>,
      meta: { num: true, foot: (r) => dur(sum(r, (x) => x.duration_s)) } },
    { header: t("shot.requested_received"), accessorKey: "output_duration_s", cell: (c) => (
      <>{c.row.original.requested_duration_s ?? DASH} → {c.row.original.output_duration_s ?? DASH} {t("u.s")}<div className="why">{c.row.original.output_resolution ?? ""}</div></>
    ), meta: { num: true } },
    { header: t("shot.finished_utc"), accessorKey: "finished_at", cell: (c) => <>{utc(c.getValue() as string)}{c.row.original.historical ? <div className="why">{t("shot.history")}</div> : null}</> },
  ];

  return (
    <>
      <PageHead title={t("shot.title", { code, shot })} crumb={<><Link to="/">{t("nav.overview")}</Link> / <Link to={`/unit/${code}`}>{code}</Link> / {t("shot.crumb")}</>}
        meta={t("shot.meta", { scene: data.shot.scene ?? DASH, desc: data.shot.description ?? "" })} />
      <div className="grid g4">
        <Kpi label={t("shot.credits_per_shot", { res: resL(cres) })} value={num(cr)} sub={t("shot.on_accepted", { n: num(accCr) })} />
        <Kpi label={t("shot.usd_per_shot")} value={usd(us)} sub={t("shot.usd_note")} />
        <Kpi label={t("tbl.attempts")} value={num(a.length)} sub={["ACCEPTED", "REJECTED", "SUPERSEDED", "FAILED"].filter(counts).map((s) => `${stL(s)} ${counts(s)}`).join(" · ")} />
        <Kpi label={t("tbl.op_time")} value={dur(sum(a, (x) => x.duration_s))} sub={t("shot.sum_attempts")} />
      </div>
      {data.final.length > 0 && (
        <Section title={t("unit.in_edit")}>
          <div className="final-grid">{data.final.map((f) => <Card key={f}><Media path={f} size="lg" /><div className="why">{f.split("/").pop()}</div></Card>)}</div>
        </Section>
      )}
      <Section title={t("shot.all_attempts")} hint={t("shot.play_hint")}>
        <DataTable data={a} columns={cols} columnChooser search pageSize={50} />
      </Section>
      <Section title={t("shot.features")} hint={t("shot.features_hint")}>
        <DataTable data={data.features} dense columns={[
          { header: t("shot.clip"), accessorFn: (r) => r.clip || t("shot.shot_word") },
          { header: t("shot.feature"), accessorFn: (r) => featL(r.name) },
          { header: t("tbl.value"), accessorFn: (r) => r.value ?? DASH },
        ]} />
      </Section>
    </>
  );
}
