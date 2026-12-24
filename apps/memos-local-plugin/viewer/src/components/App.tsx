/**
 * Top-level viewer app shell. Wires:
 *   - Topbar (brand + search + notifications)
 *   - Sidebar (primary nav + theme / language controls)
 *   - Main content area (routed views)
 *
 * State subscriptions (health polling, theme) mount here so they run
 * once per page load.
 */
import { Header } from "./Header";
import { ModelSetupBanner } from "./ModelSetupBanner";
import { Sidebar } from "./Sidebar";
import { ContentRouter } from "./ContentRouter";
import { AuthGate } from "./AuthGate";
import { RestartOverlay } from "./RestartOverlay";
import { useEffect } from "preact/hooks";
import { readOnly } from "../stores/workspace";
import { t } from "../stores/i18n";
import { health, healthStatus, startHealthPolling } from "../stores/health";

export function App() {
  useEffect(() => {
    startHealthPolling();
    if (readOnly) return;
    // Best-effort ARMS `viewer_opened` ping. Fire-and-forget on the
    // first SPA mount per browser tab. The endpoint always returns
    // 200 (even when telemetry is opted out / unbound), so failure
    // here is purely a network blip — never surface it to the user.
    void fetch("/api/v1/telemetry/viewer-opened", { method: "POST" }).catch(
      () => {
        /* swallowed: telemetry must not affect UX */
      },
    );
  }, []);

  if (readOnly && !health.value?.readOnly) {
    return <div class="empty">{healthStatus.value === "unknown" ? "…" : t("agents.disconnected")}</div>;
  }
  const shell = (
      <div class="shell">
        <Header />
        {/*
         * Banner row sits between the topbar and the sidebar/main row
         * (see `.shell` grid in `styles/layout.css`). The banner
         * collapses to zero height when the operator has dismissed it
         * or when all model slots are healthy, so the row simply
         * disappears with no layout shift.
         */}
        {!readOnly && <ModelSetupBanner />}
        <Sidebar />
        <main class="main">
          <ContentRouter />
        </main>
      </div>
  );
  return readOnly ? shell : <AuthGate>{shell}<RestartOverlay /></AuthGate>;
}
