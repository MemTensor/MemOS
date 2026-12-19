/**
 * `LlmClient` — the only surface the rest of `core/` sees.
 *
 * Responsibilities:
 *   - Pick a provider from config.
 *   - Normalize `string | LlmMessage[]` inputs.
 *   - Inject JSON-mode system hints when the provider has no native mode.
 *   - Parse JSON output with `parseLlmJson` + optional schema validation,
 *     with a small (default 1) malformed-retry budget.
 *   - Host fallback: when the primary provider throws LLM_UNAVAILABLE /
 *     LLM_RATE_LIMITED / LLM_TIMEOUT and `config.fallbackToHost=true` AND
 *     the adapter has registered a `HostLlmBridge`, retry once via host.
 *   - Structured audit via `log.llm({...})` for every successful call.
 *   - Stream: provider-native when available, otherwise wrap `complete` in a
 *     single-chunk iterable so call sites don't have to branch.
 */

import { ERROR_CODES, MemosError } from "../../agent-contract/errors.js";
import { rootLogger } from "../logger/index.js";
import type { Logger } from "../logger/types.js";
import { extractRetryDiagnostics } from "../util/retry-after.js";
import { getHostLlmBridge } from "./host-bridge.js";
import { buildJsonSystemHint, parseLlmJson } from "./json-mode.js";
import { AnthropicLlmProvider } from "./providers/anthropic.js";
import { BedrockLlmProvider } from "./providers/bedrock.js";
import { ChatGptLlmProvider } from "./providers/chatgpt.js";
import { GeminiLlmProvider } from "./providers/gemini.js";
import { HostLlmProvider } from "./providers/host.js";
import { LocalOnlyLlmProvider } from "./providers/local-only.js";
import { OpenAiLlmProvider } from "./providers/openai.js";
import type {
  LlmCallOptions,
  LlmClient,
  LlmClientStats,
  LlmCompleteJsonOptions,
  LlmCompletion,
  LlmConfig,
  LlmJsonCompletion,
  LlmMessage,
  LlmProvider,
  LlmProviderCtx,
  LlmProviderLogger,
  LlmProviderName,
  LlmStreamChunk,
  ProviderCallInput,
  ProviderCompletion,
  ProviderRouting,
} from "./types.js";

const DEFAULT_MAX_TOKENS = 1024;
/**
 * When a JSON completion stops with `finishReason: "length"`, retrying at the
 * same `maxTokens` truncates at the same point. Thinking models share one
 * budget between hidden reasoning and the answer, so a small budget can come
 * back as an empty 200 OK. The retry therefore grows the budget (never shrinks
 * it) up to this ceiling. The ceiling sits above the 4096 default that
 * dedicated clients such as `l3Llm` / `skillEvolver` use, so their retries can
 * still grow.
 */
const LENGTH_RETRY_MIN_TOKENS = 1024;
const LENGTH_RETRY_MAX_TOKENS = 8192;
const LENGTH_RETRY_GROWTH = 4;

export function nextLengthRetryMaxTokens(current: number | undefined): number {
  const base = current ?? DEFAULT_MAX_TOKENS;
  const grown = Math.min(
    Math.max(base * LENGTH_RETRY_GROWTH, LENGTH_RETRY_MIN_TOKENS),
    LENGTH_RETRY_MAX_TOKENS,
  );
  return Math.max(base, grown);
}

// ─── Factory ─────────────────────────────────────────────────────────────────

export function createLlmClient(config: LlmConfig): LlmClient {
  const provider = makeProviderFor(config.provider);
  return createLlmClientWithProvider(config, provider);
}

