import { signal } from "@preact/signals";
import { useEffect, useRef, useState } from "preact/hooks";
import { api, ApiError } from "../api/client";
import { t } from "../stores/i18n";
import { Icon } from "./Icon";
import { loadChatGptCatalog, type ChatGptCatalog as Catalog, type ChatGptSlot as Slot } from "../chatgpt-models";


type LoginFailure = "denied" | "missing_scope" | "timeout" | "failed" | "local_only" | "login_pending";
type LoginResponse = { ok: true; newRegistration: boolean } | { ok: false; reason: LoginFailure };

// The slots usually share credentials, but can have distinct files. Recheck
// each slot after a sign-in rather than assuming they now use the same grant.
const revision = signal(0);
const active = signal<Slot | null>(null);

export function useChatGptCatalog(type: Slot | null) {
  const [catalog, setCatalog] = useState<Catalog>({ state: "checking", models: [] });
  const [retry, setRetry] = useState(0);
  const version = revision.value;

  useEffect(() => {
    if (!type) return;
    const ctrl = new AbortController();
    void loadChatGptCatalog(type, ctrl.signal, setCatalog);
    return () => ctrl.abort();
  }, [type, version, retry]);

  return { ...catalog, reload: () => setRetry(n => n + 1) };
}

export function ChatGptSignIn({ type, state, onStart }: {
  type: Slot;
  state: Catalog["state"];
  onStart: () => void;
}) {
  const signedIn = state === "ready" || state === "loading" || state === "failed";
  const [error, setError] = useState<LoginFailure | null>(null);
  const attempt = useRef<AbortController | null>(null);
  const welcome = useRef<HTMLDialogElement>(null);
  const pending = active.value === type;
  const version = revision.value;
  useEffect(() => { setError(null); }, [version]);
  useEffect(() => () => attempt.current?.abort(), []);

  const login = async () => {
    if (active.value) return;
    const ctrl = new AbortController();
    attempt.current = ctrl;
    active.value = type;
    onStart();
    setError(null);
    try {
      const result = await api.post<LoginResponse>("/api/v1/models/chatgpt/login", { type }, { signal: ctrl.signal });
      if (ctrl.signal.aborted) return;
      if (!result.ok) {
        setError(result.reason);
        return;
      }
      revision.value++;
      if (result.newRegistration) welcome.current?.showModal();
    } catch (err) {
      if (!ctrl.signal.aborted) {
        setError(err instanceof ApiError && (err.code === "local_only" || err.code === "login_pending")
          ? err.code : "failed");
      }
    } finally {
      attempt.current = null;
      active.value = null;
    }
  };

  return (
    <>
      <div class="model-setting-row chatgpt-login">
        <div class="model-setting-copy" role="status">
          <strong class="hstack" style={signedIn && !pending ? "color:var(--success)" : undefined}>
            {pending ? <Icon name="loader-2" class="spin" size={15} /> : signedIn && <Icon name="check" size={15} />}
            {pending ? t("settings.chatgpt.waiting") : signedIn ? t("settings.chatgpt.connected") : t("settings.chatgpt.account")}
          </strong>
          <span>{pending ? t("settings.chatgpt.waitHint") : t("settings.chatgpt.hint")}</span>
          {state === "local_only" && <span role="alert">{t("settings.chatgpt.local_only")}</span>}
          {error && <span role="alert" style="color:var(--danger)">{t(`settings.chatgpt.${error}`)}</span>}
        </div>
        {pending ? (
          <button class="btn" type="button" onClick={() => attempt.current?.abort()}>{t("common.cancel")}</button>
        ) : (
          <button
            class={signedIn ? "btn btn--sm" : "btn chatgpt-login__button"}
            type="button"
            disabled={state === "checking" || !!active.value || state === "local_only"}
            onClick={login}
          >
            {state === "checking" ? t("common.loading") : signedIn ? t("settings.chatgpt.again") : t("settings.chatgpt.login")}
          </button>
        )}
      </div>
      <dialog class="chatgpt-welcome" ref={welcome} aria-label={t("settings.chatgpt.connected")}>
        <h3 class="card__title">{t("settings.chatgpt.connected")}</h3>
        <p>{t("settings.chatgpt.welcome")}</p>
        <button class="btn btn--primary" type="button" onClick={() => welcome.current?.close()}>
          {t("settings.chatgpt.gotIt")}
        </button>
      </dialog>
    </>
  );
}

export function ChatGptModelSelect({ catalog, value, onChange }: {
  catalog: ReturnType<typeof useChatGptCatalog>;
  value: string;
  onChange: (slug: string) => void;
}) {
  const { models, state, reload } = catalog;
  const loading = state === "checking" || state === "loading";
  const signedOut = state === "signed_out" || state === "local_only";
  const unlisted = value && !models.some(m => m.slug === value);
  const [manual, setManual] = useState(false);
  const notice = state === "failed" || state === "unknown" ? t("settings.chatgpt.listFailed")
    : state !== "ready" ? null
    : !models.length ? t("settings.chatgpt.empty")
    : unlisted ? t("settings.chatgpt.unlisted") : null;
  const first = models[0];
  const automatic = loading ? t("common.loading") : signedOut ? t("settings.chatgpt.signInToList")
    : first ? t("settings.chatgpt.autoModel", { name: first.displayName || first.slug })
    : t("settings.chatgpt.auto");
  const label = t("settings.chatgpt.model");
  const action = manual ? t("settings.chatgpt.backToList") : t("settings.chatgpt.refresh");
  return (
    <div class="chatgpt-model">
      <span class="chatgpt-model__label">{label}</span>
      <div class="hstack">
        {manual ? (
          <input class="input" aria-label={label} type="text" value={value} placeholder={t("settings.chatgpt.auto")}
            onInput={(event) => onChange(event.currentTarget.value)} />
        ) : (
          <select class="select" aria-label={label} aria-busy={loading} disabled={loading} value={value}
            onChange={(event) => {
              const select = event.currentTarget;
              if (select.selectedOptions[0]?.dataset.manual) {
                select.value = value;
                setManual(true);
              } else onChange(select.value);
            }}>
            <option value="">{automatic}</option>
            {unlisted && <option value={value}>{value}</option>}
            {models.map(({ slug, displayName }) => (
              <option key={slug} value={slug}>
                {displayName && displayName !== slug ? displayName + " · " + slug : slug}
              </option>
            ))}
            <option data-manual="true">{t("settings.chatgpt.manual")}</option>
          </select>
        )}
        <button type="button" class="btn btn--icon" aria-label={action} title={action}
          disabled={!manual && (loading || state === "local_only")} onClick={() => manual ? setManual(false) : reload()}>
          <Icon name={manual ? "chevron-down" : "refresh-cw"} size={15} class={loading && !manual ? "spin" : ""} />
        </button>
      </div>
      {!manual && notice && <span role="status" class="muted">{notice}</span>}
    </div>
  );
}
