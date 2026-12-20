/**
 * Settings view — three tabs:
 *
 *   - AI Models   — embedding / summarizer / **skill evolver** slots,
 *                   each with a "测试" button that calls
 *                   `POST /api/v1/models/test`.
 *   - Team Sharing — hub on/off + address + tokens.
 *   - General     — language, theme, memory self-evolution, logging,
 *                   telemetry, password protection, and danger zone.
 *
 * Save flow: `PATCH /api/v1/config` → show restart overlay → call
 * `POST /api/v1/admin/restart` → poll `GET /api/v1/health` until the
 * server is back → reload the page.
 */
import { useEffect, useState } from "preact/hooks";
import { api } from "../api/client";
import { classifyModelTestFailure } from "../model-test-error";
import { saveSettingsAndRestart } from "../settings-save";
import { t, locale, setLocale } from "../stores/i18n";
import { theme, setTheme } from "../stores/theme";
import { health } from "../stores/health";
import { ChatGptModelSelect, ChatGptSignIn, useChatGptCatalog } from "../components/ChatGptSignIn";
import { Icon } from "../components/Icon";
import { HubAdminPanel } from "../components/HubAdminPanel";
import {
  triggerRestart,
  triggerCleared,
  beginClearData,
  markClearResultUnknown,
  type ClearDataResponse,
} from "../stores/restart";

type Tab = "models" | "hub" | "general";

interface ProviderBlock {
  provider?: string;
  chatgpt?: { model?: string; fallback?: boolean };
  endpoint?: string;
  model?: string;
  apiKey?: string;
  temperature?: number;
  maxInputTokens?: number;
  batchSize?: number;
  local?: {
    remoteHost?: string;
    modelPath?: string;
    cacheDir?: string;
    offline?: boolean;
    loadTimeoutMs?: number;
  };
}

interface AlgorithmBlock {
  lightweightMemory?: {
    enabled?: boolean;
  };
  retrieval?: {
    /**
     * `session` (default) confines turn-start automatic recall to the calling
     * Session; `profile` restores cross-session recall. See MemOS#1532.
     */
    recallScope?: "session" | "profile";
  };
}

interface ResolvedConfig {
  version?: number;
  viewer?: { port: number; bindHost?: string };
  embedding?: ProviderBlock;
  llm?: ProviderBlock;
  skillEvolver?: ProviderBlock;
  algorithm?: AlgorithmBlock;
  hub?: {
    enabled?: boolean;
    role?: "hub" | "client";
    address?: string;
    port?: number;
    teamName?: string;
    teamToken?: string;
    nickname?: string;
  };
  telemetry?: { enabled?: boolean };
  logging?: { level?: string; detailedView?: boolean };
}

interface EmbeddingMaintenanceStats {
  dimension: number;
  available: boolean;
  totalSlots: number;
  ready: number;
  missing: number;
  dimMismatch: number;
  needsRepair: number;
}

interface EmbeddingMaintenanceRunResult {
  mode: "repair" | "rebuild";
  processed: number;
  updated: number;
  failed: number;
  offset: number;
  nextOffset: number;
  done: boolean;
  statsAfter: EmbeddingMaintenanceStats;
  error?: string;
}

const SECRET_MASKED = (s: string | undefined | null): boolean =>
  !!s && (s === "__memos_secret__" || /^[\s•]+$/.test(s));

const EMBEDDING_PROVIDERS = [
  "local",
  "openai_compatible",
  "gemini",
];

/** Dashed note shown above a model card's fields. */
const HINT_STYLE =
  "font-size:var(--fs-xs);color:var(--fg-muted);margin-bottom:var(--sp-3);padding:var(--sp-2) var(--sp-3);background:var(--bg-canvas);border-radius:var(--radius-sm);border:1px dashed var(--border)";

const LLM_PROVIDERS = [
  "", // inherit from agent
  "openai_compatible",
  "gemini",
  "anthropic",
  "chatgpt",
];

const SKILL_PROVIDERS = [
  "", // inherit from llm
  "openai_compatible",
  "gemini",
  "anthropic",
  "chatgpt",
];

