import { describe, it, expect, afterEach } from "vitest";

import { rootLogger } from "../../../core/logger/index.js";
import {
  applySkillFeedback,
  attachSkillSubscriber,
  createSkillEventBus,
  runSkill,
  type RunSkillDeps,
  type SkillEvent,
} from "../../../core/skill/index.js";
import { createRewardEventBus } from "../../../core/reward/index.js";
import { createL2EventBus } from "../../../core/memory/l2/index.js";
import { fakeLlm } from "../../helpers/fake-llm.js";
import { makeTmpDb, type TmpDbHandle } from "../../helpers/tmp-db.js";
import type { EpisodeId, PolicyId, SkillId } from "../../../core/types.js";
import type { ToolCallDTO } from "../../../agent-contract/dto.js";
import {
  makeDraft,
  makeSkillConfig,
  seedPolicy,
  seedSkill,
  seedSessionOnly,
  seedTrace,
  vec,
} from "./_helpers.js";

let handle: TmpDbHandle | null = null;

function open(): TmpDbHandle {
  handle = makeTmpDb();
  return handle;
}

afterEach(() => {
  handle?.cleanup();
  handle = null;
});

function makeDeps(
  h: TmpDbHandle,
  overrides: Partial<RunSkillDeps> = {},
): { deps: RunSkillDeps; events: SkillEvent[] } {
  const bus = createSkillEventBus();
  const events: SkillEvent[] = [];
  bus.onAny((e) => events.push(e));
  const deps: RunSkillDeps = {
    repos: h.repos,
    embedder: null,
    llm: fakeLlm({
      completeJson: {
        "skill.crystallize": makeDraft(),
      },
    }),
    log: rootLogger.child({ channel: "core.skill" }),
    bus,
    config: makeSkillConfig(),
    ...overrides,
  };
  return { deps, events };
}

function seedFullCandidate(h: TmpDbHandle): {
  policyId: PolicyId;
  episodeId: EpisodeId;
} {
  const sessionId = "s_int";
  const episodeId = "ep_int" as EpisodeId;
  seedSessionOnly(h, sessionId);
  seedTrace(h, {
    episodeId: episodeId as string,
    sessionId,
    userText: "pip install cryptography failing",
    agentText: "apk add openssl-dev libffi-dev, retry pip install",
    reflection: "install system libs before pip",
    value: 0.9,
  });
  seedTrace(h, {
    episodeId: episodeId as string,
    sessionId,
    userText: "cryptography install retry",
    agentText: "apk add then retry pip install cryptography",
    value: 0.7,
  });
  const policy = seedPolicy(h, {
    id: "po_int" as PolicyId,
    sourceEpisodeIds: [episodeId],
    gain: 0.3,
    support: 3,
    status: "active",
  });
  return { policyId: policy.id, episodeId };
}

