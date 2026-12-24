import { useEffect, useRef, useState } from "preact/hooks";
import { api } from "../api/client";
import { health } from "../stores/health";
import { t } from "../stores/i18n";
import { navigate } from "../stores/router";
import { readOnly } from "../stores/workspace";
import type {
  Activity,
  ActivitySummary,
  AgentStats,
  WorkspaceTrace,
} from "../../../server/workspace-activity";
import type { TraceDTO } from "../api/types";

export function useActivityRefresh(refresh: () => void, enabled = true) {
  const latest = useRef(refresh);
  latest.current = refresh;
  useEffect(() => {
    if (!readOnly || !enabled) return;
    const tick = () => {
      if (!document.hidden) latest.current();
    };
    const timer = setInterval(tick, 5000);
    window.addEventListener("focus", tick);
    return () => {
      clearInterval(timer);
      window.removeEventListener("focus", tick);
    };
  }, [enabled]);
}

export function useAgentStats(days?: number) {
  const [data, setData] = useState<ActivitySummary>();
  const [error, setError] = useState(false);
  const active = useRef<AbortController>();
  const load = async () => {
    active.current?.abort();
    const request = new AbortController();
    active.current = request;
    try {
      const summary = await api.get<ActivitySummary>(
        days === undefined ? "/api/v1/overview" : "/api/v1/metrics?days=" + days,
        { signal: request.signal },
      );
      if (!request.signal.aborted) {
        setData(summary);
        setError(false);
      }
    } catch {
      if (!request.signal.aborted) {
        setError(true);
        setData(undefined);
      }
    }
  };
  useEffect(() => {
    if (!readOnly) return;
    setData(undefined);
    void load();
    return () => active.current?.abort();
  }, [days]);
  useActivityRefresh(load);
  return { data, error, load };
}

export function agentName(key: string) {
  return health.value?.clients?.[key] ?? key;
}

export function ClientSelect({
  value,
  onChange,
  source = false,
}: {
  value: string;
  onChange: (s: string) => void;
  source?: boolean;
}) {
  const label = t(source ? "agents.source" : "agents.client");
  return (
    <label class="agent-filter">
      {label}
      <select class="input" value={value} onChange={(e) => onChange(e.currentTarget.value)}>
        <option value="">{t("common.all")}</option>
        {Object.entries(health.value?.clients ?? {}).map(([id, name]) => (
          <option key={id} value={id}>
            {name}
          </option>
        ))}
      </select>
    </label>
  );
}

export const measures = ["writes", "recalls", "hits", "cross", "failed"] as const;
export function drill(metric: keyof AgentStats, client = "", days = 0) {
  if (metric === "writes") return navigate("/memories", { client, days: String(days) });
  const status = metric === "recalls" ? "" : metric === "hits" ? "hit" : metric;
  navigate("/logs", { tool: "memos_search", client, status, days: String(days) });
}

