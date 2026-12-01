import { NavLink, Outlet } from "react-router-dom";
import { Meta, useApi } from "../api";
import { kindL, utc } from "../format";
import { t } from "../i18n";
import { getMeta } from "../meta";

const ICON: Record<string, string> = { episode: "▶", intro: "◆", outro: "◇", aftershow: "★", library: "▤", other: "·" };

export function Layout() {
  const { data } = useApi<Meta>("/api/meta", 60000);
  const title = getMeta().title;
  const units = data?.units ?? [];
  const seasons = data?.seasons ?? [];
  const groups = ["episode", "intro", "outro", "aftershow", "library", "other"]
    .map((k) => ({ k, items: units.filter((u) => u.kind === k) }))
    .filter((g) => g.items.length);
  return (
    <div className="app">
      <aside>
        <div className="brand"><span className="logo">{(title.trim()[0] ?? "P").toUpperCase()}</span><div><b>{title}</b><small>{t("nav.subtitle")}</small></div></div>
        <nav>
          <NavLink to="/" end>{t("nav.overview")}</NavLink>
          {seasons.map((n) => <NavLink key={n} to={`/season/${n}`}>{t("nav.season", { n })}</NavLink>)}
          <NavLink to="/budgets">{t("nav.budgets")}</NavLink>
          <NavLink to="/compare">{t("nav.compare")}</NavLink>
          <NavLink to="/attempts">{t("nav.attempts")}</NavLink>
          <NavLink to="/optimization">{t("nav.optimization")}</NavLink>
          <NavLink to="/professional">{t("nav.professional")}</NavLink>
          {groups.map((g) => (
            <div key={g.k}>
              <h6>{kindL(g.k)}</h6>
              {g.items.map((u) => (
                <NavLink key={u.code} to={`/unit/${u.code}`}>
                  <span><i className="ic">{ICON[u.kind] ?? "·"}</i>{u.code}</span>
                  <small>{u.attempts}</small>
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
        <div className="aside-foot">{t("nav.data_at", { time: utc(data?.updated_at) })}<br />{t("nav.refresh")}</div>
      </aside>
      <main>
        <Outlet />
        <footer className="note">
          {t("foot.basis_intro")} <b>{t("basis.actual")}</b> — {t("foot.actual")}; <b>{t("basis.reconciled")}</b> — {t("foot.reconciled")}; <b>{t("basis.estimated")}</b> — {t("foot.estimated")};{" "}
          <b>{t("basis.approximate")}</b> — {t("foot.approximate")} {t("foot.time_union")} {t("foot.credits_no_usd")}
        </footer>
      </main>
    </div>
  );
}
