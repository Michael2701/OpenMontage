import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import "@fontsource/inter/400.css";
import "@fontsource/inter/500.css";
import "@fontsource/inter/600.css";
import "@fontsource/inter/700.css";
import "./styles.css";
import { Layout } from "./components/Layout";
import { OverviewPage } from "./pages/Overview";
import { SeasonPage } from "./pages/Season";
import { UnitPage } from "./pages/Unit";
import { ShotPage } from "./pages/Shot";
import { BudgetsPage } from "./pages/Budgets";
import { ComparePage } from "./pages/Compare";
import { AttemptsPage } from "./pages/Attempts";
import { OptimizationPage } from "./pages/Optimization";
import { ProfessionalPage } from "./pages/Professional";

import { loadMeta } from "./meta";
import { t } from "./i18n";

loadMeta().then(() => ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <BrowserRouter>
      <Routes>
        <Route element={<Layout />}>
          <Route path="/" element={<OverviewPage />} />
          <Route path="/season/:n" element={<SeasonPage />} />
          <Route path="/unit/:code" element={<UnitPage />} />
          <Route path="/unit/:code/shot/:shot" element={<ShotPage />} />
          <Route path="/budgets" element={<BudgetsPage />} />
          <Route path="/compare" element={<ComparePage />} />
          <Route path="/attempts" element={<AttemptsPage />} />
          <Route path="/optimization" element={<OptimizationPage />} />
          <Route path="/professional" element={<ProfessionalPage />} />
          <Route path="*" element={<div className="loading">{t("c.not_found")}</div>} />
        </Route>
      </Routes>
    </BrowserRouter>
  </React.StrictMode>,
));