export function SettingsView({ initialTab }: { initialTab?: Tab } = {}) {
  const [tab, setTab] = useState<Tab>(initialTab ?? "models");
  const [config, setConfig] = useState<ResolvedConfig | null>(null);
  const [dirty, setDirty] = useState<Partial<ResolvedConfig>>({});
  const [saving, setSaving] = useState<"idle" | "saving">("idle");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const ctrl = new AbortController();
    api
      .get<ResolvedConfig>("/api/v1/config", { signal: ctrl.signal })
      .then(setConfig)
      .catch(() => setConfig({}));
    return () => ctrl.abort();
  }, []);

  const patch = <K extends keyof ResolvedConfig>(
    key: K,
    partial: Partial<NonNullable<ResolvedConfig[K]>>,
  ) => {
    setDirty((prev) => {
      const existing = (prev[key] as Record<string, unknown>) ?? {};
      return { ...prev, [key]: { ...existing, ...partial } };
    });
  };

  const save = async () => {
    if (Object.keys(dirty).length === 0) return;
    setSaving("saving");
    setError(null);
    try {
      await saveSettingsAndRestart(
        dirty,
        (patch) => api.patch<ResolvedConfig>("/api/v1/config", patch),
        (saved) => {
          // PATCH returns the fully resolved, secret-masked config. Publish it
          // before clearing dirty state so the form never falls back to the
          // stale snapshot captured when this SPA first mounted.
          setConfig(saved);
          setDirty({});
        },
        triggerRestart,
      );
      // For Hermes/generic the page stays; reset the button state.
      setSaving("idle");
    } catch (err) {
      setError((err as Error).message);
      setSaving("idle");
    }
  };

  // Merge the saved config (`config[key]`) with any unsaved edits
  // (`dirty[key]`). Previously this returned whichever side was set,
  // which meant editing a single field (e.g. `model`) hid all other
  // saved fields (`provider`, `endpoint`, `apiKey`) from the card —
  // users were forced to re-enter them. Deep merge preserves saved
  // fields unless explicitly overwritten by the current edit session.
  const get = <K extends keyof ResolvedConfig>(
    key: K,
  ): ResolvedConfig[K] => {
    const base = config?.[key];
    const patchVal = dirty[key];
    if (base === undefined || base === null) return patchVal as ResolvedConfig[K];
    if (patchVal === undefined || patchVal === null) return base;
    if (typeof base === "object" && typeof patchVal === "object") {
      const merged = { ...base, ...(patchVal as object) };
      // Keep local ChatGPT options visible while submitting only edited fields.
      if ("chatgpt" in base && "chatgpt" in patchVal) {
        Object.assign(merged, { chatgpt: { ...base.chatgpt, ...patchVal.chatgpt } });
      }
      return merged as ResolvedConfig[K];
    }
    return patchVal as ResolvedConfig[K];
  };

  return (
    <>
      <div class="view-header">
        <div class="view-header__title">
          <h1>{t("settings.title")}</h1>
        </div>
        <div class="view-header__actions">
          {Object.keys(dirty).length > 0 && (
            <>
              <button
                class="btn btn--ghost btn--sm"
                onClick={() => setDirty({})}
                disabled={saving === "saving"}
              >
                {t("common.reset")}
              </button>
              <button
                class="btn btn--primary btn--sm"
                onClick={save}
                disabled={saving === "saving"}
              >
                <Icon name="check" size={14} />
                {t("settings.saveAndRestart")}
              </button>
            </>
          )}
        </div>
      </div>

      {error && (
        <div class="card" role="alert" style="border-color:var(--danger);margin-bottom:var(--sp-4)">
          <div class="hstack">
            <Icon name="circle-alert" size={16} />
            <span>{error}</span>
          </div>
        </div>
      )}

      <div class="segmented" style="margin-bottom:var(--sp-6)">
        {[
          { v: "models" as Tab, k: "settings.tab.models" as const, icon: "cpu" as const },
          { v: "hub" as Tab, k: "settings.tab.hub" as const, icon: "users" as const },
          { v: "general" as Tab, k: "settings.tab.general" as const, icon: "settings-2" as const },
        ].map((o) => (
          <button
            key={o.v}
            class="segmented__item"
            aria-pressed={tab === o.v}
            onClick={() => setTab(o.v)}
          >
            <Icon name={o.icon} size={14} />
            {t(o.k)}
          </button>
        ))}
      </div>

      {tab === "models" && (
        <ModelsTab
          embedding={(get("embedding") ?? {}) as ProviderBlock}
          llm={(get("llm") ?? {}) as ProviderBlock}
          skillEvolver={(get("skillEvolver") ?? {}) as ProviderBlock}
          onPatchEmbedding={(p) => patch("embedding", p)}
          onPatchLlm={(p) => patch("llm", p)}
          onPatchSkillEvolver={(p) => patch("skillEvolver", p)}
        />
      )}

      {tab === "hub" && (
        <HubTab
          hub={(get("hub") ?? {}) as NonNullable<ResolvedConfig["hub"]>}
          hasUnsavedChanges={!!dirty.hub}
          onPatch={(p) => patch("hub", p)}
        />
      )}

      {tab === "general" && (
        <GeneralTab
          telemetry={(get("telemetry") ?? {}) as NonNullable<ResolvedConfig["telemetry"]>}
          logging={(get("logging") ?? {}) as NonNullable<ResolvedConfig["logging"]>}
          algorithm={(get("algorithm") ?? {}) as AlgorithmBlock}
          onPatchTelemetry={(p) => patch("telemetry", p)}
          onPatchLogging={(p) => patch("logging", p)}
          onPatchAlgorithm={(p) => patch("algorithm", p)}
        />
      )}
    </>
  );
}

// ─── AI Models tab ───────────────────────────────────────────────────────

