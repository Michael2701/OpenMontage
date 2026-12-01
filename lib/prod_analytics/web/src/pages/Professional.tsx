import { ReactNode, useState } from "react";
import { Link } from "react-router-dom";
import { useApi } from "../api";
import { Col, DataTable } from "../components/DataTable";
import { Card, Kpi, Loading, PageHead, Section, Tag } from "../components/ui";
import { DASH, dur, num, pct, utc } from "../format";
import { t, tOr } from "../i18n";

// FilmCrewCodex professional analytics (/api/fcc). Every number comes from recorded production evidence; a block
// with {available:false} shows its reason instead of a number (no invented values).
type Any = Record<string, any>;
type View = Any & { available?: boolean; why?: string; basis?: string; note?: string };

const clsL = (k: string) => tOr("pro.cls.", k);
const outL = (k: string) => tOr("pro.out.", k);

function Unavailable({ v }: { v: View | undefined }) {
  if (!v || v.available !== false) return null;
  return <div className="fcc-note">{t("pro.no_data", { why: v.why ?? "" })}</div>;
}
const Basis = ({ v }: { v: View | undefined }) => (v?.basis ? <div className="fcc-note" style={{ fontSize: 12 }}>{t("pro.basis", { basis: v.basis })}</div> : null);
const Counts = ({ obj, label }: { obj: Record<string, number> | undefined; label?: (k: string) => string }) => (
  <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
    {Object.entries(obj ?? {}).sort((a, b) => b[1] - a[1]).map(([k, n]) => <Tag key={k}>{(label ? label(k) : k).slice(0, 48)}: {n}</Tag>)}
    {Object.keys(obj ?? {}).length === 0 && <span className="fcc-note">{DASH}</span>}
  </div>
);
const txt = (w = false) => ({ meta: { wrap: w } });
const cell = (x: unknown): ReactNode => (x === null || x === undefined || x === "" ? DASH : String(x));
const str = (x: unknown): string => (x === null || x === undefined || x === "" ? DASH : String(x));

