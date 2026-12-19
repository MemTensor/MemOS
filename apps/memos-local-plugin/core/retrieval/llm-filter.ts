/**
 * LLM-based relevance filter — post-processing step after `rank()`.
 *
 * Motivation (ported from legacy `memos-local-openclaw::unifiedLLMFilter`):
 * mechanical retrieval is greedy — any Python prompt pulls back every
 * Python-tagged trace even when the sub-problem doesn't match. A small
 * LLM call ("given this query, pick the truly relevant candidates")
 * removes most of the noise with a single round-trip.
 *
 * Design constraints:
 *   - One LLM call per turn, bounded output (index list + `sufficient`).
 *   - Totally opt-in: if the LLM is null, or the config flag is off,
 *     or the candidate list is empty, we pass through unchanged.
 *   - On ANY failure (network, schema, timeout) we fall back to a
 *     mechanical cutoff. A broken filter must never crash retrieval.
 *   - Returns both kept and dropped candidates so callers can log
 *     exactly what the LLM pruned (feeds the Logs page).
 *   - Rich candidate labels — we include role/time/tags/channels/score
 *     because openclaw's filter runs on those fields and loses precision
 *     without them.
 */

import type { LlmClient } from "../llm/index.js";
import type { Logger } from "../logger/types.js";
import { RETRIEVAL_FILTER_PROMPT } from "../llm/prompts/index.js";
import { extractPatternTerms } from "../storage/keyword.js";
import type { RankedCandidate } from "./ranker.js";
import type {
  RetrievalConfig,
  RetrievalProfile,
} from "./types.js";

const DEFAULT_CANDIDATE_BODY_CHARS = 500;
// Thinking models spend part of max_tokens on hidden reasoning; at 160 they
// routinely returned an empty answer with finishReason "length".
const MIN_FILTER_OUTPUT_TOKENS = 1024;
const MAX_FILTER_OUTPUT_TOKENS = 2048;

export interface FilterInput {
  query: string;
  ranked: readonly RankedCandidate[];
  profile?: RetrievalProfile;
  /**
   * Episode this retrieval is happening for (typically the active or
   * just-opening episode). Forwarded to the LLM call so the resulting
   * `system_model_status` audit row can be grouped with the rest of
   * that episode's pipeline activity in the Logs viewer.
   */
  episodeId?: string;
}

export interface FilterDeps {
  llm: LlmClient | null;
  log: Logger;
  timeoutMs?: number;
  deadlineAt?: number;
  signal?: AbortSignal;
  /** Override the LLM client's default malformed-JSON retry count. */
  malformedRetries?: number;
  config: Pick<
    RetrievalConfig,
    | "llmFilterEnabled"
    | "llmFilterMaxKeep"
    | "llmFilterMinCandidates"
    | "llmFilterCandidateBodyChars"
  >;
}

export interface FilterResult {
  kept: RankedCandidate[];
  dropped: RankedCandidate[];
  /**
   * Why the filter took this shape — surfaced so logs can show
   * "skipped: below threshold" vs "llm returned no selections".
   */
  outcome:
    | "disabled"
    | "no_llm"
    | "below_threshold"
    | "empty_query"
    | "deferred_to_final"
    | "llm_kept_all"
    | "llm_filtered"
    | "llm_filtered_empty"
    // Legacy outcome retained for historical api_logs compatibility.
    // New calls no longer mechanically refill a valid empty LLM result.
    | "llm_filtered_refilled"
    // The LLM was supposed to run but the call failed / parsed badly.
    // Applied the bounded mechanical fallback to the original ranked list.
    | "llm_failed_safe_cutoff";
  /**
   * The LLM's self-report on whether the *kept* candidates are enough
   * to answer `query`, or whether the caller should widen recall /
   * run a follow-up `memos_search`. `null` when the filter didn't
   * run (disabled / passthrough / failure paths).
   */
  sufficient: boolean | null;
}

