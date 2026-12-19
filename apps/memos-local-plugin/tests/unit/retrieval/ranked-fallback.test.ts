import { describe, expect, it, vi } from "vitest";

import { DEFAULT_CONFIG } from "../../../core/config/defaults.js";
import { toPacket } from "../../../core/retrieval/injector.js";
import { llmFilterCandidates, type FilterDeps } from "../../../core/retrieval/llm-filter.js";
import { rank } from "../../../core/retrieval/ranker.js";
import type { TraceCandidate } from "../../../core/retrieval/types.js";

const now = 1_700_000_000_000;
const config = { ...DEFAULT_CONFIG.algorithm.retrieval, decayHalfLifeDays: 30 };
const query = "北岸灯塔项目的验收编号是什么？具体在哪里交接？仅依据记忆回答。";
const oldQuestion = "云杉档案馆取件柜编号是多少？封签是什么颜色？只根据记忆回答，不用工具。";
const fact = "北岸灯塔项目的验收编号是 TEST-426，交接地点是松木厅。";

function trace(id: string, userText: string, cosine: number, overlap = 0): TraceCandidate {
  return {
    refKind: "trace", tier: "tier2", refId: id as TraceCandidate["refId"],
    ts: now as TraceCandidate["ts"], sessionId: id as TraceCandidate["sessionId"],
    episodeId: id as TraceCandidate["episodeId"], value: 0 as TraceCandidate["value"],
    priority: 0, vecKind: "summary", cosine,
    vec: Float32Array.of(overlap, Math.sqrt(1 - overlap ** 2)),
    userText, agentText: "", tags: [], summary: null, reflection: null,
  };
}

function ranked(...tier2Traces: TraceCandidate[]) {
  return rank({
    tier1: [], tier2Traces, tier2Episodes: [], tier3: [], now, config, limit: 5,
  }).ranked;
}

function deps(completeJson: () => Promise<unknown>): FilterDeps {
  return {
    config, log: { debug: vi.fn(), warn: vi.fn() } as unknown as FilterDeps["log"],
    llm: { completeJson } as unknown as FilterDeps["llm"],
    timeoutMs: 2000, deadlineAt: Date.now() + 3000,
  };
}

function renderedMemory(kept: ReturnType<typeof ranked>) {
  return toPacket({
    ranked: kept, reason: "turn_start", now: now as TraceCandidate["ts"],
    tierLatencyMs: { tier1: 0, tier2: 0, tier3: 0 },
    sessionId: "new" as TraceCandidate["sessionId"],
    episodeId: "fresh" as TraceCandidate["episodeId"],
  }).packet.rendered;
}

