import { Link } from "react-router-dom";
import { Budget, useApi } from "../api";
import { Kpi, Loading, PageHead, Section, Tag } from "../components/ui";
import { resL } from "../format";
import { t } from "../i18n";
import { BudgetsTable, fmtRes } from "./shared";

export function BudgetsPage() {
  const { data, error } = useApi<{ budgets: Budget[]; unbudgeted_segments: string[] }>("/api/budgets");
  if (!data) return <Loading error={error} />;
  return (
    <>
      <PageHead title={t("bud.title")} crumb={<><Link to="/">{t("nav.overview")}</Link> / {t("bud.crumb")}</>}
        meta={t("bud.meta")} />
      <div className="grid g4">
        {data.budgets.map((b) => (
          <Kpi key={b.scope + b.resource + b.component} label={`${b.scope} · ${resL(b.resource)}${b.component ? ` · ${b.component}` : ""}`}
            value={fmtRes(b.resource, b.remaining)} sub={t("bud.spent_of", { spent: fmtRes(b.resource, b.spent), limit: fmtRes(b.resource, b.limit) })}
            progress={b.spent / b.limit} />
        ))}
      </div>
      <Section title={t("bud.all")}><BudgetsTable rows={data.budgets} /></Section>
      <Section title={t("bud.unbudgeted")}>
        <div className="callout">{t("bud.unbudgeted_note")}
          {" "}{data.unbudgeted_segments.length ? data.unbudgeted_segments.map((s) => <Tag key={s}>{s}</Tag>) : t("bud.unbudgeted_none")}</div>
      </Section>
    </>
  );
}
