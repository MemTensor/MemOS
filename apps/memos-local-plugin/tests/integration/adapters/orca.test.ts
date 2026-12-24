import Database from "better-sqlite3";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { createOrcaMemory } from "../../../adapters/orca/memory.js";

import { workspaceFor } from "../../../adapters/orca/workspace.js";
import { LocalEmbeddingProvider } from "../../../core/embedding/providers/local.js";
import { hookConfig, readBounded } from "../../../adapters/orca/hooks.js";
import { createServer, createConnection } from "node:net";

// CI has no model cache. Exercise real MemoryCore and SQLite without network or model downloads.
beforeEach(() => {
  vi.stubEnv("MEMOS_HOME", "");
  vi.stubEnv("MEMOS_CONFIG_FILE", "");
  vi.spyOn(LocalEmbeddingProvider.prototype, "embed").mockImplementation(async (texts) =>
    texts.map(() => Array.from({ length: 384 }, (_, i) => (i === 0 ? 1 : 0))),
  );
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

it("requires an Orca terminal and isolates worktrees", () => {
  const env = { ORCA_WORKTREE_ID: "one", ORCA_PANE_KEY: "pane" };
  expect(workspaceFor({}, process.cwd())).toBeUndefined();
  expect(workspaceFor({ ORCA_WORKTREE_ID: "one" }, process.cwd())).toBeUndefined();
  const id = workspaceFor(env, process.cwd());
  expect(id).toBeTruthy();
  expect(workspaceFor({ ...env, ORCA_PANE_KEY: "another" }, process.cwd())).toBe(id);
  expect(workspaceFor({ ...env, ORCA_WORKTREE_ID: "two" }, process.cwd())).not.toBe(id);
});

const chat = {
  ORCA_STRUCTURED_SESSION: "1",
  ORCA_AGENT_SESSION_ID: "8abf8d32-24e4-4636-b7f0-4c0e31567318",
  ORCA_USER_DATA_PATH: "/tmp/orca-test",
  ORCA_CLI_COMMAND: "/Applications/Orca.app/Contents/Resources/bin/orca",
};
const place = {
  orcaSessionId: chat.ORCA_AGENT_SESSION_ID,
  worktreeId: "one",
  kind: "chat",
  hostId: "local",
};

it("shares native Chat memory with the matching terminal only", () => {
  const lookup = vi.fn(() => ({ ok: true, result: { places: [place] } }));
  const cwd = process.cwd();
  const terminal = workspaceFor({ ORCA_WORKTREE_ID: "one", ORCA_PANE_KEY: "pane" }, cwd);
  expect(workspaceFor(chat, cwd, lookup)).toBe(terminal);
  expect(lookup).toHaveBeenCalledWith(chat.ORCA_USER_DATA_PATH, chat.ORCA_AGENT_SESSION_ID);
  expect(workspaceFor(chat, tmpdir(), lookup)).not.toBe(terminal);
  expect(
    workspaceFor(chat, cwd, () => ({
      ok: true,
      result: { places: [{ ...place, worktreeId: "two" }] },
    })),
  ).not.toBe(terminal);
});

it("retries a timed-out native Chat lookup once using the original profile and session", () => {
  const lookup = vi
    .fn(() => ({ ok: true, result: { places: [place] } }))
    .mockImplementationOnce(() => {
      throw Object.assign(new Error("agent show"), { code: "ETIMEDOUT" });
    });
  const cwd = process.cwd();
  const expected = workspaceFor({ ORCA_WORKTREE_ID: "one", ORCA_PANE_KEY: "pane" }, cwd);
  expect(workspaceFor(chat, cwd, lookup)).toBe(expected);
  const args = [chat.ORCA_USER_DATA_PATH, chat.ORCA_AGENT_SESSION_ID];
  expect(lookup.mock.calls).toEqual([args, args]);
});

it("bounds lookup retries and rejects ambiguous or remote results even after a timeout", () => {
  const env = { ...chat, ORCA_PANE_KEY: "pane", ORCA_WORKTREE_ID: "untrusted" };
  const timeout = (): never => {
    throw Object.assign(new Error("agent show"), { code: "ETIMEDOUT" });
  };
  const stalled = vi.fn(timeout);
  expect(workspaceFor(env, process.cwd(), stalled)).toBeUndefined();
  expect(stalled).toHaveBeenCalledTimes(2);
  for (const places of [
    [place, place],
    [{ ...place, hostId: "remote" }],
    [{ ...place, orcaSessionId: "other" }],
  ]) {
    const lookup = vi.fn(() => ({ ok: true, result: { places } })).mockImplementationOnce(timeout);
    expect(workspaceFor(env, process.cwd(), lookup)).toBeUndefined();
    expect(lookup).toHaveBeenCalledTimes(2);
  }
  const invalid = vi.fn(() => {
    throw new Error("not authorized");
  });
  expect(workspaceFor(env, process.cwd(), invalid)).toBeUndefined();
  expect(invalid).toHaveBeenCalledTimes(1);
});

it("ignores incomplete, remote or untrusted native Chat markers before invoking Orca", () => {
  const lookup = vi.fn();
  for (const override of [
    { ORCA_STRUCTURED_SESSION: undefined },
    { ORCA_AGENT_SESSION_ID: "" },
    { ORCA_USER_DATA_PATH: "." },
    { ORCA_CLI_COMMAND: "/tmp/other" },
    { ORCA_REMOTE_PAIRING: "1" },
    { ORCA_ENVIRONMENT: "remote" },
  ])
    expect(workspaceFor({ ...chat, ...override }, process.cwd(), lookup)).toBeUndefined();
  expect(lookup).not.toHaveBeenCalled();
});

it("never falls back to stale pane IDs on failed or ambiguous native Chat lookup", () => {
  const env = { ...chat, ORCA_WORKTREE_ID: "old", ORCA_PANE_KEY: "pane" };
  for (const places of [
    [],
    [place, place],
    [{ ...place, kind: "terminal" }],
    [{ ...place, hostId: "remote" }],
    [{ ...place, orcaSessionId: "other" }],
    [{ ...place, worktreeId: "" }],
  ]) {
    expect(
      workspaceFor(env, process.cwd(), () => ({ ok: true, result: { places } })),
    ).toBeUndefined();
  }
  expect(
    workspaceFor(env, process.cwd(), () => ({ ok: false, result: { places: [place] } })),
  ).toBeUndefined();
  expect(
    workspaceFor(env, process.cwd(), () => {
      throw new Error("timeout");
    }),
  ).toBeUndefined();
});

it("persists a completed Claude turn once and recalls its reply after restart", async () => {
  const root = mkdtempSync(join(tmpdir(), "orca-memory-"));
  const user = {
    hook_event_name: "UserPromptSubmit",
    session_id: "a",
    prompt: "What is the Moonlake release codename?",
  };
  const stop = {
    hook_event_name: "Stop",
    session_id: "a",
    last_assistant_message: "The Moonlake release codename is Lantern-3261.",
  };
  let memory = await createOrcaMemory(root);
  try {
    expect(await memory.handle("codex", user)).toBeUndefined();
    await memory.handle("claude", user);
    await memory.handle("claude", { ...stop, session_id: "other" });
    await memory.handle("claude", stop);
    await memory.handle("claude", stop);
    expect(await memory.count()).toBe(1);
    await memory.close();
    memory = await createOrcaMemory(root);
    const reply = await memory.handle("codex", {
      ...user,
      session_id: "b",
      prompt: "Recall the Moonlake release codename.",
    });
    expect(reply?.hookSpecificOutput.hookEventName).toBe("UserPromptSubmit");
    expect(reply?.hookSpecificOutput.additionalContext).toContain("Lantern-3261");
    expect(await memory.count()).toBe(1);
  } finally {
    await memory.close();
    rmSync(root, { recursive: true, force: true });
  }
});

it("registers only the required events and quotes command paths", async () => {
  const file = "/tmp/Orca Test/it's local.js";
  const claude = hookConfig("claude", file);
  expect(Object.keys(claude.hooks)).toEqual(["UserPromptSubmit", "Stop"]);
  const codex = hookConfig("codex", file);
  expect(Object.keys(codex.hooks)).toEqual(["UserPromptSubmit", "Stop"]);
  expect(codex.hooks.UserPromptSubmit[0].hooks[0].command).toContain(
    "it'\\''s local.js' hook codex",
  );
});

it("pins a custom memory home for native Chat launched outside the service shell", () => {
  vi.stubEnv("MEMOS_ORCA_HOME", "/tmp/Orca's memory");
  for (const host of ["claude", "codex"] as const) {
    const config = hookConfig(host, "/tmp/local.js");
    for (const groups of Object.values(config.hooks)) {
      expect(groups[0].hooks[0].command).toMatch(/^MEMOS_ORCA_HOME='\/tmp\/Orca'\\''s memory' /);
    }
  }
  vi.stubEnv("MEMOS_ORCA_HOME", "");
  expect(hookConfig("codex", "/tmp/local.js").hooks.Stop[0].hooks[0].command).not.toContain(
    "MEMOS_ORCA_HOME",
  );
});

it.skipIf(process.platform === "win32")(
  "keeps the connection open while the service handles the request",
  async () => {
    const dir = mkdtempSync("/tmp/orca-ipc-");
    const path = join(dir, "test.sock");
    const server = createServer({ allowHalfOpen: true }, async (socket) => {
      const request = await readBounded(socket);
      if (!socket.destroyed) socket.end("reply:" + request);
    });
    try {
      await new Promise<void>((resolve, reject) =>
        server.once("error", reject).listen(path, resolve),
      );
      const client = createConnection(path);
      client.end("hello");
      expect(await readBounded(client)).toBe("reply:hello");
    } finally {
      server.close();
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

it("does not pair a delayed Stop with the next prompt in one Claude session", async () => {
  const root = mkdtempSync(join(tmpdir(), "orca-order-"));
  const memory = await createOrcaMemory(root);
  const submit = {
    hook_event_name: "UserPromptSubmit",
    session_id: "same",
    prompt_id: "p2",
    prompt: "What is the Sunport key?",
  };
  const stop = {
    hook_event_name: "Stop",
    session_id: "same",
    prompt_id: "p2",
    last_assistant_message: "The Sunport key is Foxglove.",
  };
  try {
    await memory.handle("claude", submit);
    await memory.handle("claude", { ...stop, prompt_id: "p1", last_assistant_message: "Stale." });
    expect(await memory.count()).toBe(0);
    await memory.handle("claude", stop);
    await memory.handle("claude", {
      ...submit,
      prompt_id: "p3",
      prompt: "What is the Dawnfleet key?",
    });
    await memory.handle("claude", {
      ...stop,
      prompt_id: "p3",
      last_assistant_message: "The Dawnfleet key is Mint.",
    });
    expect(await memory.count()).toBe(2);
  } finally {
    await memory.close();
    rmSync(root, { recursive: true, force: true });
  }
});

it("captures Codex once, injects into Claude, and stores the original Claude prompt", async () => {
  const root = mkdtempSync(join(tmpdir(), "orca-reverse-"));
  let memory = await createOrcaMemory(root);
  const submit = {
    hook_event_name: "UserPromptSubmit",
    session_id: "shared",
    turn_id: "c1",
    prompt: "What is the Lakepine release code?",
  };
  const stop = {
    hook_event_name: "Stop",
    session_id: "shared",
    turn_id: "c1",
    last_assistant_message: "The Lakepine release code is LP-9831.",
  };
  try {
    await memory.handle("codex", submit);
    await memory.handle("codex", { ...stop, turn_id: "previous", last_assistant_message: "stale" });
    expect(await memory.count()).toBe(0);
    await memory.handle("codex", stop);
    await memory.handle("codex", stop);
    expect(await memory.count()).toBe(1);
    await memory.close();
    memory = await createOrcaMemory(root);
    const request = {
      hook_event_name: "UserPromptSubmit",
      session_id: "shared",
      prompt_id: "a1",
      prompt: "Recall the Lakepine release code.",
    };
    const response = await memory.handle("claude", request);
    expect(response?.hookSpecificOutput.hookEventName).toBe("UserPromptSubmit");
    expect(response?.hookSpecificOutput.additionalContext).toContain("LP-9831");
    expect(response?.hookSpecificOutput.additionalContext).not.toContain("from Claude Code");
    await memory.handle("claude", {
      hook_event_name: "Stop",
      session_id: "shared",
      prompt_id: "a1",
      last_assistant_message: "Acknowledged.",
    });
    expect(await memory.count()).toBe(2);
    const db = new Database(join(root, "data", "memos.db"), { readonly: true });
    try {
      expect(
        db
          .prepare("SELECT session_id, user_text, agent_text FROM traces ORDER BY session_id")
          .all(),
      ).toEqual([
        { session_id: "claude:shared", user_text: request.prompt, agent_text: "Acknowledged." },
        {
          session_id: "codex:shared",
          user_text: submit.prompt,
          agent_text: stop.last_assistant_message,
        },
      ]);
    } finally {
      db.close();
    }
  } finally {
    await memory.close();
    rmSync(root, { recursive: true, force: true });
  }
});

it("isolates pending prompts across hosts and discards empty Codex replies", async () => {
  const root = mkdtempSync(join(tmpdir(), "orca-interleaved-"));
  const memory = await createOrcaMemory(root);
  const event = {
    session_id: "same",
    hook_event_name: "UserPromptSubmit",
    prompt: "Lakepine deployment",
  };
  try {
    await memory.handle("codex", { ...event, turn_id: "t" });
    await memory.handle("claude", { ...event, prompt_id: "t" });
    await memory.handle("codex", {
      ...event,
      hook_event_name: "Stop",
      turn_id: "t",
      last_assistant_message: null,
    });
    await memory.handle("codex", {
      ...event,
      hook_event_name: "Stop",
      turn_id: "t",
      last_assistant_message: "late",
    });
    expect(await memory.count()).toBe(0);
    await memory.handle("claude", {
      ...event,
      hook_event_name: "Stop",
      prompt_id: "t",
      last_assistant_message: "Ready.",
    });
    expect(await memory.count()).toBe(1);
  } finally {
    await memory.close();
    rmSync(root, { recursive: true, force: true });
  }
});