function ModelsTab({
  embedding,
  llm,
  skillEvolver,
  onPatchEmbedding,
  onPatchLlm,
  onPatchSkillEvolver,
}: {
  embedding: ProviderBlock;
  llm: ProviderBlock;
  skillEvolver: ProviderBlock;
  onPatchEmbedding: (p: Partial<ProviderBlock>) => void;
  onPatchLlm: (p: Partial<ProviderBlock>) => void;
  onPatchSkillEvolver: (p: Partial<ProviderBlock>) => void;
}) {
  return (
    <div class="vstack" style="gap:var(--sp-5)">
      <section
        class="card card--flat"
        style="border-left:3px solid var(--accent)"
      >
        <div class="hstack" style="gap:var(--sp-2);align-items:flex-start">
          <Icon name="info" size={14} style="margin-top:3px;flex-shrink:0;color:var(--accent)" />
          <div>
            <h3
              class="card__title"
              style="font-size:var(--fs-md);margin:0 0 var(--sp-2) 0"
            >
              {t("settings.model.tip.title")}
            </h3>
            <ul style="margin:0;padding-left:18px;font-size:var(--fs-sm);line-height:1.7;color:var(--fg)">
              <li>{t("settings.model.tip.embedding")}</li>
              <li>{t("settings.model.tip.summarizer")}</li>
              <li>{t("settings.model.tip.skillEvolver")}</li>
            </ul>
          </div>
        </div>
      </section>

      <ModelCard
        icon="plug"
        title={t("settings.embedding.title")}
        desc={t("settings.embedding.desc")}
        block={embedding}
        providers={EMBEDDING_PROVIDERS}
        type="embedding"
        onPatch={onPatchEmbedding}
      />

      <ModelCard
        icon="sparkles"
        title={t("settings.summarizer.title")}
        desc={t("settings.summarizer.desc")}
        block={llm}
        providers={LLM_PROVIDERS}
        type="summarizer"
        inheritsLabel={t("settings.summarizer.inherit")}
        onPatch={onPatchLlm}
      />

      <ModelCard
        icon="wand-sparkles"
        title={t("settings.skillEvolver.title")}
        desc={t("settings.skillEvolver.desc")}
        block={skillEvolver}
        providers={SKILL_PROVIDERS}
        type="skillEvolver"
        inheritsLabel={t("settings.skillEvolver.inherit")}
        onPatch={onPatchSkillEvolver}
      />
    </div>
  );
}

// ─── Model card with test button ─────────────────────────────────────────

