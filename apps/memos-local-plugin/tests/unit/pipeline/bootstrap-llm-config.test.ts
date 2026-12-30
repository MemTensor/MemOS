import { afterEach, describe, expect, it, vi } from "vitest";

import { makeTmpHome, type TmpHomeContext } from "../../helpers/tmp-home.js";
import type {
  LlmCallOptions,
  LlmClient,
  LlmClientStats,
  LlmConfig,
  LlmMessage,
  LlmProviderName,
} from "../../../core/llm/types.js";
import type { MemoryCore } from "../../../agent-contract/memory-core.js";

const capturedLlmConfigs: LlmConfig[] = [];

function fakeLlmClient(config: LlmConfig): LlmClient {
  return {
    provider: config.provider as LlmProviderName,
    model: config.model,
    canStream: false,
    async complete(_messages: LlmMessage[] | string, _opts?: LlmCallOptions) {
      return {
        text: "{}",
        provider: config.provider as LlmProviderName,
        model: config.model,
        servedBy: config.provider as LlmProviderName,
        durationMs: 0,
      };
    },
    async completeJson<T>() {
      return {
        value: {} as T,
        raw: "{}",
        provider: config.provider as LlmProviderName,
        model: config.model,
        servedBy: config.provider as LlmProviderName,
        durationMs: 0,
      };
    },
    async *stream() {
      yield { delta: "", done: true };
    },
    stats(): LlmClientStats {
      return {
        requests: 0,
        hostFallbacks: 0,
        failures: 0,
        retries: 0,
        totalPromptTokens: 0,
        totalCompletionTokens: 0,
        lastOkAt: null,
        lastError: null,
        lastStatus: null,
      };
    },
    resetStats() {},
    async close() {},
  };
}

vi.mock("../../../core/llm/client.js", () => ({
  createLlmClient: (config: LlmConfig) => {
    capturedLlmConfigs.push(config);
    return fakeLlmClient(config);
  },
}));