describe("skill/runSkill (integration)", () => {
  it("crystallizes a Chinese multi-episode tool workflow without resonance or tool coverage loss", async () => {
    const h = open();
    const episodeIds = ["ep_cn_1", "ep_cn_2"] as EpisodeId[];
    const toolCall: ToolCallDTO = {
      name: "execute_code",
      input: '{"code":"print(1)"}',
    };

    for (const [index, episodeId] of episodeIds.entries()) {
      const sessionId = `s_cn_${index}`;
      seedSessionOnly(h, sessionId);
      seedTrace(h, {
        episodeId,
        sessionId,
        userText: "在 Alpine 镜像中安装 cryptography 失败",
        agentText: "先执行 apk add openssl-dev，再执行 pip install cryptography",
        reflection: "先安装系统库，再重试 pip 安装",
        value: 0.9,
        tags: ["alpine", "pip"],
        toolCalls: [toolCall],
      });
    }

    const policy = seedPolicy(h, {
      id: "po_cn_workflow" as PolicyId,
      title: "Alpine 中先安装系统库再重试 pip",
      trigger: "Alpine 镜像中的 cryptography 安装失败",
      procedure: "先执行 apk add openssl-dev，再执行 pip install cryptography",
      verification: "cryptography 安装成功",
      boundary: "仅适用于 Alpine 镜像",
      support: 2,
      gain: 0.3,
      sourceEpisodeIds: episodeIds,
    });

    const prompts: unknown[] = [];
    const { deps, events } = makeDeps(h, {
      llm: fakeLlm({
        completeJson: {
          "skill.crystallize": (input) => {
            prompts.push(input);
            return makeDraft({
              name: "alpine_cryptography_fix",
              displayTitle: "Alpine cryptography 安装修复",
              summary: "在 Alpine 中先安装系统库，再重试 pip 安装 cryptography",
              preconditions: ["当前环境是 Alpine 镜像"],
              steps: [
                { title: "检查错误", body: "确认 pip install cryptography 安装失败" },
                { title: "安装系统库", body: "执行 apk add openssl-dev" },
                { title: "重新安装", body: "再次执行 pip install cryptography" },
              ],
              tools: ["execute_code"],
              tags: ["alpine", "pip"],
            });
          },
        },
      }),
      config: makeSkillConfig({ minSupport: 2, minGain: 0.1 }),
    });

    const result = await runSkill({ trigger: "manual", policyId: policy.id }, deps);

    expect(result).toMatchObject({ evaluated: 1, crystallized: 1, rejected: 0 });
    expect(events).toContainEqual(
      expect.objectContaining({
        kind: "skill.crystallized",
        policyId: policy.id,
      }),
    );
    expect(events.some((event) => event.kind === "skill.verification.failed")).toBe(false);

    const messages = prompts[0] as Array<{ role: string; content: string }>;
    expect(messages).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          role: "system",
          content: expect.stringContaining("简体中文"),
        }),
      ]),
    );
    const userMessage = messages.find((message) => message.role === "user");
    expect(userMessage).toBeDefined();
    const payload = JSON.parse(userMessage!.content) as { evidence_tools: string[] };
    expect(payload.evidence_tools).toEqual(["execute_code"]);
    expect(payload.evidence_tools).not.toContain('{"code":');

    const stored = h.repos.skills.list()[0]!;
    expect(stored.status).toBe("candidate");
    expect(stored.sourcePolicyIds).toContain(policy.id);
    expect(stored.procedureJson?.steps).toHaveLength(3);
  });

  it("crystallizes a fresh skill for an eligible policy", async () => {
    const h = open();
    const { policyId } = seedFullCandidate(h);
    const { deps, events } = makeDeps(h);
    const r = await runSkill({ trigger: "manual", policyId }, deps);
    expect(r.evaluated).toBe(1);
    expect(r.crystallized).toBe(1);
    expect(r.rejected).toBe(0);
    expect(events.some((e) => e.kind === "skill.crystallized")).toBe(true);
    const all = h.repos.skills.list();
    expect(all.length).toBe(1);
    expect(all[0]!.status).toBe("candidate");
    expect(all[0]!.sourcePolicyIds).toContain(policyId);
  });

  it("persists grounded policy steps when the LLM omits its steps", async () => {
    const h = open();
    const { policyId } = seedFullCandidate(h);
    const policy = h.repos.policies.getById(policyId)!;
    const { deps } = makeDeps(h, {
      llm: fakeLlm({
        completeJson: {
          "skill.crystallize": makeDraft({ steps: [] }),
        },
      }),
    });

    const r = await runSkill({ trigger: "manual", policyId }, deps);

    expect(r.crystallized).toBe(1);
    const stored = h.repos.skills.list()[0]!;
    expect(stored.procedureJson?.steps).toEqual([
      { title: policy.title, body: policy.procedure },
    ]);
    expect(stored.invocationGuide).not.toContain("Execute the fix");
  });

  it("rebuilds an existing skill when the policy has drifted", async () => {
    const h = open();
    const { policyId } = seedFullCandidate(h);
    const { deps } = makeDeps(h);
    await runSkill({ trigger: "manual", policyId }, deps);
    const before = h.repos.skills.list()[0]!;

    // Mutate the policy so updatedAt > skill.updatedAt. The orchestrator
    // stamped the skill with `nowMs()`, so push the policy's timestamp
    // comfortably past that.
    const current = h.repos.policies.getById(policyId)!;
    h.repos.policies.upsert({
      ...current,
      procedure: `${current.procedure}\n4. verify service restart`,
      gain: current.gain + 0.1,
      updatedAt: (before.updatedAt + 1000) as typeof current.updatedAt,
    });

    const run2 = makeDeps(h);
    const r = await runSkill({ trigger: "manual", policyId }, run2.deps);
    expect(r.rebuilt).toBe(1);
    expect(r.crystallized).toBe(0);
    expect(run2.events.some((e) => e.kind === "skill.rebuilt")).toBe(true);
    const after = h.repos.skills.getById(before.id)!;
    expect(after.updatedAt).toBeGreaterThanOrEqual(before.updatedAt);
  });

  it("skips when LLM is disabled", async () => {
    const h = open();
    const { policyId } = seedFullCandidate(h);
    const { deps, events } = makeDeps(h, {
      config: makeSkillConfig({ useLlm: false }),
    });
    const r = await runSkill({ trigger: "manual", policyId }, deps);
    expect(r.rejected).toBe(1);
    expect(r.crystallized).toBe(0);
    expect(events.some((e) => e.kind === "skill.failed" && e.stage === "crystallize")).toBe(
      true,
    );
  });

  it("emits policy and model details when skill crystallization is refused by the model", async () => {
    const h = open();
    const { policyId } = seedFullCandidate(h);
    const { deps, events } = makeDeps(h, {
      llm: fakeLlm({
        servedBy: "anthropic",
        model: "claude-test",
        completeJson: {
          "skill.crystallize": makeDraft({
            summary: "I am Claude, made by Anthropic. I cannot process this request.",
          }),
        },
      }),
    });

    const r = await runSkill({ trigger: "manual", policyId }, deps);
    expect(r.rejected).toBe(1);
    expect(r.crystallized).toBe(0);
    const failed = events.find(
      (e) => e.kind === "skill.failed" && e.stage === "crystallize",
    );
    expect(failed).toMatchObject({
      policyId,
      reason: "llm-refusal",
      modelRefusal: {
        provider: "openai_compatible",
        model: "claude-test",
        content: expect.stringContaining("I cannot process this request"),
      },
    });
  });

  it("applySkillFeedback updates η + status and emits", async () => {
    const h = open();
    const { policyId } = seedFullCandidate(h);
    const { deps } = makeDeps(h);
    await runSkill({ trigger: "manual", policyId }, deps);
    const sk = h.repos.skills.list()[0]!;
    const events: SkillEvent[] = [];
    deps.bus.onAny((e) => events.push(e));

    applySkillFeedback(sk.id as SkillId, "user.positive", deps);
    applySkillFeedback(sk.id as SkillId, "user.positive", deps);
    const post = h.repos.skills.getById(sk.id as SkillId)!;
    expect(post.eta).toBeGreaterThan(sk.eta);
    expect(events.some((e) => e.kind === "skill.eta.updated")).toBe(true);
  });

  it("resolves pending skill trials from reward.updated", async () => {
    const h = open();
    const episodeId = "ep_trial" as EpisodeId;
    const sessionId = "s_trial";
    seedSessionOnly(h, sessionId);
    seedTrace(h, {
      episodeId,
      sessionId,
      userText: "use the learned skill",
      agentText: "task completed successfully",
      value: 0.8,
    });
    const skill = seedSkill(h, { id: "sk_trial" as SkillId });
    h.repos.skillTrials.createPending({
      id: "st_trial",
      skillId: skill.id,
      sessionId,
      episodeId,
      traceId: null,
      turnId: null,
      toolCallId: "call_1",
      status: "pending",
      createdAt: Date.now(),
      resolvedAt: null,
      evidence: { source: "test" },
    });
    const skillBus = createSkillEventBus();
    const events: SkillEvent[] = [];
    skillBus.onAny((e) => events.push(e));
    const rewardBus = createRewardEventBus();
    const sub = attachSkillSubscriber({
      repos: h.repos,
      embedder: null,
      llm: null,
      log: rootLogger.child({ channel: "core.skill" }),
      bus: skillBus,
      l2Bus: createL2EventBus(),
      rewardBus,
      config: makeSkillConfig({ candidateTrials: 1 }),
    });

    rewardBus.emit({
      kind: "reward.updated",
      result: {
        episodeId,
        sessionId,
        rHuman: 0.8,
        humanScore: {
          rHuman: 0.8,
          axes: { goalAchievement: 1, processQuality: 1, userSatisfaction: 1 },
          reason: "success",
          source: "heuristic",
          model: null,
        },
        feedbackCount: 0,
        backprop: {
          updates: [],
          meanAbsValue: 0,
          maxPriority: 0,
          echoParams: { gamma: 0.9, decayHalfLifeDays: 30, now: Date.now() },
        },
        traceIds: [],
        timings: { summary: 0, score: 0, backprop: 0, persist: 0, total: 0 },
        warnings: [],
        startedAt: Date.now(),
        completedAt: Date.now(),
      },
    });
    await sub.flush();
    sub.dispose();

    const updated = h.repos.skills.getById(skill.id)!;
    expect(updated.trialsAttempted).toBe(1);
    expect(updated.trialsPassed).toBe(1);
    expect(updated.status).toBe("active");
    expect(events.some((e) => e.kind === "skill.eta.updated" && e.reason === "trial.pass"))
      .toBe(true);
    expect(h.repos.skillTrials.listPendingForEpisode(episodeId)).toHaveLength(0);
  });

  it("emits skill.failed when evidence is empty (e.g. redacted)", async () => {
    const h = open();
    const sessionId = "s_empty";
    const episodeId = "ep_empty" as EpisodeId;
    seedSessionOnly(h, sessionId);
    seedTrace(h, {
      episodeId: episodeId as string,
      sessionId,
      userText: "[REDACTED]",
      agentText: "[REDACTED]",
      value: 0.9,
    });
    const policy = seedPolicy(h, {
      id: "po_empty" as PolicyId,
      sourceEpisodeIds: [episodeId],
      support: 3,
      gain: 0.3,
    });
    const { deps, events } = makeDeps(h);
    const r = await runSkill({ trigger: "manual", policyId: policy.id }, deps);
    expect(r.rejected).toBe(0);
    expect(r.evaluated).toBe(1);
    expect(r.warnings[0]?.reason).toBe("no-evidence");
    expect(events.some((e) => e.kind === "skill.failed")).toBe(true);
  });

  it("sees live skills older than the newest 500 and does not mint a duplicate", async () => {
    const h = open();
    const { policyId } = seedFullCandidate(h);
    const baseTime = 1_700_000_000_000;
    const oldSkill = seedSkill(h, {
      id: "sk_old" as SkillId,
      name: "old_policy_skill",
      sourcePolicyIds: [policyId],
      status: "active",
      updatedAt: baseTime as ReturnType<typeof seedSkill>["updatedAt"],
      createdAt: baseTime as ReturnType<typeof seedSkill>["createdAt"],
    });
    for (let i = 0; i < 505; i++) {
      const ts = (baseTime + 1_000 + i) as ReturnType<typeof seedSkill>["updatedAt"];
      seedSkill(h, {
        id: `sk_newer_${i}` as SkillId,
        name: `newer_skill_${i}`,
        sourcePolicyIds: [`po_other_${i}` as PolicyId],
        status: "active",
        updatedAt: ts,
        createdAt: ts,
      });
    }
    const policy = h.repos.policies.getById(policyId)!;
    h.repos.policies.upsert({
      ...policy,
      updatedAt: baseTime as typeof policy.updatedAt,
    });

    let llmCalls = 0;
    const { deps } = makeDeps(h, {
      llm: fakeLlm({
        completeJson: {
          "skill.crystallize": () => {
            llmCalls += 1;
            return makeDraft({ name: "duplicate_skill_should_not_exist" });
          },
        },
      }),
    });

    const r = await runSkill({ trigger: "l2.policy.induced", policyId }, deps);
    expect(llmCalls).toBe(0);
    expect(r.crystallized).toBe(0);
    expect(h.repos.skills.findLiveByPolicyId(policyId)?.id).toBe(oldSkill.id);
    expect(h.repos.skills.getByName("duplicate_skill_should_not_exist")).toBeNull();
  });

  it("drops a crystallized draft when another live skill appears during the LLM call", async () => {
    const h = open();
    const { policyId } = seedFullCandidate(h);
    const { deps, events } = makeDeps(h, {
      llm: fakeLlm({
        completeJson: {
          "skill.crystallize": () => {
            seedSkill(h, {
              id: "sk_winner" as SkillId,
              name: "winner_skill",
              sourcePolicyIds: [policyId],
              status: "candidate",
            });
            return makeDraft({ name: "stale_loser_skill" });
          },
        },
      }),
    });

    const r = await runSkill({ trigger: "l2.policy.induced", policyId }, deps);
    expect(r.crystallized).toBe(0);
    expect(r.rejected).toBe(0);
    expect(r.superseded).toBe(1);
    expect(r.warnings).toContainEqual({
      policyId,
      reason: "superseded-by-live-skill",
    });
    expect(events.some((e) => e.kind === "skill.crystallized")).toBe(false);
    expect(events).toContainEqual(
      expect.objectContaining({
        kind: "skill.failed",
        policyId,
        stage: "persist",
        reason: "superseded-by-live-skill",
      }),
    );
    expect(h.repos.skills.getByName("winner_skill")).not.toBeNull();
    expect(h.repos.skills.getByName("stale_loser_skill")).toBeNull();
    expect(h.repos.skills.findLiveByPolicyId(policyId)?.id).toBe("sk_winner");
  });

  it("suffixes a colliding skill name on crystallize instead of overwriting an existing row", async () => {
    const h = open();
    const { policyId } = seedFullCandidate(h);
    const existing = seedSkill(h, {
      id: "sk_existing_name" as SkillId,
      name: "shared_skill_name",
      sourcePolicyIds: ["po_unrelated" as PolicyId],
      status: "active",
    });
    const { deps } = makeDeps(h, {
      llm: fakeLlm({
        completeJson: {
          "skill.crystallize": makeDraft({ name: "shared_skill_name" }),
        },
      }),
    });

    const r = await runSkill({ trigger: "manual", policyId }, deps);
    expect(r.crystallized).toBe(1);
    expect(h.repos.skills.getById(existing.id)?.name).toBe("shared_skill_name");
    expect(h.repos.skills.findLiveByPolicyId(policyId)?.name).toBe("shared_skill_name_2");
  });
});