function ModelCard({
  icon,
  title,
  desc,
  block,
  providers,
  type,
  extra,
  withTemperature,
  inheritsLabel,
  onPatch,
}: {
  icon: "plug" | "sparkles" | "wand-sparkles";
  title: string;
  desc: string;
  block: ProviderBlock;
  providers: string[];
  type: "embedding" | "summarizer" | "skillEvolver";
  extra?: preact.ComponentChildren;
  withTemperature?: boolean;
  inheritsLabel?: string;
  onPatch: (p: Partial<ProviderBlock>) => void;
}) {
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState<
    | { ok: true; latencyMs: number; dimensions?: number; responseChars?: number }
    | { ok: false; error: string }
    | null
  >(null);

  // `block.apiKey` from the server comes back masked as "••••". If we
  // echo that back in the request body it ends up in an HTTP header
  // server-side, and fetch() throws "Cannot convert argument to a
  // ByteString because the character at index 7 has a value of 8226"
  // (U+2022 • bullet) — exactly the crash the user hit after save+reload.
  //
  // The contract is: an empty / all-mask string means "keep using the
  // value already saved on disk"; anything else is a fresh key. The
  // backend /models/test route honours the same convention. We
  // recognise BOTH the historical `••••` mask and the ASCII-safe
  // `__memos_secret__` sentinel that replaced it — either means
  // "user hasn't re-entered the key, ignore it".
  const API_KEY_MASKED = (s: string | undefined | null): boolean =>
    !!s && (s === "__memos_secret__" || /^[\s•]+$/.test(s));
  const sanitizeApiKey = (s: string | undefined | null): string =>
    API_KEY_MASKED(s) ? "" : s ?? "";

  const runTest = async () => {
    setTesting(true);
    setResult(null);
    try {
      const r = await api.post<typeof result>(`/api/v1/models/test`, block.provider === "chatgpt" ? {
        type,
        provider: block.provider,
      } : {
        type,
        provider: block.provider,
        endpoint: block.endpoint,
        model: block.model,
        local: block.local,
        apiKey: sanitizeApiKey(block.apiKey),
      });
      setResult(r);
    } catch (err) {
      const failureKind = await classifyModelTestFailure(
        err,
        () => api.get(`/api/v1/health`),
      );
      const errorMessage = err instanceof Error ? err.message : String(err);
      setResult({
        ok: false,
        error:
          failureKind === "viewer_offline"
            ? t("settings.test.viewerOffline")
            : `${t("settings.test.modelFailed")}: ${errorMessage}`,
      });
    } finally {
      setTesting(false);
    }
  };

  const inherits = (type === "skillEvolver" || type === "summarizer") && !block.provider;
  const isLocal = type === "embedding" && block.provider === "local";
  const isChatGpt = type !== "embedding" && block.provider === "chatgpt";
  const catalog = useChatGptCatalog(isChatGpt ? type : null);
  const modelField = (
    <Field label={t("settings.model")}>
      <input
        class="input"
        type="text"
        value={block.model ?? ""}
        placeholder="e.g. gpt-4o-mini"
        onInput={(e) => onPatch({ model: (e.target as HTMLInputElement).value })}
      />
    </Field>
  );
  const connectionFields = (
    <>
      <Field label={t("settings.endpoint")}>
        <input
          class="input"
          type="url"
          value={block.endpoint ?? ""}
          placeholder="https://api.openai.com/v1"
          onInput={(e) => onPatch({ endpoint: (e.target as HTMLInputElement).value })}
        />
      </Field>
      <Field label={t("settings.apiKey")}>
        <input
          class="input"
          type="password"
          // Don't echo the masked "••••" back into the input — it
          // would ship bullet chars to /models/test and crash fetch
          // with "Cannot convert argument to a ByteString" (the
          // legacy viewer had the same bug until its 3.x rewrite).
          // Empty input = "keep the saved key"; the placeholder
          // makes that state legible.
          value={API_KEY_MASKED(block.apiKey) ? "" : block.apiKey ?? ""}
          placeholder={
            API_KEY_MASKED(block.apiKey) ? t("settings.apiKey.saved") : "sk-…"
          }
          onInput={(e) => onPatch({ apiKey: (e.target as HTMLInputElement).value })}
        />
      </Field>
    </>
  );

  return (
    <section class="card">
      <div class="card__header">
        <div class="hstack">
          <span
            aria-hidden="true"
            style="width:32px;height:32px;display:flex;align-items:center;justify-content:center;border-radius:var(--radius-md);background:var(--accent-soft);color:var(--accent)"
          >
            <Icon name={icon} size={16} />
          </span>
          <div>
            <h3 class="card__title" style="margin:0">{title}</h3>
            <p class="card__subtitle" style="margin:0">{desc}</p>
          </div>
        </div>
        <button
          class="btn btn--sm"
          onClick={runTest}
          disabled={testing || inherits}
          title={inherits ? inheritsLabel : undefined}
        >
          <Icon name={testing ? "loader-2" : "plug"} size={14} class={testing ? "spin" : ""} />
          {testing ? t("common.loading") : isChatGpt ? t("settings.chatgpt.test") : t("settings.test")}
        </button>
      </div>

      {inherits && inheritsLabel && (
        <div style={HINT_STYLE}>
          {inheritsLabel}
        </div>
      )}
      {isLocal && (
        <label class="model-setting-row" style="margin-bottom:var(--sp-4);cursor:pointer">
          <span class="model-setting-copy">
            <strong>{t("settings.embedding.offline")}</strong>
            <span id="embedding-source-hint">
              {block.local?.offline ? t("settings.embedding.offlineHint") : t("settings.embedding.localHint")}
            </span>
          </span>
          <ToggleSwitch
            label={t("settings.embedding.offline")}
            describedBy="embedding-source-hint"
            checked={block.local?.offline ?? false}
            onChange={(offline) => onPatch({ local: { ...block.local, offline } })}
          />
        </label>
      )}
      {isLocal && testing && <div role="status" class="muted">{t("settings.embedding.loading")}</div>}

      <div class="model-setting-grid">
        <Field label={t("settings.provider")}>
          <select
            class="select"
            value={block.provider ?? providers[0]}
            onChange={(e) => {
              setResult(null);
              onPatch({ provider: e.currentTarget.value });
            }}
          >
            {providers.map((p) => (
              <option key={p} value={p}>
                {p === "chatgpt" ? "ChatGPT" : p || "(inherit)"}
              </option>
            ))}
          </select>
        </Field>
        {isChatGpt ? (
          <ChatGptModelSelect
            catalog={catalog}
            value={block.chatgpt?.model ?? ""}
            onChange={(model) => onPatch({ chatgpt: { model } })}
          />
        ) : modelField}
        {!isChatGpt && !isLocal && connectionFields}
        {isLocal && ([
          ["remoteHost", "settings.embedding.remoteHost"],
          ["modelPath", "settings.embedding.modelPath"],
          ["cacheDir", "settings.embedding.cacheDir"],
        ] as const).map(([key, label]) => <Field key={key} label={t(label)}>
          <input class="input" type="text" value={block.local?.[key] ?? ""}
            onInput={(event) => onPatch({ local: { ...block.local, [key]: (event.target as HTMLInputElement).value } })} />
        </Field>)}
        {isLocal && <Field label={t("settings.embedding.loadTimeout")}>
          <input class="input" type="number" min={1} max={3600} step={1} value={(block.local?.loadTimeoutMs ?? 120_000) / 1000}
            onInput={(event) => onPatch({ local: { ...block.local, loadTimeoutMs: Math.min(3600, Math.max(1, Number((event.target as HTMLInputElement).value) || 120)) * 1000 } })} />
        </Field>}
        {type === "embedding" && (
          <Field label={t("settings.embedding.maxInputTokens.label")}>
            <input
              class="input"
              type="number"
              min={0}
              max={1_000_000}
              step={1}
              value={block.maxInputTokens ?? 1_024}
              onInput={(e) =>
                onPatch({
                  maxInputTokens: Math.max(
                    0,
                    Math.floor(Number((e.target as HTMLInputElement).value) || 0),
                  ),
                })}
            />
            <span class="muted" style="font-size:var(--fs-2xs)">
              {t("settings.embedding.maxInputTokens.hint")}
            </span>
          </Field>
        )}
        {type === "embedding" && (
          <Field label={t("settings.embedding.providerBatchSize.label")}>
            <input
              class="input"
              type="number"
              min={1}
              max={256}
              step={1}
              value={block.batchSize ?? 32}
              onInput={(e) =>
                onPatch({
                  batchSize: Math.max(
                    1,
                    Math.min(
                      256,
                      Math.floor(Number((e.target as HTMLInputElement).value) || 1),
                    ),
                  ),
                })}
            />
            <span class="muted" style="font-size:var(--fs-2xs)">
              {t("settings.embedding.providerBatchSize.hint")}
            </span>
          </Field>
        )}
        {withTemperature && (
          <Field label={t("settings.temperature")}>
            <input
              class="input"
              type="number"
              step={0.1}
              min={0}
              max={2}
              value={block.temperature ?? 0}
              onInput={(e) =>
                onPatch({
                  temperature: Number((e.target as HTMLInputElement).value) || 0,
                })
              }
            />
          </Field>
        )}
        {extra}
      </div>

      {isChatGpt && (
        <>
          <ChatGptSignIn type={type} state={catalog.state} onStart={() => setResult(null)} />
          {block.chatgpt?.fallback !== false && (
            <details class="chatgpt-fallback">
              <summary>{t("settings.chatgpt.fallback")}</summary>
              {type === "skillEvolver" && <p>{t("settings.chatgpt.inherit")}</p>}
              <div class="model-setting-grid">
                {modelField}
                {connectionFields}
              </div>
            </details>
          )}
        </>
      )}

      {result && (
        <div
          class="hstack"
          style={`margin-top:var(--sp-3);padding:var(--sp-2) var(--sp-3);border-radius:var(--radius-sm);background:${
            result.ok ? "var(--success-soft)" : "var(--danger-soft)"
          };color:${result.ok ? "var(--success)" : "var(--danger)"}`}
        >
          <Icon name={result.ok ? "check" : "circle-alert"} size={14} />
          {result.ok ? (
            <>
              <span style="font-weight:var(--fw-semi)">
                {t("settings.test.ok")}
              </span>
              <span class="muted" style="font-size:var(--fs-xs)">
                {result.latencyMs}ms
                {result.dimensions != null ? ` · dim ${result.dimensions}` : ""}
                {result.responseChars != null ? ` · ${result.responseChars} chars` : ""}
              </span>
            </>
          ) : (
            <span style="font-weight:var(--fw-semi)">{result.error}</span>
          )}
        </div>
      )}

      {type === "embedding" && <EmbeddingMaintenancePanel />}
    </section>
  );
}