export function createLlmClientWithProvider(
  config: LlmConfig,
  provider: LlmProvider,
): LlmClient {
  const facadeLog = rootLogger.child({ channel: "llm" });
  const providerChannel = `llm.${provider.name}` as const;
  const providerLog = rootLogger.child({ channel: providerChannel });
  const jsonLog = rootLogger.child({ channel: "llm.json" });
  // ChatGPT reserves the top-level model for the compatible fallback.
  const primaryModel = provider.name === "chatgpt" ? config.chatgpt?.model?.trim() || "auto" : config.model;
  const hostFallbackEnabled = config.fallbackToHost && provider.name !== "host" &&
    !(provider.name === "chatgpt" && config.chatgpt?.fallback === false);

  let requests = 0;
  let hostFallbacks = 0;
  let failures = 0;
  let retries = 0;
  let totalPromptTokens = 0;
  let totalCompletionTokens = 0;
  let lastOkAt: number | null = null;
  let lastFallbackAt: number | null = null;
  let lastError: { at: number; message: string } | null = null;

  // ─── Circuit breaker state (issue #1897) ─────────────────────────────────
  // Per-client breaker that trips on terminal provider errors (401/402/403,
  // "insufficient balance", "invalid api key", "unauthorized", "account
  // suspended", "billing"). Short-circuits subsequent calls inside the
  // facade so the broken provider is not contacted again until cool-down
  // elapses. Half-open: the next call after `circuitOpenUntil` probes the
  // provider; success closes the breaker, terminal failure re-opens it.
  const breakerCfg = config.circuitBreaker ?? {};
  const breakerEnabled = breakerCfg.enabled !== false;
  const breakerCooldownMs = Math.max(30_000, breakerCfg.cooldownMs ?? 300_000);
  const breakerIsTerminal = breakerCfg.isTerminal ?? defaultIsTerminal;
  const breakerNow = breakerCfg.now ?? Date.now;
  let circuitOpenUntil: number | null = null;
  let circuitOpenedReason: string | null = null;
  let lastCircuitOpenStatusAt: number | null = null;

  function breakerIsOpen(): boolean {
    if (!breakerEnabled) return false;
    if (circuitOpenUntil === null) return false;
    if (breakerNow() >= circuitOpenUntil) {
      // Cool-down elapsed → transition to half-open. We do NOT clear
      // `circuitOpenUntil` yet so the very first probe attempt that
      // races with the cool-down boundary doesn't fall through to "no
      // breaker" twice. The next call's success/failure handler resets
      // or re-opens the breaker explicitly.
      return false;
    }
    return true;
  }

  function breakerTrip(err: unknown): void {
    if (!breakerEnabled) return;
    circuitOpenUntil = breakerNow() + breakerCooldownMs;
    circuitOpenedReason = summarizeErrMessage(err);
    // Reset the coalescer so the first suppressed call after a fresh
    // trip always emits a `circuit_open` row.
    lastCircuitOpenStatusAt = null;
    facadeLog.warn("circuit_breaker.trip", {
      provider: provider.name,
      model: primaryModel,
      until: circuitOpenUntil,
      reason: circuitOpenedReason,
    });
  }

  function breakerRecordSuccess(): void {
    if (!breakerEnabled) return;
    if (circuitOpenUntil !== null) {
      facadeLog.info("circuit_breaker.close", {
        provider: provider.name,
        model: primaryModel,
      });
    }
    circuitOpenUntil = null;
    circuitOpenedReason = null;
    lastCircuitOpenStatusAt = null;
  }

  /**
   * Emit a coalesced `circuit_open` audit row. At most one row per
   * `cooldownMs/12` window per client — bounds audit-row spam while
   * still surfacing the suppressed-call event in the Logs viewer.
   * The first suppressed call after a fresh trip always emits.
   */
  function maybeEmitCircuitOpenStatus(opts: LlmCallOptions | undefined, op: string): void {
    if (!config.onStatus) return;
    const at = breakerNow();
    const coalesceWindow = Math.max(5_000, Math.floor(breakerCooldownMs / 12));
    if (
      lastCircuitOpenStatusAt !== null &&
      at - lastCircuitOpenStatusAt < coalesceWindow
    ) {
      return;
    }
    lastCircuitOpenStatusAt = at;
    try {
      config.onStatus({
        status: "circuit_open",
        provider: provider.name,
        model: primaryModel,
        message: circuitOpenedReason ?? "(unknown reason)",
        at,
        durationMs: 0,
        op,
        episodeId: opts?.episodeId,
        phase: opts?.phase,
      });
    } catch {
      /* status sink errors are non-fatal */
    }
  }

  function throwBreakerOpen(): never {
    throw makeBreakerOpenError();
  }

  function makeBreakerOpenError(): MemosError {
    const until = circuitOpenUntil ?? breakerNow();
    return new MemosError(
      ERROR_CODES.LLM_UNAVAILABLE,
      `circuit_open: ${circuitOpenedReason ?? "terminal provider error"}`,
      {
        circuitOpen: true,
        until,
        provider: provider.name,
        model: primaryModel,
      },
    );
  }

  function canUseHostFallback(opts?: LlmCallOptions): boolean {
    return hostFallbackEnabled && !opts?.signal?.aborted && getHostLlmBridge() !== null;
  }

  /**
   * Mark a successful primary-provider call. We **do not** clear
   * `lastError` / `lastFallbackAt` here — the viewer picks the most
   * recent event by timestamp to colour the overview card, so an
   * earlier failure that already produced a `system_error` row stays
   * visible until a later success out-dates it.
   */
  function markOk(): number {
    lastOkAt = Date.now();
    return lastOkAt;
  }
  /**
   * Mark a primary-provider failure rescued by a fallback (yellow card).
   * The original primary error is still kept on
   * `lastError` so the viewer can show *why* fallback kicked in, and
   * `lastFallbackAt` tracks when fallback happened so the timestamp
   * comparison renders yellow instead of red.
   */
  function markFallback(err: unknown): number {
    const at = Date.now();
    lastFallbackAt = at;
    lastError = { at, message: summarizeErrMessage(err) };
    return at;
  }
  /**
   * Mark a terminal failure — either no fallback configured or the
   * host fallback also failed (red card).
   */
  function markFail(err: unknown): number {
    const at = Date.now();
    lastError = { at, message: summarizeErrMessage(err) };
    return at;
  }

  function normalizeMessages(input: LlmMessage[] | string): LlmMessage[] {
    if (typeof input === "string") return [{ role: "user", content: input }];
    if (!Array.isArray(input) || input.length === 0) {
      throw new MemosError(ERROR_CODES.INVALID_ARGUMENT, "LLM messages array is empty");
    }
    // Ensure system messages are always at the beginning.
    // Some models (e.g. Qwen3.6 via vLLM) enforce "system must be first"
    // in their Jinja2 chat templates, returning HTTP 400 otherwise.
    // See: https://github.com/MemTensor/MemOS/issues/XXXX
    const systems = input.filter((m) => m.role === "system");
    const nonSystems = input.filter((m) => m.role !== "system");
    if (systems.length === 0) return input;
    // Fast path: single system already at position 0, no later systems.
    if (
      systems.length === 1 &&
      input[0]?.role === "system" &&
      !input.slice(1).some((m) => m.role === "system")
    ) {
      return input;
    }
    // Merge all system contents into one leading message, preserving order.
    const merged = systems.map((s) => s.content).join("\n\n");
    return [{ role: "system", content: merged }, ...nonSystems];
  }

  function inject(messages: LlmMessage[], systemInsert: string): LlmMessage[] {
    if (!systemInsert) return messages;
    // Merge into existing top system if present, otherwise prepend.
    if (messages[0]?.role === "system") {
      return [
        { role: "system", content: `${messages[0].content}\n\n${systemInsert}` },
        ...messages.slice(1),
      ];
    }
    return [{ role: "system", content: systemInsert }, ...messages];
  }

  function ensureJsonWordInUserMessage(messages: LlmMessage[]): LlmMessage[] {
    const lastUserIdx = messages.map((m) => m.role).lastIndexOf("user");
    if (lastUserIdx < 0) return [...messages, { role: "user", content: "Return valid json only." }];

    const msg = messages[lastUserIdx];
    if (/\bjson\b/i.test(msg.content)) return messages;

    const out = messages.slice();
    out[lastUserIdx] = {
      ...msg,
      content: `${msg.content}\n\nReturn valid json only.`,
    };
    return out;
  }

  function buildCallInput(opts: LlmCallOptions | undefined, jsonMode: boolean): ProviderCallInput {
    return {
      temperature: opts?.temperature ?? config.temperature,
      maxTokens: opts?.maxTokens ?? config.maxTokens ?? DEFAULT_MAX_TOKENS,
      jsonMode,
      stop: opts?.stop,
      op: opts?.op,
    };
  }

  function makeCtx(opts: LlmCallOptions | undefined, pLog: LlmProviderLogger): LlmProviderCtx {
    return {
      config: {
        ...config,
        timeoutMs: opts?.timeoutMs ?? config.timeoutMs,
      },
      log: pLog,
      signal: opts?.signal,
      deadlineAt: opts?.deadlineAt,
    };
  }

  async function callWithFallback(
    messages: LlmMessage[],
    input: ProviderCallInput,
    opts: LlmCallOptions | undefined,
    op: string,
  ): Promise<{ completion: LlmCompletion }> {
    // ── Circuit breaker short-circuit ──
    // When the breaker is open we never reach the primary provider, so
    // no request is generated against the broken paid API. We still
    // emit (coalesced) `circuit_open` status rows so the Logs viewer /
    // Overview can surface that suppression is happening.
    if (breakerIsOpen()) {
      maybeEmitCircuitOpenStatus(opts, op);
      if (canUseHostFallback(opts)) {
        return callHostFallback(makeBreakerOpenError(), messages, input, opts, op, {
          keepBreakerOpen: true,
          notifyError: false,
        });
      }
      throwBreakerOpen();
    }
    requests++;
    const startedAt = Date.now();
    try {
      const raw = await provider.complete(messages, input, makeCtx(opts, asProviderLog(providerLog)));
      return { completion: recordSuccess(raw, op, messages, opts) };
    } catch (err) {
      if (canUseHostFallback(opts) && shouldFallback(err)) {
        const primaryTerminal = breakerIsTerminal(err);
        if (primaryTerminal) breakerTrip(err);
        try {
          return await callHostFallback(err, messages, input, opts, op, {
            keepBreakerOpen: primaryTerminal,
            notifyError: true,
          });
        } catch (hostErr) {
          const normalizedHostErr = normalizeError(hostErr, ERROR_CODES.LLM_UNAVAILABLE, "host fallback failed");
          failures++;
          const failAt = markFail(normalizedHostErr);
          facadeLog.error("host.fallback_failed", {
            primary: summarizeErr(err),
            host: summarizeErr(normalizedHostErr),
          });
          // Primary AND host bridge both failed. Trip on a terminal
          // primary error (the one the operator typically needs to fix
          // — host bridge failures are usually transient stdio issues).
          if (breakerIsTerminal(err)) breakerTrip(err);
          notifyOnError(normalizedHostErr);
          notifyStatus({
            status: "error",
            provider: provider.name,
            model: primaryModel,
            message: summarizeErrMessage(normalizedHostErr),
            code: normalizedHostErr.code,
            ...extractRetryDiagnostics(normalizedHostErr.details),
            at: failAt,
            durationMs: Date.now() - startedAt,
            fallbackProvider: "host",
            op,
            episodeId: opts?.episodeId,
            phase: opts?.phase,
          });
          throw normalizedHostErr;
        }
      }
      failures++;
      const failAt = markFail(err);
      if (breakerIsTerminal(err)) breakerTrip(err);
      notifyOnError(err);
      notifyStatus({
        status: "error",
        provider: provider.name,
        model: primaryModel,
        message: summarizeErrMessage(err),
        code: err instanceof MemosError ? err.code : undefined,
        ...extractRetryDiagnostics(err instanceof MemosError ? err.details : undefined),
        at: failAt,
        durationMs: Date.now() - startedAt,
        op,
        episodeId: opts?.episodeId,
        phase: opts?.phase,
      });
      throw err instanceof MemosError
        ? err
        : new MemosError(
            ERROR_CODES.LLM_UNAVAILABLE,
            `${provider.name} failed: ${(err as Error).message ?? String(err)}`,
            { provider: provider.name },
          );
    }
  }

  /**
   * Forward a terminal failure to the bootstrap-supplied sink (if any).
   * Wrapped so a buggy sink can never replace the original error the
   * caller is about to receive. Skipped silently when no sink is set.
   */
  function notifyOnError(err: unknown): void {
    if (!config.onError) return;
    try {
      config.onError({
        provider: provider.name,
        model: primaryModel,
        message: summarizeErrMessage(err),
        code: err instanceof MemosError ? err.code : undefined,
        at: Date.now(),
        ...extractRetryDiagnostics(err instanceof MemosError ? err.details : undefined),
      });
    } catch {
      /* sink errors are non-fatal */
    }
  }

  function notifyStatus(detail: {
    status: "ok" | "fallback" | "error";
    provider: string;
    model: string;
    configuredModel?: string;
    message?: string;
    code?: string;
    at?: number;
    durationMs?: number;
    fallbackProvider?: string;
    fallbackModel?: string;
    op?: string;
    episodeId?: string;
    phase?: string;
    retryAfterMs?: number;
    retryAt?: number;
    retryDecision?: "wait" | "defer" | "stop";
    retryReason?: string;
  }): void {
    if (!config.onStatus) return;
    try {
      config.onStatus(detail);
    } catch {
      /* status sink errors are non-fatal */
    }
  }

  function recordSuccess(
    raw: ProviderCompletion,
    op: string,
    messages: LlmMessage[],
    opts?: LlmCallOptions,
  ): LlmCompletion {
    const servedBy = raw.servedBy ?? provider.name;
    const fallback = servedBy !== provider.name;
    const completion: LlmCompletion = {
      text: raw.text,
      provider: servedBy,
      model: raw.model ?? primaryModel,
      finishReason: raw.finishReason,
      usage: raw.usage,
      servedBy,
      durationMs: raw.durationMs,
    };
    record(completion, op, messages);
    const at = fallback ? markFallback(raw.fallbackReason) : markOk();
    breakerRecordSuccess();
    notifyStatus({
      status: fallback ? "fallback" : "ok",
      provider: provider.name,
      model: fallback ? primaryModel : completion.model,
      ...(!fallback && primaryModel !== completion.model && { configuredModel: primaryModel }),
      ...(fallback && {
        fallbackProvider: servedBy,
        fallbackModel: completion.model,
        message: raw.fallbackReason,
      }),
      at,
      durationMs: completion.durationMs,
      op,
      episodeId: opts?.episodeId,
      phase: opts?.phase,
    });
    return completion;
  }

  function record(completion: LlmCompletion, op: string, messages: LlmMessage[]): void {
    if (completion.usage?.promptTokens) totalPromptTokens += completion.usage.promptTokens;
    if (completion.usage?.completionTokens) totalCompletionTokens += completion.usage.completionTokens;
    facadeLog.llm({
      provider: completion.provider,
      model: completion.model,
      op,
      ms: completion.durationMs,
      promptTokens: completion.usage?.promptTokens,
      completionTokens: completion.usage?.completionTokens,
      totalTokens: completion.usage?.totalTokens,
      status: "ok",
      // Prompt redaction is handled inside `log.llm` based on config —
      // we pass the first ~200 chars of each message as a compact echo.
      prompt: messages.map((m) => `${m.role}: ${m.content.slice(0, 200)}`).join("\n"),
      completion: completion.text.slice(0, 1000),
    });
  }

  async function complete(
    input: LlmMessage[] | string,
    opts?: LlmCallOptions,
  ): Promise<LlmCompletion> {
    const messages = normalizeMessages(input);
    const msgsWithJsonHint = opts?.jsonMode
      ? ensureJsonWordInUserMessage(inject(messages, buildJsonSystemHint()))
      : messages;
    const call = buildCallInput(opts, opts?.jsonMode === true);
    const { completion } = await callWithFallback(msgsWithJsonHint, call, opts, opts?.op ?? "complete");
    return completion;
  }

  async function completeJson<T>(
    input: LlmMessage[] | string,
    opts: LlmCompleteJsonOptions<T> = {},
  ): Promise<LlmJsonCompletion<T>> {
    const messages = normalizeMessages(input);
    const systemHint = buildJsonSystemHint(opts.schemaHint);
    const msgs = ensureJsonWordInUserMessage(inject(messages, systemHint));
    const call = buildCallInput(opts, true);
    const op = opts.op ?? "complete.json";
    const maxMalformedRetries = Math.max(0, opts.malformedRetries ?? 1);
    let attempt = 0;
    let lastRaw = "";
    let lastErr: unknown = null;

    while (attempt <= maxMalformedRetries) {
      attempt++;
      const { completion } = await callWithFallback(msgs, call, opts, op);
      lastRaw = completion.text;
      try {
        const parsed = opts.parse
          ? opts.parse(completion.text)
          : parseLlmJson<T>(completion.text, { provider: provider.name, op });
        // `validate` is an `asserts` function; calling it through a nullable
        // property loses the assertion type. Cast through `unknown` so TS
        // doesn't try to narrow the call target.
        if (opts.validate) {
          (opts.validate as (v: unknown) => void)(parsed);
        }
        return {
          value: parsed,
          raw: completion.text,
          provider: completion.provider,
          model: completion.model,
          finishReason: completion.finishReason,
          usage: completion.usage,
          servedBy: completion.servedBy,
          durationMs: completion.durationMs,
        };
      } catch (err) {
        lastErr = err;
        jsonLog.warn("malformed", {
          op,
          attempt,
          finishReason: completion.finishReason,
          usage: completion.usage,
          maxTokens: call.maxTokens,
          err: summarizeErr(err),
        });
        if (attempt <= maxMalformedRetries) {
          retries++;
          // A truncated reply is truncated again at the same limit, so give
          // the retry more room (see LENGTH_RETRY_* above).
          if (completion.finishReason === "length") {
            const fromMaxTokens = call.maxTokens;
            call.maxTokens = nextLengthRetryMaxTokens(fromMaxTokens);
            // Make the escalation (or a retry that cannot grow) visible in logs.
            jsonLog.warn("length_retry_budget", {
              op,
              attempt,
              fromMaxTokens,
              toMaxTokens: call.maxTokens,
              grew: call.maxTokens > (fromMaxTokens ?? 0),
            });
          }
          continue;
        }
      }
    }

    throw lastErr instanceof MemosError
      ? lastErr
      : new MemosError(ERROR_CODES.LLM_OUTPUT_MALFORMED, "LLM JSON unparseable after retries", {
          provider: provider.name,
          op,
          rawPreview: lastRaw.slice(0, 512),
        });
  }

  async function* stream(
    input: LlmMessage[] | string,
    opts?: LlmCallOptions,
  ): AsyncGenerator<LlmStreamChunk> {
    const messages = normalizeMessages(input);
    const call = buildCallInput(opts, opts?.jsonMode === true);
    const ctx = makeCtx(opts, asProviderLog(providerLog));

    // Short-circuit stream calls when the breaker is open. We do not
    // count a suppressed call against `requests` (no network hit).
    if (breakerIsOpen()) {
      maybeEmitCircuitOpenStatus(opts, opts?.op ?? "stream");
      throwBreakerOpen();
    }
    requests++;
    const start = Date.now();
    let acc = "";
    let usage: LlmCompletion["usage"];
    let route: ProviderRouting = {};
    try {
      if (typeof provider.stream === "function") {
        for await (const chunk of provider.stream(messages, call, ctx)) {
          if (chunk.delta) acc += chunk.delta;
          if (chunk.usage) usage = chunk.usage;
          if (chunk.done) route = chunk;
          yield chunk;
        }
      } else {
        const raw = await provider.complete(messages, call, ctx);
        acc = raw.text;
        route = raw;
        usage = raw.usage;
        yield { delta: raw.text, done: false };
        yield { delta: "", done: true, usage };
      }
      recordSuccess({ ...route, text: acc, usage, durationMs: Date.now() - start }, opts?.op ?? "stream", messages, opts);
    } catch (err) {
      failures++;
      const failAt = markFail(err);
      if (breakerIsTerminal(err)) breakerTrip(err);
      facadeLog.error("stream.failed", { err: summarizeErr(err) });
      notifyOnError(err);
      notifyStatus({
        status: "error",
        provider: provider.name,
        model: primaryModel,
        message: summarizeErrMessage(err),
        code: err instanceof MemosError ? err.code : undefined,
        ...extractRetryDiagnostics(err instanceof MemosError ? err.details : undefined),
        at: failAt,
        durationMs: Date.now() - start,
        op: opts?.op ?? "stream",
        episodeId: opts?.episodeId,
        phase: opts?.phase,
      });
      throw err;
    }
  }

  async function callHostFallback(
    primaryErr: unknown,
    messages: LlmMessage[],
    input: ProviderCallInput,
    opts: LlmCallOptions | undefined,
    op: string,
    behavior: { keepBreakerOpen: boolean; notifyError: boolean },
  ): Promise<{ completion: LlmCompletion }> {
    const hostProv = new HostLlmProvider();
    const res = await hostProv.complete(
      messages,
      input,
      makeCtx(opts, asProviderLog(rootLogger.child({ channel: "llm.host" }))),
    );
    hostFallbacks++;
    facadeLog.warn("host.fallback", {
      from: provider.name,
      op,
      reason: summarizeErr(primaryErr),
    });
    const completion: LlmCompletion = {
      text: res.text,
      provider: provider.name,
      model: primaryModel,
      finishReason: res.finishReason,
      usage: res.usage,
      servedBy: "host_fallback",
      durationMs: res.durationMs,
    };
    record(completion, op, messages);
    // The primary provider is still broken even though the host bridge
    // saved this call. Keep the breaker open for terminal primary
    // errors so later calls can go straight to host fallback without
    // touching the paid provider again.
    const fallbackAt = markFallback(primaryErr);
    if (!behavior.keepBreakerOpen) breakerRecordSuccess();
    if (behavior.notifyError) notifyOnError(primaryErr);
    notifyStatus({
      status: "fallback",
      provider: provider.name,
      model: primaryModel,
      message: summarizeErrMessage(primaryErr),
      code: primaryErr instanceof MemosError ? primaryErr.code : undefined,
      ...extractRetryDiagnostics(primaryErr instanceof MemosError ? primaryErr.details : undefined),
      at: fallbackAt,
      durationMs: completion.durationMs,
      fallbackProvider: "host",
      op,
      episodeId: opts?.episodeId,
      phase: opts?.phase,
    });
    return { completion };
  }

  const client: LlmClient = {
    provider: provider.name,
    model: primaryModel,
    canStream: typeof provider.stream === "function",
    complete,
    completeJson,
    stream,
    stats(): LlmClientStats {
      return {
        requests,
        hostFallbacks,
        failures,
        retries,
        totalPromptTokens,
        totalCompletionTokens,
        lastOkAt,
        lastFallbackAt,
        lastError,
        circuitOpen: breakerIsOpen(),
        circuitOpenUntil,
        circuitOpenedReason,
      };
    },
    resetStats(): void {
      requests = 0;
      hostFallbacks = 0;
      failures = 0;
      retries = 0;
      totalPromptTokens = 0;
      totalCompletionTokens = 0;
      lastOkAt = null;
      lastFallbackAt = null;
      lastError = null;
      circuitOpenUntil = null;
      circuitOpenedReason = null;
      lastCircuitOpenStatusAt = null;
    },
    async close(): Promise<void> {
      await provider.close?.();
    },
  };

  facadeLog.info("init", {
    provider: provider.name,
    model: primaryModel,
    temperature: config.temperature,
    timeoutMs: config.timeoutMs,
    maxRetries: config.maxRetries,
    fallbackToHost: hostFallbackEnabled,
    circuitBreaker: {
      enabled: breakerEnabled,
      cooldownMs: breakerCooldownMs,
    },
  });

  return client;
}