export function AgentTable({
  summary,
  days,
  matrix = false,
}: {
  summary: ActivitySummary;
  days?: number;
  matrix?: boolean;
}) {
  const names = Object.keys(summary.clients);
  const max = Math.max(1, ...Object.values(summary.matrix).flatMap((row) => Object.values(row)));
  return (
    <section class="card agent-table">
      <h2 class="card__title">{t(matrix ? "agents.matrix" : "agents.byAgent")}</h2>
      <p class="muted">
        {matrix && t("agents.legend")} {t("agents.drill")}
      </p>
      <table>
        <thead>
          <tr>
            <th>{t(matrix ? "agents.direction" : "agents.client")}</th>
            {matrix
              ? names.map((id) => <th key={id}>{agentName(id)}</th>)
              : measures.map((k) => <th key={k}>{t(`agents.${k}`)}</th>)}
          </tr>
        </thead>
        <tbody>
          {names.map((client) => (
            <tr key={client}>
              <th scope="row">{agentName(client)}</th>
              {matrix
                ? names.map((source) => {
                    const count = summary.matrix[client][source];
                    const self = source === client;
                    return (
                      <td key={source}>
                        <button
                          type="button"
                          class={"agent-cell" + (self ? " agent-cell--self" : "")}
                          style={{ "--heat": (count ? 9 + (count / max) * 21 : 0) + "%" }}
                          disabled={!count}
                          title={agentName(client) + " ← " + agentName(source)}
                          onClick={() =>
                            navigate("/logs", {
                              tool: "memos_search",
                              client,
                              source,
                              days: String(days ?? 0),
                            })
                          }
                        >
                          {count}
                        </button>
                      </td>
                    );
                  })
                : measures.map((k) => (
                    <td key={k}>
                      <button
                        class="agent-cell"
                        disabled={!summary.stats[client][k]}
                        onClick={() => drill(k, client, days)}
                      >
                        {summary.stats[client][k]}
                      </button>
                    </td>
                  ))}
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

export function Provenance({ trace, detail = false }: { trace: TraceDTO; detail?: boolean }) {
  const { id, client, readers, sessionId } = trace as WorkspaceTrace;
  const entries = Object.entries(readers);
  const show = (agent = "") =>
    navigate("/logs", { tool: "memos_search", trace: id, client: agent });
  return (
    <span
      class="provenance"
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => e.stopPropagation()}
    >
      <span class="pill pill--info">
        {t("agents.source")} · {agentName(client)}
      </span>
      {entries.length ? (
        <>
          <button class="btn btn--sm btn--ghost" onClick={() => show()}>
            {t("agents.history")} ↗
          </button>
          {entries.map(([agent, n]) => (
            <button key={agent} class="chip" onClick={() => show(agent)}>
              {agentName(agent)} × {n}
            </button>
          ))}
        </>
      ) : (
        <span class="muted">{t("agents.never")}</span>
      )}
      {detail && (
        <small class="mono muted">
          {t("agents.session")} · {sessionId}
          <br />
          ID · {id}
        </small>
      )}
    </span>
  );
}

export function activityLabel(event: Activity) {
  const writers = new Set(
    event.sources.map((s) => (s.agent ? agentName(s.agent) : t("agents.missing"))),
  );
  return (
    agentName(event.agent) +
    " · " +
    t(`agents.${event.status}`) +
    (writers.size ? " ← " + [...writers].join(", ") : "")
  );
}

export function ActivityDetail({
  event,
  filters,
}: {
  event: Activity;
  filters: Record<string, string>;
}) {
  const matches = (s: Activity["sources"][number]) =>
    filters.trace ? s.id === filters.trace : !!filters.source && filters.source === s.agent;
  const sources = event.sources.slice().sort((a, b) => Number(matches(b)) - Number(matches(a)));
  const write = event.kind === "write";
  return (
    <div class="activity-detail">
      <small class="muted mono">
        {t("agents.session")} · {event.session}
      </small>
      <p>{event.prompt}</p>
      {write ? (
        <>
          <p>{event.reply}</p>
          <button class="btn btn--sm" onClick={() => navigate("/memories", { id: event.id })}>
            {t("agents.open")} ↗
          </button>
        </>
      ) : (
        <>
          <strong>
            {t("agents.candidates")} {event.candidates} · {t("agents.kept")} {event.sources.length}
          </strong>
          {sources.map((s, i) => (
            <section key={i} class="card card--flat" data-matched={matches(s)}>
              <div class="hstack">
                <span class="pill pill--info">
                  {s.agent ? agentName(s.agent) : t("agents.missing")}
                </span>
                {s.score != null && (
                  <span class="muted">
                    {t("agents.score")} {s.score.toFixed(3)}
                  </span>
                )}
                {s.agent && (
                  <button class="btn btn--sm" onClick={() => navigate("/memories", { id: s.id })}>
                    {t("agents.open")} ↗
                  </button>
                )}
              </div>
              <small class="mono muted">{s.id}</small>
              {s.prompt && <p>{s.prompt}</p>}
              {s.reply && <p>{s.reply}</p>}
            </section>
          ))}
        </>
      )}
    </div>
  );
}