function EmbeddingMaintenancePanel() {
  const [stats, setStats] = useState<EmbeddingMaintenanceStats | null>(null);
  const [running, setRunning] = useState<"repair" | "rebuild" | null>(null);
  const [status, setStatus] = useState<{ kind: "ok" | "error" | "muted"; text: string } | null>(null);

  const refresh = async () => {
    try {
      setStats(await api.get<EmbeddingMaintenanceStats>("/api/v1/embeddings/maintenance"));
    } catch (err) {
      setStatus({ kind: "error", text: (err as Error).message });
    }
  };

  useEffect(() => {
    void refresh();
  }, []);

  const run = async (mode: "repair" | "rebuild") => {
    setRunning(mode);
    setStatus({ kind: "muted", text: t("settings.embedding.rebuild.running") });
    let offset = 0;
    let updated = 0;
    let failed = 0;
    try {
      for (;;) {
        const r = await api.post<EmbeddingMaintenanceRunResult>(
          "/api/v1/embeddings/rebuild",
          { mode, offset },
        );
        updated += r.updated;
        failed += r.failed;
        offset = r.nextOffset;
        setStats(r.statsAfter);
        setStatus({
          kind: "muted",
          text: t("settings.embedding.rebuild.progress", {
            updated,
            failed,
            remaining: r.statsAfter.needsRepair,
          }),
        });
        if (r.error) {
          setStatus({ kind: "error", text: r.error });
          break;
        }
        if (r.done) {
          setStatus({
            kind: failed > 0 ? "error" : "ok",
            text: t("settings.embedding.rebuild.done", { updated, failed }),
          });
          break;
        }
      }
    } catch (err) {
      setStatus({ kind: "error", text: (err as Error).message });
    } finally {
      setRunning(null);
      void refresh();
    }
  };

  const healthText = stats
    ? t("settings.embedding.maintenance.stats", {
        ready: stats.ready,
        total: stats.totalSlots,
        missing: stats.missing,
        mismatch: stats.dimMismatch,
        dim: stats.dimension,
      })
    : t("common.loading");
  const disabled = !!running || stats?.available === false;

  return (
    <div
      style="margin-top:var(--sp-4);padding:var(--sp-3);border:1px solid var(--border);border-radius:var(--radius-md);background:var(--bg-canvas)"
    >
      <div class="hstack" style="justify-content:space-between;gap:var(--sp-3);align-items:flex-start;flex-wrap:wrap">
        <div>
          <div style="font-weight:var(--fw-semi);font-size:var(--fs-sm)">
            {t("settings.embedding.maintenance.title")}
          </div>
          <div class="muted" style="font-size:var(--fs-xs);margin-top:2px">
            {healthText}
          </div>
        </div>
        <div class="hstack" style="gap:var(--sp-2);flex-wrap:wrap">
          <button class="btn btn--sm" onClick={() => void refresh()} disabled={!!running}>
            <Icon name="refresh-cw" size={14} />
            {t("common.refresh")}
          </button>
          <button class="btn btn--sm" onClick={() => void run("repair")} disabled={disabled || stats?.needsRepair === 0}>
            <Icon name={running === "repair" ? "loader-2" : "plug"} size={14} class={running === "repair" ? "spin" : ""} />
            {t("settings.embedding.repair")}
          </button>
          <button class="btn btn--primary btn--sm" onClick={() => void run("rebuild")} disabled={disabled || stats?.totalSlots === 0}>
            <Icon name={running === "rebuild" ? "loader-2" : "refresh-cw"} size={14} class={running === "rebuild" ? "spin" : ""} />
            {t("settings.embedding.rebuild")}
          </button>
        </div>
      </div>
      {stats?.available === false && (
        <div class="muted" style="font-size:var(--fs-xs);margin-top:var(--sp-2)">
          {t("settings.embedding.maintenance.unavailable")}
        </div>
      )}
      {status && (
        <div
          role="status"
          style={`margin-top:var(--sp-2);font-size:var(--fs-xs);color:${
            status.kind === "ok"
              ? "var(--success)"
              : status.kind === "error"
                ? "var(--danger)"
                : "var(--fg-muted)"
          }`}
        >
          {status.text}
        </div>
      )}
    </div>
  );
}