// ─── Provider selection + fallback logic ─────────────────────────────────────

export function makeProviderFor(name: LlmProviderName): LlmProvider {
  switch (name) {
    case "openai_compatible":
      return new OpenAiLlmProvider();
    case "anthropic":
      return new AnthropicLlmProvider();
    case "gemini":
      return new GeminiLlmProvider();
    case "bedrock":
      return new BedrockLlmProvider();
    case "host":
      return new HostLlmProvider();
    case "local_only":
      return new LocalOnlyLlmProvider();
    case "chatgpt":
      return new ChatGptLlmProvider();
    default:
      throw new MemosError(ERROR_CODES.UNSUPPORTED, `Unknown llm provider: ${String(name)}`, {
        provider: name,
      });
  }
}

function shouldFallback(err: unknown): boolean {
  if (!(err instanceof MemosError)) return false;
  return (
    err.code === ERROR_CODES.LLM_UNAVAILABLE ||
    err.code === ERROR_CODES.LLM_RATE_LIMITED ||
    err.code === ERROR_CODES.LLM_TIMEOUT
  );
}

/**
 * Default circuit-breaker classifier for terminal provider errors.
 *
 * A "terminal" error is one that will keep failing until the operator
 * intervenes (top up balance, fix API key, fix model name). Retrying
 * such an error just burns paid quota and pollutes the audit log, so
 * the breaker opens and short-circuits further calls for the cool-
 * down window. Issue #1897 reports the symptom — ~12,900 paid LLM
 * requests in 24 h against a key with insufficient balance.
 *
 * Detection sources, in order:
 *   1. `MemosError(LLM_UNAVAILABLE)` with `details.status` ∈ 401/402/403
 *      — set by `core/llm/fetcher.ts::httpPostJson` for non-ok HTTP
 *      responses.
 *   2. Well-known lowercase phrases in the error message (so providers
 *      that return 400 for "Insufficient Balance" — looking at you,
 *      DeepSeek — are still recognized).
 */