export async function llmFilterCandidates(
  input: FilterInput,
  deps: FilterDeps,
): Promise<FilterResult> {
  const { ranked, query } = input;
  if (!deps.config.llmFilterEnabled) {
    return passthrough(ranked, "disabled");
  }
  // `llmFilterMinCandidates` is the *minimum* list length required to
  // run the filter. Callers can set it to 1 to check a single hit.
  if (ranked.length < deps.config.llmFilterMinCandidates) {
    return passthrough(ranked, "below_threshold");
  }
  if (ranked.length === 0) {
    return passthrough(ranked, "below_threshold");
  }
  if (!query || !query.trim()) {
    return passthrough(ranked, "empty_query");
  }
  if (!deps.llm) {
    return passthrough(ranked, "no_llm");
  }
  if (deps.signal?.aborted) {
    deps.log.debug("llm_filter.deadline_exceeded", { candidateCount: ranked.length });
    return safeCutoff(input, deps);
  }

  const bodyChars =
    deps.config.llmFilterCandidateBodyChars ?? DEFAULT_CANDIDATE_BODY_CHARS;
  const items = ranked.map((r, i) => ({
    index: i,
    label: describeCandidate(r, bodyChars),
  }));
  const list = items.map((x) => `${x.index + 1}. ${x.label}`).join("\n");

  try {
    const completion = deps.llm.completeJson<{
      ranked?: unknown;
      selected?: unknown;
      sufficient?: unknown;
    }>(
      [
        { role: "system", content: RETRIEVAL_FILTER_PROMPT.system },
        {
          role: "user",
          content: `QUERY: ${query.slice(0, 500)}

CANDIDATES:
${list}`,
        },
      ],
      {
        op: `retrieval.${RETRIEVAL_FILTER_PROMPT.id}.v${RETRIEVAL_FILTER_PROMPT.version}`,
        phase: "retrieve",
        episodeId: input.episodeId,
        temperature: 0,
        timeoutMs: deps.timeoutMs,
        deadlineAt: deps.deadlineAt,
        signal: deps.signal,
        // Output is only ordered indices + one bool, but the list can
        // legitimately be as long as the ranked candidates.
        maxTokens: filterOutputTokenBudget(ranked.length),
        malformedRetries: deps.malformedRetries ?? 1,
      },
    );
    const rsp = deps.deadlineAt === undefined
      ? await completion
      : await waitForFilterDeadline(completion, deps);
    const raw = (rsp.value?.ranked ?? rsp.value?.selected ?? []) as unknown;
    const sufficient = coerceBool(rsp.value?.sufficient);
    if (!Array.isArray(raw)) {
      deps.log.debug("llm_filter.malformed", { got: typeof raw });
      return safeCutoff(input, deps);
    }
    const orderedIndices: number[] = [];
    const seenIndices = new Set<number>();
    for (const v of raw) {
      const n = typeof v === "number" ? v : Number(v);
      if (!Number.isFinite(n)) continue;
      const zero = Math.floor(n) - 1;
      if (zero < 0 || zero >= ranked.length) continue;
      if (seenIndices.has(zero)) continue;
      seenIndices.add(zero);
      orderedIndices.push(zero);
    }
    const cappedIndices = orderedIndices.slice(
      0,
      Math.max(0, deps.config.llmFilterMaxKeep),
    );
    const keepIndices = new Set(cappedIndices);
    if (keepIndices.size === 0) {
      return {
        kept: [],
        dropped: [...ranked],
        outcome: "llm_filtered_empty",
        sufficient: sufficient ?? false,
      };
    }
    const kept = cappedIndices.map((i) => ranked[i]!);
    const keptSet = new Set(kept);
    const dropped = ranked.filter((candidate) => !keptSet.has(candidate));
    return {
      kept,
      dropped,
      outcome:
        kept.length === ranked.length ? "llm_kept_all" : "llm_filtered",
      sufficient,
    };
  } catch (err) {
    deps.log.warn("llm_filter.failed", {
      err: err instanceof Error ? err.message : String(err),
      candidateCount: ranked.length,
    });
    return safeCutoff(input, deps);
  }
}