// ─── Hub tab ─────────────────────────────────────────────────────────────

function HubTab({
  hub,
  hasUnsavedChanges,
  onPatch,
}: {
  hub: NonNullable<ResolvedConfig["hub"]>;
  hasUnsavedChanges: boolean;
  onPatch: (p: Partial<NonNullable<ResolvedConfig["hub"]>>) => void;
}) {
  return (
    <div class="card">
      <div class="hstack" style="justify-content:space-between;margin-bottom:var(--sp-4)">
        <div>
          <h3 class="card__title">{t("settings.hub.enabled")}</h3>
          <p class="card__subtitle">
            {t("settings.hub.subtitle")}
          </p>
        </div>
        <ToggleSwitch
          checked={!!hub.enabled}
          onChange={(v) => onPatch({ enabled: v })}
        />
      </div>

      {hub.enabled && (
        <>
          <div
            style="margin-bottom:var(--sp-4);padding:var(--sp-3);border:1px solid var(--border);border-left:3px solid var(--accent);border-radius:var(--radius-md);background:var(--bg-canvas)"
          >
            <div class="hstack" style="gap:var(--sp-2);align-items:flex-start">
              <Icon name="info" size={14} style="margin-top:3px;color:var(--accent);flex-shrink:0" />
              <div style="font-size:var(--fs-sm);line-height:1.7">
                <div style="font-weight:var(--fw-semi);margin-bottom:4px">
                  {hub.role === "hub" ? t("settings.hub.mode.hub.title") : t("settings.hub.mode.client.title")}
                </div>
                <div class="muted">
                  {hub.role === "hub" ? t("settings.hub.mode.hub.desc") : t("settings.hub.mode.client.desc")}
                </div>
              </div>
            </div>
          </div>

          <div
            style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:var(--sp-4)"
          >
            <Field label={t("settings.hub.role")}>
              <div class="segmented">
                {(["hub", "client"] as const).map((r) => (
                  <button
                    key={r}
                    class="segmented__item"
                    aria-pressed={hub.role === r}
                    onClick={() => onPatch({ role: r })}
                  >
                    {t(`settings.hub.role.${r}` as "settings.hub.role.hub")}
                  </button>
                ))}
              </div>
            </Field>

            {hub.role === "client" && (
              <Field label={t("settings.hub.address")}>
                <input
                  class="input"
                  type="url"
                  value={hub.address ?? ""}
                  placeholder="http://10.0.0.12:18912"
                  onInput={(e) =>
                    onPatch({ address: (e.target as HTMLInputElement).value })
                  }
                />
              </Field>
            )}

            {hub.role === "hub" && (
              <Field label={t("settings.hub.teamName")}>
                <input
                  class="input"
                  type="text"
                  value={hub.teamName ?? ""}
                  placeholder="MemOS Team"
                  onInput={(e) =>
                    onPatch({ teamName: (e.target as HTMLInputElement).value })
                  }
                />
              </Field>
            )}

            {hub.role === "hub" && (
              <Field label={t("settings.hub.port")}>
                <input
                  class="input"
                  type="number"
                  min={1}
                  max={65535}
                  value={hub.port ?? 18912}
                  onInput={(e) =>
                    onPatch({ port: Number((e.target as HTMLInputElement).value) || 18912 })
                  }
                />
              </Field>
            )}

            {hub.role === "client" && (
              <Field label={t("settings.hub.nickname")}>
                <input
                  class="input"
                  type="text"
                  value={hub.nickname ?? ""}
                  placeholder={t("settings.hub.nickname.placeholder")}
                  onInput={(e) =>
                    onPatch({ nickname: (e.target as HTMLInputElement).value })
                  }
                />
              </Field>
            )}

            <Field label={t("settings.hub.teamToken")}>
              <input
                class="input"
                type="password"
                value={SECRET_MASKED(hub.teamToken) ? "" : hub.teamToken ?? ""}
                placeholder={
                  SECRET_MASKED(hub.teamToken)
                    ? t("settings.apiKey.saved")
                    : t("settings.hub.teamToken.placeholder")
                }
                onInput={(e) =>
                  onPatch({ teamToken: (e.target as HTMLInputElement).value })
                }
              />
            </Field>

          </div>
        </>
      )}

      {hub.enabled && (
        <div style="margin-top:var(--sp-5);padding-top:var(--sp-4);border-top:1px solid var(--border)">
          <h4
            class="card__title"
            style="font-size:var(--fs-md);margin-bottom:var(--sp-3)"
          >
            {hub.role === "hub" ? t("settings.hub.admin") : t("settings.hub.status")}
          </h4>
          <HubAdminPanel hasUnsavedHubChanges={hasUnsavedChanges} />
        </div>
      )}
    </div>
  );
}

// ─── General tab (merged Account + General) ─────────────────────────

