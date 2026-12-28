import { afterEach, describe, expect, it } from "vitest";

import { wrapRetrievalRepos } from "../../../core/pipeline/retrieval-repos.js";
import type {
  EmbeddingVector,
  EpisodeId,
  SessionId,
  TraceId,
  TraceRow,
} from "../../../core/types.js";
import { makeTmpDb, type TmpDbHandle } from "../../helpers/tmp-db.js";

function vector(values: number[]): EmbeddingVector {
  return Float32Array.from(values);
}

describe("pipeline/retrieval-repos", () => {
  let handle: TmpDbHandle | null = null;

  afterEach(() => {
    handle?.cleanup();
    handle = null;
  });

  it("applies trace namespace visibility before channel Top-K", () => {
    handle = makeTmpDb({ agent: "openclaw" });
    const now = 1_700_000_000_000;

    for (const profileId of ["main", "other"]) {
      const sessionId = `session-${profileId}` as SessionId;
      const episodeId = `episode-${profileId}` as EpisodeId;
      handle.repos.sessions.upsert({
        id: sessionId,
        agent: "openclaw",
        ownerAgentKind: "openclaw",
        ownerProfileId: profileId,
        ownerWorkspaceId: null,
        startedAt: now,
        lastSeenAt: now,
        meta: {},
      });
      handle.repos.episodes.upsert({
        id: episodeId,
        sessionId,
        ownerAgentKind: "openclaw",
        ownerProfileId: profileId,
        ownerWorkspaceId: null,
        startedAt: now,
        endedAt: null,
        traceIds: [],
        rTask: null,
        status: "open",
      });
      handle.repos.traces.insert({
        id: `trace-${profileId}` as TraceId,
        episodeId,
        sessionId,
        ownerAgentKind: "openclaw",
        ownerProfileId: profileId,
        ownerWorkspaceId: null,
        ts: now,
        userText: `${profileId} fact`,
        agentText: "reply",
        summary: null,
        share: null,
        toolCalls: [],
        agentThinking: null,
        reflection: null,
        value: 0.8,
        alpha: 0.5,
        rHuman: null,
        priority: 0.8,
        tags: [],
        errorSignatures: [],
        vecSummary: profileId === "other" ? vector([1, 0]) : vector([0.9, 0.1]),
        vecAction: null,
        turnId: now,
        schemaVersion: 1,
      } as TraceRow);
    }

    const unwrapped = handle.repos.traces.searchByVector(vector([1, 0]), 1);
    expect(unwrapped[0]?.id).toBe("trace-other");

    const wrapped = wrapRetrievalRepos(handle.repos, {
      agentKind: "openclaw",
      profileId: "main",
    });
    const visible = wrapped.traces.searchByVector(vector([1, 0]), 1);
    expect(visible[0]?.id).toBe("trace-main");
  });

  it("preserves trace summaries in getManyByIds and searchByErrorSignature", () => {
    handle = makeTmpDb({ agent: "openclaw" });
    const now = 1_700_000_000_000;
    const sessionId = "session-sum" as SessionId;
    const episodeId = "episode-sum" as EpisodeId;
    handle.repos.sessions.upsert({
      id: sessionId,
      agent: "openclaw",
      ownerAgentKind: "openclaw",
      ownerProfileId: "main",
      ownerWorkspaceId: null,
      startedAt: now,
      lastSeenAt: now,
      meta: {},
    });
    handle.repos.episodes.upsert({
      id: episodeId,
      sessionId,
      ownerAgentKind: "openclaw",
      ownerProfileId: "main",
      ownerWorkspaceId: null,
      startedAt: now,
      endedAt: null,
      traceIds: [],
      rTask: null,
      status: "open",
    });
    handle.repos.traces.insert({
      id: "trace-with-summary" as TraceId,
      episodeId,
      sessionId,
      ownerAgentKind: "openclaw",
      ownerProfileId: "main",
      ownerWorkspaceId: null,
      ts: now,
      userText: "very long raw turn text",
      agentText: "raw reply",
      summary: "Compressed fact: restart viewer after updating keys",
      share: null,
      toolCalls: [],
      agentThinking: null,
      reflection: null,
      value: 0.8,
      alpha: 0.5,
      rHuman: null,
      priority: 0.8,
      tags: [],
      errorSignatures: ["ECONNRESET"],
      vecSummary: vector([1, 0]),
      vecAction: null,
      turnId: now,
      schemaVersion: 1,
    } as TraceRow);
    handle.repos.traces.insert({
      id: "trace-null-summary" as TraceId,
      episodeId,
      sessionId,
      ownerAgentKind: "openclaw",
      ownerProfileId: "main",
      ownerWorkspaceId: null,
      ts: now + 1,
      userText: "another raw turn",
      agentText: "reply",
      summary: null,
      share: null,
      toolCalls: [],
      agentThinking: null,
      reflection: null,
      value: 0.7,
      alpha: 0.5,
      rHuman: null,
      priority: 0.7,
      tags: [],
      errorSignatures: ["ECONNRESET"],
      vecSummary: vector([0, 1]),
      vecAction: null,
      turnId: now + 1,
      schemaVersion: 1,
    } as TraceRow);

    const wrapped = wrapRetrievalRepos(handle.repos, {
      agentKind: "openclaw",
      profileId: "main",
    });

    const byIds = wrapped.traces.getManyByIds([
      "trace-with-summary" as TraceId,
      "trace-null-summary" as TraceId,
    ]);
    expect(byIds.find((r) => r.id === "trace-with-summary")?.summary).toBe(
      "Compressed fact: restart viewer after updating keys",
    );
    expect(byIds.find((r) => r.id === "trace-null-summary")?.summary).toBeNull();

    const byError = wrapped.traces.searchByErrorSignature(["ECONNRESET"], 10);
    expect(byError.find((r) => r.id === "trace-with-summary")?.summary).toBe(
      "Compressed fact: restart viewer after updating keys",
    );
    expect(byError.find((r) => r.id === "trace-null-summary")?.summary).toBeNull();
  });
});