describe("bootstrapMemoryCore dedicated LLM config", () => {
  let home: TmpHomeContext | null = null;
  let core: MemoryCore | null = null;

  afterEach(async () => {
    if (core) await core.shutdown();
    if (home) await home.cleanup();
    core = null;
    home = null;
    capturedLlmConfigs.length = 0;
    vi.resetModules();
  });

  it("forwards OpenRouter provider routing to dedicated LLM clients", async () => {
    const { bootstrapMemoryCore } = await import("../../../core/pipeline/memory-core.js");
    home = await makeTmpHome({
      agent: "openclaw",
      configYaml: `
llm:
  provider: local_only
  model: main
skillEvolver:
  provider: openai_compatible
  endpoint: https://openrouter.ai/api/v1
  openRouter: true
  model: skill-model
  apiKey: sk-test
  maxTokens: 6144
  headers:
    X-Evolver: skill-header
  providerIgnore:
    - together
  providerOrder:
    - anthropic
l3Llm:
  provider: openai_compatible
  endpoint: https://llm-proxy.example.com/v1
  openRouter: true
  model: l3-model
  apiKey: sk-test
  maxTokens: 8192
  headers:
    X-L3: l3-header
  providerIgnore:
    - novita
  providerOrder:
    - openai
  reasoning:
    enabled: true
    maxTokens: 4000
`,
    });

    core = await bootstrapMemoryCore({
      agent: "openclaw",
      home: home.home,
      config: home.config,
      pkgVersion: "bootstrap-test",
    });

    expect(capturedLlmConfigs.find((cfg) => cfg.model === "skill-model")).toMatchObject({
      providerIgnore: ["together"],
      providerOrder: ["anthropic"],
      openRouter: true,
      maxTokens: 6_144,
      headers: { "X-Evolver": "skill-header" },
    });
    expect(capturedLlmConfigs.find((cfg) => cfg.model === "l3-model")).toMatchObject({
      providerIgnore: ["novita"],
      providerOrder: ["openai"],
      openRouter: true,
      reasoning: { enabled: true, maxTokens: 4_000 },
      maxTokens: 8_192,
      headers: { "X-L3": "l3-header" },
    });
  });

  it("normalizes missing dedicated OpenRouter flags to false", async () => {
    const { bootstrapMemoryCore } = await import("../../../core/pipeline/memory-core.js");
    home = await makeTmpHome({
      agent: "openclaw",
      configYaml: `
llm:
  provider: local_only
  model: main
skillEvolver:
  provider: openai_compatible
  model: skill-model
l3Llm:
  provider: openai_compatible
  model: l3-model
`,
    });
    const config = {
      ...home.config,
      skillEvolver: { ...home.config.skillEvolver, openRouter: undefined },
      l3Llm: { ...home.config.l3Llm, openRouter: undefined },
    } as unknown as typeof home.config;

    core = await bootstrapMemoryCore({
      agent: "openclaw",
      home: home.home,
      config,
      pkgVersion: "bootstrap-test",
    });

    expect(capturedLlmConfigs.find((cfg) => cfg.model === "skill-model")?.openRouter).toBe(false);
    expect(capturedLlmConfigs.find((cfg) => cfg.model === "l3-model")?.openRouter).toBe(false);
  });

  it("passes skillEvolver.chatgpt through and inherits the main llm endpoint/key for its fallback", async () => {
    const { bootstrapMemoryCore } = await import("../../../core/pipeline/memory-core.js");
    home = await makeTmpHome({
      agent: "openclaw",
      configYaml: `
llm:
  provider: openai_compatible
  endpoint: https://openrouter.ai/api/v1
  apiKey: sk-main
  model: main
skillEvolver:
  provider: chatgpt
  model: skill-fallback-model
  chatgpt:
    model: chatgpt-model
    fallback: true
`,
    });

    core = await bootstrapMemoryCore({
      agent: "openclaw",
      home: home.home,
      config: home.config,
      pkgVersion: "bootstrap-test",
    });

    expect(capturedLlmConfigs.find((cfg) => cfg.model === "skill-fallback-model")).toMatchObject({
      provider: "chatgpt",
      endpoint: "https://openrouter.ai/api/v1",
      apiKey: "sk-main",
      chatgpt: { model: "chatgpt-model", fallback: true },
    });
  });

  it("keeps ChatGPT slots active without a fallback model, including disabled fallback", async () => {
    const { bootstrapMemoryCore } = await import("../../../core/pipeline/memory-core.js");
    home = await makeTmpHome({
      agent: "openclaw",
      configYaml: `
llm:
  provider: openai_compatible
  endpoint: https://example.invalid/v1
  model: main
  maxRetries: 0
skillEvolver:
  provider: chatgpt
  chatgpt:
    model: skill-plan
    fallback: false
l3Llm:
  provider: chatgpt
  endpoint: "  "
  apiKey: " "
  chatgpt:
    model: l3-plan
`,
    });
    core = await bootstrapMemoryCore({ agent: "openclaw", home: home.home, config: home.config, pkgVersion: "test" });
    const slots = capturedLlmConfigs.filter((c) => c.provider === "chatgpt");
    expect(slots).toHaveLength(2);
    expect(slots.map((c) => c.maxRetries)).toEqual([0, 0]);
    expect(slots[0].chatgpt).toMatchObject({ model: "skill-plan", fallback: false });
    expect(slots[1]).toMatchObject({ endpoint: "https://example.invalid/v1", chatgpt: { model: "l3-plan" } });
  });

  it("does not inherit the main llm endpoint/key for non-chatgpt skill evolvers", async () => {
    const { bootstrapMemoryCore } = await import("../../../core/pipeline/memory-core.js");
    home = await makeTmpHome({
      agent: "openclaw",
      configYaml: `
llm:
  provider: openai_compatible
  endpoint: https://openrouter.ai/api/v1
  apiKey: sk-main
  model: main
skillEvolver:
  provider: openai_compatible
  model: skill-model
`,
    });

    core = await bootstrapMemoryCore({
      agent: "openclaw",
      home: home.home,
      config: home.config,
      pkgVersion: "bootstrap-test",
    });

    const evolver = capturedLlmConfigs.find((cfg) => cfg.model === "skill-model");
    expect(evolver?.endpoint).toBe("");
    expect(evolver?.apiKey).toBe("");
  });

  it("never copies a non-OpenAI-compatible main llm key into a chatgpt slot", async () => {
    const { bootstrapMemoryCore } = await import("../../../core/pipeline/memory-core.js");
    home = await makeTmpHome({
      agent: "openclaw",
      configYaml: `
llm:
  provider: anthropic
  endpoint: https://api.anthropic.com
  apiKey: sk-ant-main
  model: main
skillEvolver:
  provider: chatgpt
  model: skill-fallback-model
`,
    });

    core = await bootstrapMemoryCore({
      agent: "openclaw",
      home: home.home,
      config: home.config,
      pkgVersion: "bootstrap-test",
    });

    const evolver = capturedLlmConfigs.find((cfg) => cfg.model === "skill-fallback-model");
    expect(evolver?.provider).toBe("chatgpt");
    expect(evolver?.endpoint).toBe("");
    expect(evolver?.apiKey).toBe("");
  });

  it("inherits the main endpoint/key only as a pair (a slot endpoint alone gets no main key)", async () => {
    const { bootstrapMemoryCore } = await import("../../../core/pipeline/memory-core.js");
    home = await makeTmpHome({
      agent: "openclaw",
      configYaml: `
llm:
  provider: openai_compatible
  endpoint: https://openrouter.ai/api/v1
  apiKey: sk-main
  model: main
skillEvolver:
  provider: chatgpt
  model: skill-fallback-model
  endpoint: http://127.0.0.1:8080/v1
`,
    });

    core = await bootstrapMemoryCore({
      agent: "openclaw",
      home: home.home,
      config: home.config,
      pkgVersion: "bootstrap-test",
    });

    const evolver = capturedLlmConfigs.find((cfg) => cfg.model === "skill-fallback-model");
    expect(evolver?.endpoint).toBe("http://127.0.0.1:8080/v1");
    expect(evolver?.apiKey).toBe("");
  });

  it("wires l3Llm.chatgpt and inherits the main llm endpoint/key like skillEvolver", async () => {
    const { bootstrapMemoryCore } = await import("../../../core/pipeline/memory-core.js");
    home = await makeTmpHome({
      agent: "openclaw",
      configYaml: `
llm:
  provider: openai_compatible
  endpoint: https://openrouter.ai/api/v1
  apiKey: sk-main
  model: main
l3Llm:
  provider: chatgpt
  model: l3-fallback-model
  chatgpt:
    model: chatgpt-l3-model
`,
    });

    core = await bootstrapMemoryCore({
      agent: "openclaw",
      home: home.home,
      config: home.config,
      pkgVersion: "bootstrap-test",
    });

    expect(capturedLlmConfigs.find((cfg) => cfg.model === "l3-fallback-model")).toMatchObject({
      provider: "chatgpt",
      endpoint: "https://openrouter.ai/api/v1",
      apiKey: "sk-main",
      chatgpt: { model: "chatgpt-l3-model" },
    });
  });
});