function GeneralTab({
  telemetry,
  logging,
  algorithm,
  onPatchTelemetry,
  onPatchLogging,
  onPatchAlgorithm,
}: {
  telemetry: NonNullable<ResolvedConfig["telemetry"]>;
  logging: NonNullable<ResolvedConfig["logging"]>;
  algorithm: AlgorithmBlock;
  onPatchTelemetry: (
    p: Partial<NonNullable<ResolvedConfig["telemetry"]>>,
  ) => void;
  onPatchLogging: (
    p: Partial<NonNullable<ResolvedConfig["logging"]>>,
  ) => void;
  onPatchAlgorithm: (p: Partial<AlgorithmBlock>) => void;
}) {
  return (
    <div class="vstack" style="gap:var(--sp-4)">
      <section class="card">
        <div class="card__header" style="margin-bottom:var(--sp-3)">
          <h3 class="card__title">{t("settings.general.lang")}</h3>
        </div>
        <div class="segmented">
          <button
            class="segmented__item"
            aria-pressed={locale.value === "en"}
            onClick={() => setLocale("en")}
          >
            English
          </button>
          <button
            class="segmented__item"
            aria-pressed={locale.value === "zh"}
            onClick={() => setLocale("zh")}
          >
            中文
          </button>
        </div>
      </section>

      <section class="card">
        <div class="card__header" style="margin-bottom:var(--sp-3)">
          <h3 class="card__title">{t("settings.general.theme")}</h3>
        </div>
        <div class="segmented">
          {[
            { v: "auto" as const, k: "settings.general.theme.auto" as const, icon: "monitor" as const },
            { v: "light" as const, k: "settings.general.theme.light" as const, icon: "sun" as const },
            { v: "dark" as const, k: "settings.general.theme.dark" as const, icon: "moon" as const },
          ].map((opt) => (
            <button
              key={opt.v}
              class="segmented__item"
              aria-pressed={theme.value === opt.v}
              onClick={() => setTheme(opt.v)}
            >
              <Icon name={opt.icon} size={14} />
              {t(opt.k)}
            </button>
          ))}
        </div>
      </section>

      <section class="card">
        <div class="hstack" style="justify-content:space-between;margin-bottom:var(--sp-2)">
          <div>
            <h3 class="card__title">{t("settings.general.lightweightMemory")}</h3>
            <p class="card__subtitle">{t("settings.general.lightweightMemory.desc")}</p>
          </div>
          <ToggleSwitch
            checked={algorithm.lightweightMemory?.enabled === false}
            onChange={(v) => onPatchAlgorithm({ lightweightMemory: { enabled: !v } })}
          />
        </div>
      </section>

      <section class="card">
        <div class="hstack" style="justify-content:space-between;margin-bottom:var(--sp-2)">
          <div>
            <h3 class="card__title">{t("settings.general.crossSessionRecall")}</h3>
            <p class="card__subtitle">{t("settings.general.crossSessionRecall.desc")}</p>
          </div>
          <ToggleSwitch
            checked={(algorithm.retrieval?.recallScope ?? "session") === "profile"}
            onChange={(v) => onPatchAlgorithm({ retrieval: { recallScope: v ? "profile" : "session" } })}
          />
        </div>
      </section>

      <section class="card">
        <div class="hstack" style="justify-content:space-between;margin-bottom:var(--sp-2)">
          <div>
            <h3 class="card__title">{t("settings.general.detailedLogs")}</h3>
            <p class="card__subtitle">{t("settings.general.detailedLogs.desc")}</p>
          </div>
          <ToggleSwitch
            checked={!!logging.detailedView}
            onChange={(v) => onPatchLogging({ detailedView: v })}
          />
        </div>
      </section>

      <section class="card">
        <div class="hstack" style="justify-content:space-between;margin-bottom:var(--sp-2)">
          <div>
            <h3 class="card__title">{t("settings.general.telemetry")}</h3>
            <p class="card__subtitle">{t("settings.general.telemetry.desc")}</p>
          </div>
          <ToggleSwitch
            checked={!!telemetry.enabled}
            onChange={(v) => onPatchTelemetry({ enabled: v })}
          />
        </div>
      </section>

      <AccountSection />

      {(health.value?.agent === "openclaw" || health.value?.agent === "hermes") && (
        <DangerZoneSection />
      )}
    </div>
  );
}