describe("rank → LLM fallback → injection", () => {
  it.each([0, 2400])("injects only the matching fact with a %i ms filter response", async (ms) => {
    vi.useFakeTimers();
    try {
      const candidates = ranked(
        trace("question", oldQuestion, 0.85657, 1),
        { ...trace("fact", fact, 0.8, 0.868), agentText: "TEST-426，松木厅。" },
        trace("other", "云杉档案馆取件柜编号是 OLD-708，封签是蓝色。", 0.72, 0.91),
      );
      expect(candidates.map(c => c.candidate.refId)).toEqual(["question", "fact", "other"]);
      expect(candidates[1]!.score).toBeCloseTo(0.2996, 4);
      const pending = llmFilterCandidates({ query, ranked: candidates }, deps(() =>
        new Promise(resolve => setTimeout(() => resolve({ value: { selected: [2] } }), ms)),
      ));
      await vi.advanceTimersByTimeAsync(Math.min(ms, 2000));
      const result = await pending;
      expect(result.outcome).toBe(ms ? "llm_failed_safe_cutoff" : "llm_filtered");
      expect(result.kept).toEqual([candidates[1]]);
      expect(result.dropped).toEqual([candidates[0], candidates[2]]);
      const rendered = renderedMemory(result.kept);
      expect(rendered).toContain("TEST-426");
      expect(rendered).toContain("松木厅");
      expect(rendered).not.toContain("云杉档案馆");
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([" ", "，", ""])(
    "keeps a user-supplied value before a request separated by %j after a failed turn",
    async (separator) => {
      const userText = `北岸灯塔项目编号是 TEST-426${separator}能帮我记住吗？`;
      const candidates = ranked({ ...trace("project", userText, 0.9), summary: userText });
      vi.useFakeTimers();
      try {
        // Lightweight recall filters even a single candidate after an HTTP error.
        const pending = llmFilterCandidates(
          { query: "北岸灯塔项目的编号是多少？", ranked: candidates },
          {
            ...deps(() => new Promise(resolve => setTimeout(() => resolve({ value: { selected: [1] } }), 2400))),
            config: { ...config, llmFilterMinCandidates: 1 },
          },
        );
        await vi.advanceTimersByTimeAsync(2000);
        const result = await pending;
        expect(result.outcome).toBe("llm_failed_safe_cutoff");
        expect(result.kept).toEqual(candidates);
        expect(result.dropped).toEqual([]);
        const rendered = renderedMemory(result.kept);
        expect(rendered).toContain("TEST-426");
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each([
    ["The project code is SKY-318 can you remember it?", true],
    ["交接地点是松木厅能帮我记一下吗？", true],
    ["北岸灯塔项目编号是多少？", false],
    ["项目编号是多少 能帮我记住吗？", false],
    ["能帮我记住吗？", false],
    ["Can you remember the project code?", false],
    ["TEST-426 的交接地点是哪里？", false],
    ["What is the code for project SKY-318?", false],
  ] as const)("distinguishes supplied facts from unanswered requests in %s", async (userText, keep) => {
    const candidates = ranked({ ...trace("memory", userText, 0.9), summary: userText });
    const result = await llmFilterCandidates(
      { query: "What did we agree?", ranked: candidates },
      {
        ...deps(async () => { throw new Error("offline"); }),
        config: { ...config, llmFilterMinCandidates: 1 },
      },
    );
    expect(result.kept).toHaveLength(keep ? 1 : 0);
  });

  it("compares equally relevant but diverse facts before MMR and caps in ranked order", async () => {
    const candidates = ranked(
      trace("one", "Meet at the east gate.", 0.9, 1),
      trace("two", "Bring two passes.", 0.89),
      trace("three", "The gate opens at nine.", 0.86, 0.7),
    );
    expect(candidates[1]!.score).toBeCloseTo(0.623);
    const result = await llmFilterCandidates({ query: "What are the arrangements?", ranked: candidates }, {
      ...deps(async () => { throw new Error("offline"); }),
      config: { ...config, llmFilterMaxKeep: 2 },
    });
    expect(result.kept).toEqual(candidates.slice(0, 2));
    expect(result.dropped).toEqual(candidates.slice(2));
  });

  it("preserves user facts, mixed turns and answered questions despite a higher unanswered question", async () => {
    const candidates = ranked(
      trace("empty", "What is the museum number?", 0.94, 1),
      trace("user", "We will meet at the quay.", 0.88),
      trace("mixed", "The gate opens at nine. Can you remember it?", 0.86),
      { ...trace("answer", "What is the code?", 0.84), agentText: "7921" },
    );
    const result = await llmFilterCandidates({ query: "What did we agree?", ranked: candidates }, {
      ...deps(async () => ({})), signal: AbortSignal.abort(),
    });
    expect(result.kept.map(c => c.candidate.refId)).toEqual(["user", "mixed", "answer"]);
  });

  it("preserves a distinct answer summary and semantic matches when topics are ambiguous", async () => {
    const candidates = ranked(
      trace("question", "What is the archive code?", 0.94, 1),
      { ...trace("summary", "Which door?", 0.9), summary: "Use the archive entrance." },
      trace("semantic", "Meet at the quay.", 0.86),
    );
    const result = await llmFilterCandidates(
      { query: "Where should we gather?", ranked: candidates },
      deps(async () => { throw new Error("offline"); }),
    );
    expect(result.kept.map(c => c.candidate.refId)).toEqual(["summary", "semantic"]);
  });

  it("does not suppress an explicit request to recall past questions", async () => {
    const candidates = ranked(trace("first", oldQuestion, 0.9, 1), trace("second", "What is the address?", 0.8));
    const result = await llmFilterCandidates(
      { query: "What questions did I ask earlier?", ranked: candidates },
      deps(async () => { throw new Error("offline"); }),
    );
    expect(result.kept).toEqual(candidates);
  });

  it("does not refill an empty fallback with unanswered questions", async () => {
    const candidates = ranked(trace("first", oldQuestion, 0.9, 1), trace("second", "What is the address?", 0.8));
    const result = await llmFilterCandidates({ query, ranked: candidates }, deps(async () => ({ value: { ranked: "bad" } })));
    expect(result.kept).toEqual([]);
    expect(result.dropped).toEqual(candidates);
  });
});
