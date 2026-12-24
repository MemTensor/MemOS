import { it, expect, vi, afterEach, beforeEach } from "vitest";
import { mkdtempSync, rmSync, readFileSync, writeFileSync, existsSync } from "node:fs";
import { join } from "node:path";
import { openCodeHooks } from "../../../adapters/orca/opencode.js";
import { install, configured, uninstall } from "../../../adapters/orca/install.js";
import { createOrcaMemory } from "../../../adapters/orca/memory.js";
import { LocalEmbeddingProvider } from "../../../core/embedding/providers/local.js";
import { WorkspaceActivity } from "../../../server/workspace-activity.js";
import { clients } from "../../../adapters/orca/viewer.js";
import Database from "better-sqlite3";

let dir: string;
beforeEach(() => {
  dir = mkdtempSync("/tmp/oc-test-");
  vi.stubEnv("MEMOS_HOME", "");
  vi.stubEnv("MEMOS_CONFIG_FILE", "");
  vi.spyOn(LocalEmbeddingProvider.prototype, "embed").mockImplementation(async (texts) =>
    texts.map(() => Array.from({ length: 384 }, (_, i) => (i === 0 ? 1 : 0))),
  );
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  rmSync(dir, { recursive: true, force: true });
});
const msg = { sessionID: "one", messageID: "user1" };
const parts = [
  { type: "text", text: "secret prior context", synthetic: true },
  { type: "text", text: "Bluebird launch code?" },
  { type: "file", url: "private" },
];
function event(type: string, properties: Record<string, unknown>) {
  return { event: { type, properties } };
}
const assistant = { id: "a1", sessionID: "one", parentID: "user1", role: "assistant" };
const text = { sessionID: "one", messageID: "a1", id: "p1", type: "text", text: "Bluebird: BB-21" };
const done = event("message.updated", {
  info: { ...assistant, finish: "stop", time: { completed: 12345 } },
});
it("recalls once per user turn without modifying the saved question and captures only final text", async () => {
  const send = vi.fn(async () => "recalled information");
  const hooks = openCodeHooks(send);
  const output = { message: { id: "user1" }, parts: structuredClone(parts) };
  await hooks["chat.message"](msg, output);
  await hooks["chat.message"](msg, output);
  expect(output.parts).toEqual(parts);
  const system = {
    messages: [
      { info: { role: "user", sessionID: "one", id: "user1" }, parts: structuredClone(parts) },
    ],
  };
  await hooks["experimental.chat.messages.transform"]({}, system);
  await hooks["experimental.chat.messages.transform"]({}, system);
  expect(system.messages[0].parts[1].text).toBe("Bluebird launch code?\n\nrecalled information");
  await hooks.event(event("message.part.updated", { part: { ...text, text: "draft" } }));
  await hooks.event(
    event("message.part.updated", {
      part: { ...text, id: "p2", type: "reasoning", text: "secret" },
    }),
  );
  await hooks.event(event("message.part.updated", { part: text }));
  await hooks.event(
    event("message.updated", {
      info: { ...assistant, id: "tool-message", finish: "tool-calls", time: { completed: 1 } },
    }),
  );
  await hooks.event(
    event("message.updated", {
      info: { ...assistant, parentID: "old", finish: "stop", time: { completed: 1 } },
    }),
  );
  expect(send).toHaveBeenCalledTimes(1);
  await hooks.event(done);
  await hooks.event(done);
  expect(send.mock.calls.map((c) => c[0])).toEqual([
    {
      hook_event_name: "UserPromptSubmit",
      session_id: "one",
      prompt_id: "user1",
      prompt: "Bluebird launch code?",
    },
    {
      hook_event_name: "Stop",
      session_id: "one",
      prompt_id: "user1",
      last_assistant_message: "Bluebird: BB-21",
    },
  ]);
});
it("ignores subagent, aborted and stale turns, including delayed recall responses", async () => {
  let resolve!: (s: string) => void;
  const send = vi.fn(() => new Promise<string>((r) => (resolve = r)));
  const hooks = openCodeHooks(send);
  await hooks.event(event("session.created", { info: { id: "child", parentID: "one" } }));
  await hooks["chat.message"]({ ...msg, sessionID: "child" }, { message: { id: "user1" }, parts });
  expect(send).not.toHaveBeenCalled();
  const request = hooks["chat.message"](msg, { message: { id: "user1" }, parts });
  await hooks.event(event("session.error", { sessionID: "one" }));
  resolve("discard");
  await request;
  const system = { messages: [] };
  await hooks["experimental.chat.messages.transform"]({}, system);
  await hooks.event(event("message.part.updated", { part: text }));
  await hooks.event(done);
  expect(system.messages).toEqual([]);
  expect(send).toHaveBeenCalledTimes(1);
});
it("installs one OpenCode plugin, upgrades the previous manifest and preserves foreign files", () => {
  const base = join(dir, "mem"),
    script = "/tmp/cli.js";
  const files = { claude: join(dir, "c"), codex: join(dir, "x") };
  const oc = join(dir, "plugin.js");
  install(base, script, files);
  const added = { ...files, opencode: oc };
  install(base, script, added);
  install(base, script, added);
  expect(configured(base, added).opencode).toBe(true);
  expect(readFileSync(oc, "utf8")).toContain("export default");
  uninstall(base, added);
  expect(existsSync(oc)).toBe(false);
  writeFileSync(oc, "another plugin");
  expect(() => install(base, script, added)).toThrow();
  expect(readFileSync(oc, "utf8")).toBe("another plugin");
  expect(existsSync(files.claude)).toBe(false);
});
it.each(["claude", "codex"] as const)(
  "shares and attributes OpenCode turns with %s in both directions",
  async (host) => {
    const memory = await createOrcaMemory(dir);
    const submit = {
      hook_event_name: "UserPromptSubmit",
      session_id: "same",
      prompt: "Bluebird launch code?",
    };
    try {
      await memory.handle(host, submit);
      await memory.handle(host, {
        hook_event_name: "Stop",
        session_id: "same",
        last_assistant_message: "Bluebird code BB-20",
      });
      const hooks = openCodeHooks(
        async (e) => (await memory.handle("opencode", e))?.hookSpecificOutput.additionalContext,
      );
      await hooks["chat.message"](msg, { message: { id: "user1" }, parts });
      const system = {
        messages: [
          { info: { role: "user", sessionID: "one", id: "user1" }, parts: structuredClone(parts) },
        ],
      };
      await hooks["experimental.chat.messages.transform"]({}, system);
      expect(system.messages[0].parts[1].text).toContain("BB-20");
      await hooks.event(event("message.part.updated", { part: text }));
      await hooks.event(done);
      const ret = await memory.handle(host, { ...submit, session_id: "reader" });
      expect(ret?.hookSpecificOutput.additionalContext).toContain("BB-21");
      const db = new Database(join(dir, "data", "memos.db"), { readonly: true });
      try {
        const events = new WorkspaceActivity(db, "orca", clients).summary("demo").events;
        expect(events.filter((e) => e.agent === "opencode")).toHaveLength(2);
        expect(
          events.find((e) => e.agent === "opencode" && e.kind === "recall")?.sources[0].agent,
        ).toBe(host);
        expect(
          events
            .find((e) => e.session === host + ":reader")
            ?.sources.some((s) => s.agent === "opencode"),
        ).toBe(true);
      } finally {
        db.close();
      }
    } finally {
      await memory.close();
    }
  },
);