function AccountSection() {
  // Password protection is one-way (can't be disabled from settings —
  // only reset back to the initial setup screen). This section offers
  // two actions: "Logout" (keeps password, clears session) and
  // "Reset password" (deletes `.auth.json` then logs out, so the next
  // visit lands on the setup screen).
  const [status, setStatus] = useState<{ enabled: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmingReset, setConfirmingReset] = useState(false);

  useEffect(() => {
    api
      .get<{ enabled: boolean }>("/api/v1/auth/status")
      .then(setStatus)
      .catch(() => setStatus({ enabled: false }));
  }, []);

  const logout = async () => {
    setBusy(true);
    try { await api.post("/api/v1/auth/logout", {}); location.reload(); }
    finally { setBusy(false); }
  };

  const resetPassword = async () => {
    setBusy(true);
    try {
      await api.post("/api/v1/auth/reset", {});
      location.reload();
    } catch {
      setBusy(false);
      setConfirmingReset(false);
    }
  };

  if (!status?.enabled) return null;

  return (
    <>
      <section class="card">
        <div class="card__header">
          <div>
            <h3 class="card__title">{t("settings.account.protection")}</h3>
          </div>
        </div>
        {/*
         * Action order: reset-password on the LEFT (the routine
         * operator action), logout on the RIGHT (the terminal /
         * destructive one — visually anchored where the "primary
         * decisive" slot is). Mirrors the placement users expect from
         * Gmail-style "change password | sign out" rows.
         */}
        <div class="hstack" style="gap:var(--sp-3)">
          <button
            class="btn btn--ghost btn--sm"
            onClick={() => setConfirmingReset(true)}
            disabled={busy}
          >
            <Icon name="key-round" size={14} />
            {t("settings.account.resetPassword")}
          </button>
          <button class="btn btn--danger btn--sm" onClick={logout} disabled={busy}>
            <Icon name={busy ? "loader-2" : "log-out"} size={14} class={busy ? "spin" : ""} />
            {t("settings.account.logout")}
          </button>
        </div>
      </section>

      {confirmingReset && (
        <div
          class="modal-backdrop"
          onClick={() => { if (!busy) setConfirmingReset(false); }}
        >
          <div
            class="modal"
            role="dialog"
            aria-modal="true"
            onClick={(e) => e.stopPropagation()}
          >
            <div class="modal__header">
              <div class="hstack" style="gap:var(--sp-2);align-items:center">
                <Icon name="key-round" size={18} style="color:var(--accent)" />
                <h3 class="modal__title" style="margin:0">
                  {t("settings.account.resetPassword")}
                </h3>
              </div>
            </div>
            <div class="modal__body">
              <p style="margin:0;font-size:var(--fs-sm);line-height:1.6">
                {t("settings.account.resetConfirm")}
              </p>
            </div>
            <div class="modal__footer">
              <button
                class="btn btn--ghost btn--sm"
                onClick={() => setConfirmingReset(false)}
                disabled={busy}
              >
                {t("common.cancel")}
              </button>
              <button
                class="btn btn--danger btn--sm"
                onClick={resetPassword}
                disabled={busy}
              >
                <Icon
                  name={busy ? "loader-2" : "refresh-cw"}
                  size={14}
                  class={busy ? "spin" : ""}
                />
                {t("settings.account.resetConfirmBtn")}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}

function DangerZoneSection() {
  const [confirming, setConfirming] = useState(false);
  const [clearing, setClearing] = useState(false);

  const clearAllData = async () => {
    setClearing(true);
    beginClearData();
    try {
      // The server wipes SQLite + cleanly tears down its core; the
      // next agent boot will recreate an empty DB. We don't try to
      // restart the agent process from here — the toast tells the
      // user to do it manually (see `stores/restart.ts` for why).
      const response = await api.post<ClearDataResponse>("/api/v1/admin/clear-data", {});
      setConfirming(false);
      setClearing(false);
      await triggerCleared(response);
    } catch {
      setClearing(false);
      setConfirming(false);
      markClearResultUnknown();
    }
  };

  return (
    <>
      <section class="card" style="border-color:var(--red)">
        <div class="card__header">
          <div>
            <h3 class="card__title" style="color:var(--red)">{t("settings.danger.title")}</h3>
            <p class="card__subtitle">{t("settings.danger.desc")}</p>
          </div>
        </div>
        <button class="btn btn--danger btn--sm" onClick={() => setConfirming(true)}>
          <Icon name="trash-2" size={14} />
          {t("settings.danger.clearAll")}
        </button>
      </section>

      {confirming && (
        <div
          class="modal-backdrop"
          onClick={() => { if (!clearing) setConfirming(false); }}
        >
          <div
            class="modal"
            role="dialog"
            aria-modal="true"
            onClick={(e) => e.stopPropagation()}
          >
            <div class="modal__header">
              <div class="hstack" style="gap:var(--sp-2);align-items:center">
                <Icon name="circle-alert" size={18} style="color:var(--red)" />
                <h3 class="modal__title" style="color:var(--red);margin:0">
                  {t("settings.danger.clearAll")}
                </h3>
              </div>
            </div>
            <div class="modal__body">
              <p style="margin:0;font-size:var(--fs-sm);line-height:1.6">
                {t("settings.danger.confirm")}
              </p>
            </div>
            <div class="modal__footer">
              <button
                class="btn btn--ghost btn--sm"
                onClick={() => setConfirming(false)}
                disabled={clearing}
              >
                {t("common.cancel")}
              </button>
              <button
                class="btn btn--danger btn--sm"
                onClick={clearAllData}
                disabled={clearing}
              >
                <Icon
                  name={clearing ? "loader-2" : "trash-2"}
                  size={14}
                  class={clearing ? "spin" : ""}
                />
                {t("settings.danger.confirmBtn")}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}

// ─── Small helpers ───────────────────────────────────────────────────────

function Field({
  label,
  children,
}: {
  label: string;
  children: preact.ComponentChildren;
}) {
  return (
    <label style="display:flex;flex-direction:column;gap:6px">
      <span style="font-size:var(--fs-xs);color:var(--fg-muted);font-weight:var(--fw-med)">
        {label}
      </span>
      {children}
    </label>
  );
}

function ToggleSwitch({
  checked,
  label,
  describedBy,
  onChange,
}: {
  checked: boolean;
  label?: string;
  describedBy?: string;
  onChange: (v: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-label={label}
      aria-describedby={describedBy}
      aria-checked={checked}
      onClick={() => onChange(!checked)}
      style={`
        position:relative;width:40px;height:22px;border-radius:999px;
        background:${checked ? "var(--accent)" : "var(--border-strong)"};
        border:none;cursor:pointer;transition:background var(--dur-xs);flex-shrink:0
      `}
    >
      <span
        aria-hidden="true"
        style={`
          position:absolute;left:${checked ? "20px" : "2px"};top:2px;
          width:18px;height:18px;border-radius:999px;background:#fff;
          transition:left var(--dur-xs) var(--ease-out);
          box-shadow:0 1px 3px rgba(0,0,0,0.25)
        `}
      />
    </button>
  );
}