export function ProfessionalPage() {
  const [project, setProject] = useState<string>("");
  const q = project ? `?project=${project}` : "";
  const { data, error } = useApi<Record<string, View>>(`/api/fcc${q}`, 60000);
  const retro = useApi<Any>(`/api/fcc/retrospective${q}`, 120000);
  if (!data) return <Loading error={error} />;
  const o = data.overview, sk = data.skills, ro = data.routing, de = data.defects, co = data.corrections,
    rv = data.reviews, ga = data.gates, au = data.autonomy, tk = data.tokens, ec = data.economics, ve = data.versions,
    wf = data.workflows, dc = data.decisions;
  const projects: Any[] = o.projects ?? [];
  const bp = de.detected_before_paid;

  const skillCols: Col<Any>[] = [
    { header: t("pro.skill"), accessorKey: "skill" }, { header: t("tbl.type"), accessorKey: "kind", cell: (c) => cell(c.getValue()) },
    { header: t("pro.invocations"), accessorKey: "invocations", meta: { num: true } },
    { header: t("pro.explicit"), accessorKey: "explicit", meta: { num: true } },
    { header: t("pro.sessions"), accessorKey: "sessions", meta: { num: true } },
    { header: t("pro.repeated"), accessorKey: "repeated_in_session", meta: { num: true } },
    { header: t("pro.versions_sha"), id: "v", accessorFn: (r) => (r.versions ?? []).join(", ") },
  ];
  const routeCols: Col<Any>[] = [
    { header: t("unit.start_utc"), accessorKey: "ts", cell: (c) => utc(c.getValue() as string) },
    { header: t("pro.workflow"), accessorKey: "workflow" },
    { header: t("pro.coverage"), id: "cov", accessorFn: (r) => r.coverage?.coverage, cell: (c) => (c.getValue() === undefined ? t("pro.by_stage")
      : c.row.original.complete ? pct(c.getValue() as number) : `${pct(c.getValue() as number)} ${t("pro.not_finished")}`), meta: { num: true } },
    { header: t("pro.missing_required"), id: "m", accessorFn: (r) => (r.coverage?.missing ?? []).join(", ") || DASH, ...txt(true) },
    { header: t("pro.loaded_earlier"), id: "e", accessorFn: (r) => (r.coverage?.loaded_earlier_in_session ?? []).join(", ") || DASH, ...txt(true) },
    { header: t("pro.compaction"), accessorKey: "compaction_in_window", cell: (c) => (c.getValue() ? t("c.yes") : "") },
  ];
  const defCols: Col<Any>[] = [
    { header: t("tbl.unit"), accessorKey: "fcc_unit", cell: (c) => cell(c.getValue()) },
    { header: t("pro.class"), id: "cls", accessorFn: (r) => r.max_class ?? t("pro.fixed_abbr"), cell: (c) => cell(c.getValue()) },
    { header: t("att.status"), accessorKey: "classification", cell: (c) => <Tag>{clsL(c.getValue() as string)}</Tag> },
    { header: t("pro.description"), accessorKey: "title", cell: (c) => <div className="why">{c.getValue() as string}</div>, ...txt(true) },
    { header: t("pro.discipline"), accessorKey: "discipline", cell: (c) => cell(c.getValue()) },
    { header: t("opt.source"), accessorKey: "origin_class", cell: (c) => <span title={c.row.original.origin ?? ""}>{cell(c.getValue())}</span> },
    { header: t("pro.found"), accessorKey: "detection_stage", cell: (c) => (c.getValue() === "independent_review" ? t("pro.found_review") : t("pro.found_author")) },
    { header: t("pro.before_generation"), accessorKey: "detected_before_paid", cell: (c) => (c.getValue() === null ? DASH : c.getValue() ? t("c.yes") : t("c.no")) },
  ];
  const corCols: Col<Any>[] = [
    { header: t("pro.correction"), accessorKey: "correction_id" }, { header: t("tbl.unit"), accessorKey: "fcc_unit", cell: (c) => cell(c.getValue()) },
    { header: t("opt.source"), accessorKey: "origin" }, { header: t("att.status"), accessorKey: "status" },
    { header: t("opt.verdict"), accessorKey: "outcome", cell: (c) => <Tag>{outL(c.getValue() as string)}</Tag> },
    { header: t("pro.basis_col"), accessorKey: "outcome_basis" },
    { header: t("tbl.attempts"), accessorKey: "attempts", cell: (c) => cell(c.getValue()), meta: { num: true } },
    { header: t("pro.checks"), accessorKey: "linked_reviews", cell: (c) => cell(c.getValue()) },
  ];
  const revCols: Col<Any>[] = [
    { header: t("pro.packet"), accessorKey: "packet" }, { header: t("tbl.unit"), accessorKey: "fcc_unit", cell: (c) => cell(c.getValue()) },
    { header: t("pro.time_utc"), accessorKey: "captured_at", cell: (c) => utc(c.getValue() as string) },
    { header: t("pro.review_verdict"), accessorKey: "verdict" },
    { header: t("pro.findings"), id: "f", accessorFn: (r) => Object.entries(r.findings ?? {}).map(([k, n]) => `${k}×${n}`).join(" ") },

    { header: t("pro.false_positives"), accessorKey: "blocking_false_positive", meta: { num: true } },
    { header: t("pro.confirmed_acted"), id: "ao", accessorFn: (r) => `${r.blocking_confirmed} / ${r.blocking_acted_on}` },
    { header: t("unit.duration"), accessorKey: "duration_s", cell: (c) => <span title={c.row.original.duration_basis ?? ""}>{dur(c.getValue() as number)}</span>, meta: { num: true } },
    { header: t("pro.tokens_in_out"), id: "t", accessorFn: (r) => (r.tokens_basis ? `${num(r.tokens_in)} / ${num(r.tokens_out)}` : DASH) },
  ];
  const intCols: Col<Any>[] = [
    { header: t("pro.time_utc"), accessorKey: "at", cell: (c) => utc(c.getValue() as string) },
    { header: t("opt.kind"), accessorKey: "kind" }, { header: t("att.reason"), accessorKey: "reason" },
    { header: t("pro.class"), accessorKey: "classification", cell: (c) => <Tag tone={c.getValue() === "avoidable" ? "bad" : ""}>{c.getValue() as string}</Tag> },
    { header: t("pro.rule"), accessorKey: "classification_rule", ...txt(true) },
    { header: t("pro.record"), accessorKey: "ref", cell: (c) => cell(c.getValue()) },
  ];
  const ecoCols: Col<Any>[] = [
    { header: t("tbl.unit"), accessorKey: "fcc_unit" }, { header: t("tbl.attempts"), accessorKey: "attempts", meta: { num: true } },
    { header: t("pro.accepted_clips"), accessorKey: "accepted_clips", meta: { num: true } },
    { header: t("pro.credits"), accessorKey: "credits", cell: (c) => (c.getValue() === null ? DASH : num(c.getValue() as number)), meta: { num: true } },
    { header: t("pro.credits_unknown"), accessorKey: "credits_unknown_attempts", meta: { num: true } },
    { header: t("pro.simulation"), id: "sim", accessorFn: (r) => (r.simulated_attempts ? `${r.simulated_attempts} / ${num(r.simulated_credits)}` : DASH) },
    { header: t("pro.on_rejected"), accessorKey: "rejected_credits", cell: (c) => num(c.getValue() as number), meta: { num: true } },
    { header: t("pro.credits_per_accepted"), accessorKey: "credits_per_accepted_clip", cell: (c) => cell(c.getValue()), meta: { num: true } },
    { header: t("pro.decisions"), accessorKey: "decisions", meta: { num: true } },
    { header: t("pro.defects_before"), accessorKey: "defects_before_paid", meta: { num: true } },
    { header: t("pro.defects_open"), accessorKey: "defects_open", meta: { num: true } },
  ];
  const tokCols: Col<Any>[] = [
    { header: t("pro.skill_attribution"), accessorKey: "skill" },
    { header: t("pro.messages"), accessorKey: "messages", meta: { num: true } },
    { header: t("pro.tok_in"), accessorKey: "inp", cell: (c) => num(c.getValue() as number), meta: { num: true } },
    { header: t("pro.cache_read"), accessorKey: "cache_read", cell: (c) => num(c.getValue() as number), meta: { num: true } },
    { header: t("pro.cache_write"), accessorKey: "cache_write", cell: (c) => num(c.getValue() as number), meta: { num: true } },
    { header: t("pro.tok_out"), accessorKey: "out", cell: (c) => num(c.getValue() as number), meta: { num: true } },
  ];
  const verCols: Col<Any>[] = [
    { header: t("pro.library"), accessorKey: "library_sha256" }, { header: "FCC", accessorKey: "fcc_version" },
    { header: t("opt.from"), accessorKey: "first", cell: (c) => utc(c.getValue() as string) },
    { header: t("pro.sessions"), accessorKey: "sessions", meta: { num: true } },
    { header: t("pro.skill_invocations"), accessorKey: "skill_invocations", meta: { num: true } },
    { header: t("pro.decisions"), accessorKey: "decisions", meta: { num: true } },
    { header: t("pro.defects_found"), accessorKey: "defects_detected", meta: { num: true } },
    { header: t("pro.gate_denials"), accessorKey: "gate_denials", meta: { num: true } },
  ];
  const auto = au.routine_decisions_autonomous;
  const base = ec.baseline ?? {};
  const na = (v: unknown, f: (x: number) => string = pct) => (v === null || v === undefined ? DASH : f(v as number));
  return (
    <>
      <PageHead title={t("pro.title")} crumb={<><Link to="/">{t("nav.overview")}</Link> / FilmCrewCodex</>}
        meta={t("pro.meta")}>
        {projects.length > 1 && (
          <select className="search" value={project} onChange={(e) => setProject(e.target.value)}>
            <option value="">{t("pro.all_projects")}</option>{projects.map((p) => <option key={p.id} value={p.id}>{p.project_id}</option>)}
          </select>
        )}
      </PageHead>
      <div className="grid g4">
        <Kpi label={t("pro.kpi_invocations")} value={num(o.skills?.invocations)} sub={t("pro.distinct", { n: num(o.skills?.distinct) })} />
        <Kpi label={t("pro.kpi_coverage")} value={na(o.routing?.required_coverage)} sub={t("pro.kpi_coverage_sub")} />
        <Kpi label={t("pro.decisions")} value={num(o.decisions)} sub={t("pro.revisions", { n: num(dc.revisions) })} />
        <Kpi label={t("pro.kpi_defects_before")} value={bp ? t("pro.before_after", { before: num(bp.before), after: num(bp.after) }) : DASH}
          sub={bp ? t("pro.defects_sub", { none: num(bp.no_paid_attempt_yet), unknown: num(bp.unknown) }) : undefined} />
        <Kpi label={t("pro.kpi_reviews")} value={num(rv.count)} sub={Object.entries(rv.verdicts ?? {}).map(([k, n]) => `${k} ${n}`).join(" · ")} />
        <Kpi label={t("pro.kpi_autonomous")} value={auto && auto.available !== false ? pct(auto.value) : DASH}
          sub={auto && auto.available !== false ? t("pro.avoidable", { n: num(auto.avoidable_escalations) }) : auto?.why} tone={auto?.avoidable_escalations ? "bad" : "ok"} />
      </div>

      <Section title={t("pro.skills")} hint={sk.note}>
        <Unavailable v={sk} /><Basis v={sk} />
        {sk.available !== false && <DataTable data={sk.skills ?? []} columns={skillCols} pageSize={40} />}
        {(sk.never_invoked ?? []).length > 0 && <div className="fcc-note">{t("pro.never_invoked", { list: sk.never_invoked.join(", ") })}</div>}
      </Section>

      <Section title={t("pro.routing")} hint={ro.note}>
        <Unavailable v={ro} /><Basis v={ro} />
        {ro.available !== false && <DataTable data={ro.executions ?? []} columns={routeCols} pageSize={20} />}
        {(ro.observable_missed ?? []).length > 0 && <div>{t("pro.missed_required")} <Counts obj={Object.fromEntries(ro.observable_missed.map((m: Any) => [m.skill, m.times]))} /></div>}
        <div className="fcc-note">{t("pro.free_form", { n: num(ro.free_form_sessions) })}</div>
      </Section>

      <Section title={t("pro.workflows")}>
        <Unavailable v={wf} />
        {wf.available !== false && <DataTable data={wf.workflows ?? []} columns={[{ header: t("pro.workflow"), accessorKey: "workflow" },
          { header: t("pro.runs"), accessorKey: "executions", meta: { num: true } }, { header: t("pro.explicit_short"), accessorKey: "explicit", meta: { num: true } },
          { header: t("pro.sessions"), accessorKey: "sessions", meta: { num: true } }, { header: t("pro.with_compaction"), accessorKey: "spanning_compaction", meta: { num: true } }]} />}
        <div className="fcc-note">{t("pro.completion", { c: wf.completion?.why ?? "", s: wf.stage_time?.why ?? "" })}</div>
      </Section>

      <Section title={t("pro.defects")} hint={de.detected_before_paid?.note}>
        <Unavailable v={de} /><Basis v={de} />
        <div className="grid g4">
          <Card title={t("pro.by_status")}><Counts obj={de.by_classification} label={clsL} /></Card>
          <Card title={t("pro.by_discipline")}><Counts obj={de.by_discipline} /></Card>
          <Card title={t("pro.by_origin")}><Counts obj={de.by_origin} /></Card>
          <Card title={t("pro.where_found")}><Counts obj={de.by_detection_stage} /></Card>
        </div>
        {de.available !== false && <DataTable data={de.items ?? []} columns={defCols} search pageSize={25} initialSort={[{ id: "cls", desc: false }]} />}
      </Section>

      <Section title={t("pro.corrections")} hint={t("pro.corrections_hint")}>
        <Unavailable v={co} /><Basis v={co} />
        <Counts obj={co.by_outcome} label={outL} />
        <div className="fcc-note">{t("pro.confirmed_rate", { p: na(co.confirmed_rate), f: typeof co.first_attempt_success === "number" ? pct(co.first_attempt_success) : (co.first_attempt_success?.why ?? "") })}</div>
        {co.available !== false && <DataTable data={co.corrections ?? []} columns={corCols} pageSize={20} />}
      </Section>

      <Section title={t("pro.reviews")} hint={rv.false_positive_note}>
        <Unavailable v={rv} />
        <div className="fcc-note">{t("pro.reviews_note", { conf: num(rv.with_confirmed_blocking), n: num(rv.count), acted: num(rv.with_acted_on_blocking), fp: na(rv.false_positive_rate), inc: rv.incremental_detection?.why ?? "" })}</div>
        {rv.available !== false && <DataTable data={rv.reviews ?? []} columns={revCols} pageSize={20} />}
      </Section>

      <Section title={t("pro.gates")} hint={ga.note}>
        <Unavailable v={ga} />
        <div className="grid g4">
          <Card title={t("pro.gate_by_category")}><Counts obj={ga.by_category} /></Card>
          <Card title={t("pro.gate_denials_by")}><Counts obj={ga.by_gate} /></Card>
        </div>
        {(ga.all_denials_by_hook ?? []).length > 0 && <div className="fcc-note">{t("pro.all_denials", { list: ga.all_denials_by_hook.map((x: Any) => `${x.gate}/${x.tool} ×${x.n}`).join(" · ") })}</div>}
      </Section>

      <Section title={t("pro.autonomy")}>
        <Unavailable v={au} /><Basis v={au} />
        <div className="grid g4">
          <Card title={t("pro.by_class")}><Counts obj={au.by_classification} /></Card>
          <Card title={t("pro.by_reason")}><Counts obj={au.by_reason} /></Card>
        </div>
        <div className="fcc-note">{t("pro.owner_prompts", { n: num(au.owner_prompts), wait: au.owner_wait_s ? dur(au.owner_wait_s) : DASH })}
          {auto?.basis ? ` · ${auto.basis}` : ""}</div>
        {au.available !== false && <DataTable data={au.items ?? []} columns={intCols} pageSize={20} />}
      </Section>

      <Section title={t("pro.economics")} hint={base.note}>
        <Unavailable v={ec} /><Basis v={ec} />
        {base.before_fcc && (
          <div className="grid g4">
            <Card title={t("pro.before_fcc", { time: utc(base.installed_at) })}>{t("pro.eco_line", { a: str(base.before_fcc.attempts_per_accepted), c: str(base.before_fcc.credits_per_accepted), r: num(base.before_fcc.rejected_credits) })}</Card>
            <Card title={t("pro.with_fcc")}>{t("pro.eco_line", { a: str(base.since_fcc.attempts_per_accepted), c: str(base.since_fcc.credits_per_accepted), r: num(base.since_fcc.rejected_credits) })}</Card>
          </div>
        )}
        {ec.available !== false && <DataTable data={ec.units ?? []} columns={ecoCols} pageSize={30} />}
      </Section>

      <Section title={t("pro.tokens")} hint={tk.attribution_note}>
        <Unavailable v={tk} /><Basis v={tk} />
        {tk.available !== false && <DataTable data={tk.by_attributed_skill ?? []} columns={tokCols} pageSize={30} />}
        {tk.api_equivalent_cost && <div className="fcc-note">{t("pro.api_cost", { c: tk.api_equivalent_cost.why ?? tk.api_equivalent_cost.note ?? "" })}</div>}
      </Section>

      <Section title={t("pro.versions")} hint={ve.note}>
        <Unavailable v={ve} />
        {ve.available !== false && <DataTable data={ve.versions ?? []} columns={verCols} />}
      </Section>

      <Section title={t("pro.retro")} hint={t("pro.retro_hint")}>
        {!retro.data ? <Loading error={retro.error} /> : (
          <div>
            {(retro.data.items ?? []).map((it: Any, i: number) => (
              <Card key={i} title={`${it.area}: ${it.finding}`} hint={it.support}>
                <ul>{(it.evidence ?? []).map((e: string, j: number) => <li key={j}>{e}</li>)}</ul>
                {it.proposed_correction && <div className="fcc-note">{t("pro.proposal", { p: it.proposed_correction })}</div>}
              </Card>
            ))}
            {Object.entries(retro.data.unavailable ?? {}).map(([k, v]) => <div key={k} className="fcc-note">{t("pro.not_measured", { k, v: String(v) })}</div>)}
          </div>
        )}
      </Section>
      <div className="fcc-note">{t("pro.ingest_issues", { n: num(o.ingest_issues) })}</div>
    </>
  );
}