function defaultIsTerminal(err: unknown): boolean {
  if (!(err instanceof MemosError)) return false;
  if (err.code !== ERROR_CODES.LLM_UNAVAILABLE) return false;
  const status = Number((err.details as { status?: unknown } | undefined)?.status);
  if (status === 401 || status === 402 || status === 403) return true;
  const msg = (err.message ?? "").toLowerCase();
  return (
    msg.includes("insufficient balance") ||
    msg.includes("invalid api key") ||
    msg.includes("invalid_api_key") ||
    msg.includes("unauthorized") ||
    msg.includes("account suspended") ||
    msg.includes("billing")
  );
}

// ─── Logger adapter ──────────────────────────────────────────────────────────

function asProviderLog(log: Logger): LlmProviderLogger {
  return {
    trace: (msg, detail) => log.trace(msg, detail),
    debug: (msg, detail) => log.debug(msg, detail),
    info: (msg, detail) => log.info(msg, detail),
    warn: (msg, detail) => log.warn(msg, detail),
    error: (msg, detail) => log.error(msg, detail),
  };
}

function summarizeErr(e: unknown): Record<string, unknown> {
  if (e instanceof MemosError) return { ...e.toJSON() };
  if (e instanceof Error) return { name: e.name, message: e.message };
  return { value: String(e) };
}

function summarizeErrMessage(e: unknown): string {
  if (e instanceof MemosError) return `${e.code}: ${e.message}`;
  if (e instanceof Error) return e.message;
  return String(e);
}

function normalizeError(
  err: unknown,
  fallbackCode: (typeof ERROR_CODES)[keyof typeof ERROR_CODES],
  prefix: string,
): MemosError {
  if (err instanceof MemosError) return err;
  if (err instanceof Error) return new MemosError(fallbackCode, `${prefix}: ${err.message}`);
  if (typeof err === "object" && err !== null) {
    const record = err as { code?: unknown; message?: unknown; data?: unknown };
    const code = typeof record.code === "string" ? record.code : fallbackCode;
    const message = typeof record.message === "string" ? record.message : String(record.data ?? err);
    return new MemosError(code as (typeof ERROR_CODES)[keyof typeof ERROR_CODES], `${prefix}: ${message}`, {
      bridgeError: err as Record<string, unknown>,
    });
  }
  return new MemosError(fallbackCode, `${prefix}: ${String(err)}`);
}