it("keeps Memmy packets out of stored user text and skips ordinary terminals", async () => {
  const send = vi.fn(async () => undefined);
  const hooks = openCodeHooks(send);
  await hooks["chat.message"](msg, {
    message: { id: "user1" },
    parts: [
      {
        type: "text",
        text: "<memmy_memory_context source='test'>history</memmy_memory_context>\n<current_user_request>user only</current_user_request>",
      },
    ],
  });
  expect(send).toHaveBeenCalledWith(expect.objectContaining({ prompt: "user only" }));
  const { openCodePlugin } = await import("../../../adapters/orca/opencode.js");
  expect(await openCodePlugin({ directory: dir }, "node", "cli", dir, {})).toEqual({});
});
it("uses the OpenCode 2 context hook, only captures the final successful step and disposes listeners", async () => {
  const { setupV2 } = await import("../../../adapters/orca/opencode.js");
  const hooks = new Map();
  const dispose = vi.fn();
  const send = vi.fn(async (_data: unknown) => "history");
  let emit!: (type: string, data?: object) => Promise<void>;
  const ctx = {
    session: {
      get: async ({ sessionID }: { sessionID: string }) => ({
        parentID: sessionID === "child" ? "main" : undefined,
      }),
      hook: async (name: string, fn: unknown) => {
        hooks.set(name, fn);
        return { dispose };
      },
    },
    event: {
      subscribe: ({ signal }: { signal: AbortSignal }) => {
        const stream = new TransformStream();
        const writer = stream.writable.getWriter();
        emit = async (type, data = {}) => {
          await writer.write({ type, data: { sessionID: "main", ...data } });
        };
        signal.addEventListener("abort", () => writer.close());
        return stream.readable;
      },
    },
  };
  const shutdown = await setupV2(ctx, send);
  const input = { sessionID: "main", messageID: "prompt", prompt: { text: "test prompt" } };
  await hooks.get("prompt")({ ...input, sessionID: "child" });
  await hooks.get("prompt")(input);
  const system: { text: string }[] = [];
  await hooks.get("context")({ sessionID: "main", system });
  expect(system).toEqual([{ type: "text", text: "history" }]);
  expect(input.prompt.text).toBe("test prompt");
  for (const id of ["a", "b"]) {
    await emit("session.step.started", { assistantMessageID: id });
    await emit("session.text.ended", { assistantMessageID: id, ordinal: 0, text: id });
    await emit("session.step.ended", {
      assistantMessageID: id,
      finish: id === "a" ? "tool-calls" : "stop",
    });
  }
  await emit("session.execution.succeeded");
  await emit("session.execution.succeeded");
  await hooks.get("prompt")({ ...input, messageID: "next" });
  await emit("session.execution.interrupted");
  await emit("session.execution.succeeded");
  await shutdown();
  expect(send.mock.calls.map((c) => c[0])).toMatchObject([
    { hook_event_name: "UserPromptSubmit", prompt: "test prompt" },
    { hook_event_name: "Stop", last_assistant_message: "b", prompt_id: "prompt" },
    { hook_event_name: "UserPromptSubmit", prompt_id: "next" },
  ]);
  expect(dispose).toHaveBeenCalledTimes(2);
});

it("finishes terminal Stop delivery before the one-shot OpenCode runtime can exit", async () => {
  const { openCodePlugin } = await import("../../../adapters/orca/opencode.js");
  const script = join(dir, "test-hook.cjs");
  writeFileSync(
    script,
    `
    const fs = require("node:fs");
    const data = JSON.parse(fs.readFileSync(0, "utf8"));
    if (data.hook_event_name === "Stop") fs.writeFileSync("saved",data.last_assistant_message);
  `,
  );
  const hooks = await openCodePlugin({ directory: dir }, process.execPath, script, dir, {
    ORCA_PANE_KEY: "pane",
    ORCA_WORKTREE_ID: "test",
  });
  await hooks["chat.message"]!(msg, { message: { id: "user1" }, parts });
  await hooks.event!(event("message.part.updated", { part: text }));
  // A CLI can exit as soon as its synchronous event handlers return.
  const completion = hooks.event!(done);
  const delivered = existsSync(join(dir, "saved"));
  await completion;
  expect(delivered).toBe(true);
  expect(readFileSync(join(dir, "saved"), "utf8")).toBe(text.text);
});