async function waitForFilterDeadline<T>(
  operation: Promise<T>,
  deps: Pick<FilterDeps, "deadlineAt" | "timeoutMs" | "signal">,
): Promise<T> {
  const remainingMs = Math.max(0, (deps.deadlineAt ?? Date.now()) - Date.now());
  const timeoutMs = Math.max(
    0,
    Math.min(remainingMs, deps.timeoutMs ?? remainingMs),
  );
  if (deps.signal?.aborted) {
    throw deps.signal.reason ?? new DOMException("retrieval deadline exceeded", "TimeoutError");
  }

  let timer: ReturnType<typeof setTimeout> | undefined;
  let onAbort: (() => void) | undefined;
  const cutoff = new Promise<never>((_resolve, reject) => {
    const finish = (error: unknown): void => {
      if (timer !== undefined) clearTimeout(timer);
      deps.signal?.removeEventListener("abort", onAbort!);
      reject(error);
    };
    onAbort = () => finish(
      deps.signal?.reason ?? new DOMException("retrieval deadline exceeded", "TimeoutError"),
    );
    deps.signal?.addEventListener("abort", onAbort, { once: true });
    timer = setTimeout(
      () => finish(new DOMException("retrieval filter deadline exceeded", "TimeoutError")),
      timeoutMs,
    );
  });

  try {
    return await Promise.race([operation, cutoff]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
    if (onAbort) deps.signal?.removeEventListener("abort", onAbort);
  }
}

function filterOutputTokenBudget(candidateCount: number): number {
  return Math.min(
    MAX_FILTER_OUTPUT_TOKENS,
    Math.max(MIN_FILTER_OUTPUT_TOKENS, candidateCount * 8 + 80),
  );
}

function passthrough(
  ranked: readonly RankedCandidate[],
  outcome: FilterResult["outcome"],
): FilterResult {
  return { kept: [...ranked], dropped: [], outcome, sufficient: null };
}

// A request to store a fact can follow the value without a sentence
// boundary. Look at the supplied text before the request, not the identifier
// shape: a lookup question can mention the same identifier.
function hasFactBeforeMemoryRequest(text: string): boolean {
  const request = text.search(
    /(?:能不能|能否|能|可以|可否|请|麻烦)(?:帮我|替我|给我)?(?:记住|记下|记一下|记录|保存)|\b(?:can|could|will|would) you (?:please )?(?:remember|save|record|note)\b/iu,
  );
  if (request <= 0) return false;
  const prefix = text.slice(0, request).trim();
  return prefix.length > 1 &&
    !/[?？]|多少|什么|哪[个里儿]|几[号点]|是谁|\b(?:what|which|where|when|who|how)\b/iu.test(prefix);
}

/** An empty assistant turn can still contain a fact supplied by the user. */
function unansweredQuestion({ candidate }: RankedCandidate): boolean {
  if (candidate.refKind !== "trace" || candidate.agentText?.trim() || candidate.reflection?.trim()) {
    return false;
  }
  const text = candidate.userText.trim();
  const summary = candidate.summary?.trim();
  if (summary && !text.includes(summary)) return false;

  // Preserve mixed turns (a statement plus a follow-up question). Allow
  // answer instructions after the last question mark.
  const end = Math.max(text.lastIndexOf("?"), text.lastIndexOf("？"));
  if (end < 0 || /[。！!；;，,\n]|\.\s/u.test(text.slice(0, end))) return false;
  if (hasFactBeforeMemoryRequest(text.slice(0, end))) return false;
  const tail = text.slice(end + 1).trim();
  return !tail || /^(?:请|只|仅|不用|不要|如果|please\b|only\b|answer\b|use\b)/iu.test(tail);
}

function topicTerms(text: string): Set<string> {
  const sample = text.slice(0, DEFAULT_CANDIDATE_BODY_CHARS).toLowerCase();
  const words = sample.match(/[a-z0-9][a-z0-9_-]{2,}/g) ?? [];
  return new Set([...extractPatternTerms(sample), ...words]);
}

/**
 * A distractor can be a good answer to a *different* retrieved question.
 * Exclude it only when another trace supports the current topic and the
 * distractor matches multiple terms unique to the old question. Shared
 * wording and purely semantic matches are inconclusive.
 */
function fallbackExclusions(query: string, eligible: readonly RankedCandidate[]): Set<RankedCandidate> {
  // An old question is itself evidence when the user asks about question history.
  if (/问过|之前问|刚才问|提过.{0,6}问题|\b(?:did I ask|my (?:previous|last) question|questions? I asked)\b/iu.test(query)) {
    return new Set();
  }
  const excluded = new Set(eligible.filter(unansweredQuestion));
  if (!excluded.size) return excluded;
  const current = topicTerms(query);
  const previous = new Set<string>();
  for (const { candidate } of excluded) {
    if (candidate.refKind !== "trace") continue;
    for (const term of topicTerms(candidate.userText)) previous.add(term);
  }

  const competing: RankedCandidate[] = [];
  let hasCurrent = false;
  for (const item of eligible) {
    const c = item.candidate;
    if (excluded.has(item) || c.refKind !== "trace") continue;
    const terms = new Set<string>();
    for (const text of [c.userText, c.agentText, c.summary]) {
      if (text) for (const term of topicTerms(text)) terms.add(term);
    }
    let currentOnly = 0;
    let previousOnly = 0;
    for (const term of terms) {
      if (current.has(term) && !previous.has(term)) currentOnly++;
      if (previous.has(term) && !current.has(term)) previousOnly++;
    }
    // One term (often a single CJK bigram) is too weak to disambiguate.
    if (currentOnly >= 2) hasCurrent = true;
    if (currentOnly === 0 && previousOnly >= 2) competing.push(item);
  }
  if (hasCurrent) {
    for (const item of competing) excluded.add(item);
  }
  return excluded;
}

function safeCutoff(
  { query, ranked }: FilterInput,
  deps: FilterDeps,
): FilterResult {
  // The first MMR pick retains its full relevance. Later scores include
  // both a lambda multiplier and a redundancy penalty, so use relevance
  // for eligibility and preserve MMR order for the cap.
  const top = ranked.reduce((max, item) => Math.max(max, item.relevance), 0);
  const eligible = ranked.filter(item => item.relevance >= top * 0.7);
  const excluded = fallbackExclusions(query, eligible);
  const kept = eligible.filter(item => !excluded.has(item))
    .slice(0, Math.max(0, deps.config.llmFilterMaxKeep));
  const keptSet = new Set(kept);
  return {
    kept,
    dropped: ranked.filter(item => !keptSet.has(item)),
    outcome: "llm_failed_safe_cutoff",
    sufficient: null,
  };
}

function coerceBool(v: unknown): boolean | null {
  if (typeof v === "boolean") return v;
  if (v === "true" || v === "yes" || v === 1) return true;
  if (v === "false" || v === "no" || v === 0) return false;
  return null;
}

/**
 * Render a ranked candidate into a single labelled string for the LLM.
 * Keep this intentionally content-focused: the filter should judge the
 * candidate's semantic usefulness, not anchor on retrieval internals like
 * timestamps, channels, tags, or ranker scores.
 */
function describeCandidate(r: RankedCandidate, bodyChars: number): string {
  const c = r.candidate;
  switch (c.tier) {
    case "tier1": {
      const skill = c as {
        skillName?: string;
        invocationGuide?: string;
      };
      const head = skill.skillName ?? "(skill)";
      const hint = squashBody(skill.invocationGuide ?? "", bodyChars);
      return `[SKILL] ${head}${hint ? `\n   ${hint}` : ""}`;
    }
    case "tier2": {
      if (c.refKind === "trace") {
        const tr = c as {
          summary?: string;
          userText?: string;
          agentText?: string;
          reflection?: string | null;
        };
        const parts: string[] = [];
        if (tr.summary?.trim()) parts.push(tr.summary.trim());
        if (tr.userText?.trim()) parts.push(`[user] ${tr.userText.trim()}`);
        if (tr.agentText?.trim())
          parts.push(`[assistant] ${tr.agentText.trim()}`);
        if (tr.reflection?.trim())
          parts.push(`[note] ${tr.reflection.trim()}`);
        const body = squashBody(parts.join(" "), bodyChars);
        return `[TRACE] ${body}`;
      }
      if (c.refKind === "experience") {
        const ex = c as {
          title?: string;
          trigger?: string;
          procedure?: string;
          verification?: string;
          experienceType?: string;
          evidencePolarity?: string;
        };
        const parts = [
          ex.title,
          ex.experienceType ? `type=${ex.experienceType}` : null,
          ex.evidencePolarity ? `evidence=${ex.evidencePolarity}` : null,
          ex.trigger,
          ex.procedure,
          ex.verification,
        ].filter(Boolean).join(" ");
        const body = squashBody(parts, bodyChars);
        return `[EXPERIENCE] ${body}`;
      }
      const ep = c as { summary?: string };
      const body = squashBody(ep.summary ?? "", bodyChars);
      return `[EPISODE] ${body}`;
    }
    case "tier3": {
      const wm = c as { title?: string; body?: string };
      const head = wm.title ?? "(world-model)";
      const body = squashBody(wm.body ?? "", bodyChars);
      return `[WORLD-MODEL] ${head}${body ? `\n   ${body}` : ""}`;
    }
    default:
      return "[UNKNOWN]";
  }
}

function squashBody(s: string, max: number): string {
  const cleaned = s.replace(/\s+/g, " ").trim();
  if (cleaned.length <= max) return cleaned;
  return cleaned.slice(0, Math.max(0, max - 1)) + "…";
}
