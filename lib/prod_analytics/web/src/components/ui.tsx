import { ReactNode, useEffect, useRef, useState } from "react";
import * as echarts from "echarts";
import { basisL, stL } from "../format";
import { t } from "../i18n";
import { posterUrl, previewUrl, mediaUrl } from "../api";

export function PageHead({ crumb, title, meta, children }: { crumb?: ReactNode; title: string; meta?: ReactNode; children?: ReactNode }) {
  return (
    <div className="head">
      <div>
        {crumb && <div className="crumb">{crumb}</div>}
        <h1>{title}</h1>
        {meta && <div className="meta">{meta}</div>}
      </div>
      {children && <div className="head-actions">{children}</div>}
    </div>
  );
}

export function Kpi({ label, value, sub, progress, tone }: { label: string; value: ReactNode; sub?: ReactNode; progress?: number | null; tone?: "bad" | "ok" }) {
  const p = progress ?? null;
  const cls = p === null ? "" : p > 1 ? "over" : p > 0.8 ? "hot" : "";
  return (
    <div className={`card kpi ${tone ?? ""}`}>
      <div className="kpi-l">{label}</div>
      <div className="kpi-v">{value}</div>
      {sub && <div className="kpi-s">{sub}</div>}
      {p !== null && (
        <div className="prog" title={`${Math.round(p * 100)}%`}>
          <i className={cls} style={{ width: `${Math.min(p, 1) * 100}%` }} />
        </div>
      )}
    </div>
  );
}

export function Section({ title, hint, children, actions }: { title: string; hint?: string; children: ReactNode; actions?: ReactNode }) {
  return (
    <section className="section">
      <div className="section-head">
        <h2>{title}{hint && <span className="hint">{hint}</span>}</h2>
        {actions}
      </div>
      {children}
    </section>
  );
}

export function Card({ title, hint, children, className }: { title?: string; hint?: string; children: ReactNode; className?: string }) {
  return (
    <div className={`card ${className ?? ""}`}>
      {title && <h3>{title}{hint && <span className="hint">{hint}</span>}</h3>}
      {children}
    </div>
  );
}

export const Pill = ({ status }: { status: string }) => <span className={`pill p-${status}`}>{stL(status)}</span>;
export const Tag = ({ children, tone }: { children: ReactNode; tone?: string }) => <span className={`tag ${tone ?? ""}`}>{children}</span>;
export const BasisTag = ({ basis }: { basis: string | null | undefined }) => (basis ? <Tag tone={`b-${basis}`}>{basisL(basis)}</Tag> : null);

export function Loading({ error }: { error?: string | null }) {
  return <div className="loading">{error ? t("c.load_error", { err: error }) : <><span className="spinner" /> {t("c.loading")}</>}</div>;
}

export function Media({ path, status, size = "sm" }: { path: string | null; status?: string; size?: "sm" | "lg" }) {
  const [play, setPlay] = useState(false);
  if (!path) return <span className="zero">—</span>;
  if (status && ["FAILED", "CANCELLED", "QUEUED", "RUNNING"].includes(status)) return <span className="zero">{t("c.no_result")}</span>;
  const isVideo = /\.(mp4|mov|webm)$/i.test(path);
  const isImage = /\.(png|jpe?g|webp)$/i.test(path);
  if (isVideo) {
    return play ? (
      <video className={`media ${size}`} src={previewUrl(path)} controls autoPlay muted playsInline />
    ) : (
      <button className={`media ${size} poster`} onClick={() => setPlay(true)} title={t("c.play")}>
        <img src={posterUrl(path)} loading="lazy" alt="" />
        <span className="play">▶</span>
      </button>
    );
  }
  if (isImage) return <a href={mediaUrl(path)} target="_blank" rel="noreferrer"><img className={`media ${size}`} src={posterUrl(path)} loading="lazy" alt="" /></a>;
  return <a href={mediaUrl(path)}>{path.split("/").pop()}</a>;
}

/** ECharts wrapper: follows the light/dark theme, resizes with its container. */
export function Chart({ option, height = 280 }: { option: echarts.EChartsOption; height?: number }) {
  const ref = useRef<HTMLDivElement>(null);
  const dark = useDark();
  useEffect(() => {
    if (!ref.current) return;
    const chart = echarts.init(ref.current, dark ? "dark" : undefined, { renderer: "canvas" });
    const css = getComputedStyle(document.documentElement);
    const fg = css.getPropertyValue("--mut").trim();
    chart.setOption({
      backgroundColor: "transparent",
      textStyle: { fontFamily: "Inter, system-ui, sans-serif", color: fg },
      grid: { left: 8, right: 16, top: 28, bottom: 52, containLabel: true },
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      legend: { bottom: 0, icon: "roundRect", itemWidth: 10, itemHeight: 10, textStyle: { color: fg } },
      ...option,
    });
    const ro = new ResizeObserver(() => chart.resize());
    ro.observe(ref.current);
    return () => { ro.disconnect(); chart.dispose(); };
  }, [option, dark]);
  return <div ref={ref} style={{ height, width: "100%" }} />;
}

export function useDark() {
  const q = typeof window !== "undefined" ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  const [dark, setDark] = useState(q?.matches ?? false);
  useEffect(() => {
    if (!q) return;
    const f = (e: MediaQueryListEvent) => setDark(e.matches);
    q.addEventListener("change", f);
    return () => q.removeEventListener("change", f);
  }, [q]);
  return dark;
}
