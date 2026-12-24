import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import Database from "better-sqlite3";
import { createOrcaMemory } from "../../../adapters/orca/memory.js";
import { LocalEmbeddingProvider } from "../../../core/embedding/providers/local.js";
import { activity, startOrcaViewer } from "../../../adapters/orca/viewer.js";
import { workspaceFor, worktreeKey } from "../../../adapters/orca/workspace.js";

let root: string;
let memory: Awaited<ReturnType<typeof createOrcaMemory>>;
let db: Database.Database;
beforeEach(async () => {
  root = mkdtempSync("/tmp/mos-view-");
  vi.stubEnv("MEMOS_HOME", "");
  vi.stubEnv("MEMOS_CONFIG_FILE", "");
  vi.spyOn(LocalEmbeddingProvider.prototype, "embed").mockImplementation(async (texts) =>
    texts.map(() => Array.from({ length: 384 }, (_, i) => (i === 0 ? 1 : 0))),
  );
  memory = await createOrcaMemory(root);
  db = new Database(join(root, "data", "memos.db"));
});
afterEach(async () => {
  db.close();
  await memory.close();
  rmSync(root, { recursive: true, force: true });
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

it("reads historical writes, misses and cross-agent hits with the correct source", async () => {
  const prompt = "What is the Bluebird launch code?";
  const ask = { hook_event_name: "UserPromptSubmit", session_id: "same", prompt };
  await memory.handle("claude", ask);
  await memory.handle("claude", {
    hook_event_name: "Stop",
    session_id: "same",
    last_assistant_message: "Bluebird launch code is B-451.",
  });
  await memory.handle("codex", ask);
  const events = activity(db, 0).events;
  expect(events).toHaveLength(3);
  expect(events.find((e) => e.kind === "write")).toMatchObject({
    agent: "claude",
    reply: "Bluebird launch code is B-451.",
  });
  expect(events.find((e) => e.agent === "codex")).toMatchObject({
    kind: "recall",
    prompt,
    status: "hit",
    sources: [{ agent: "claude", id: expect.any(String) }],
    duration: expect.any(Number),
  });
  expect(events.find((e) => e.agent === "claude" && e.kind === "recall")?.status).toBe("miss");
  expect(JSON.stringify(events)).not.toContain("vec_summary");
  expect(activity(db, 3).events).toHaveLength(0);
});

it("distinguishes failed retrievals, rejected candidates and missing source records", () => {
  const insert = db.prepare(
    "INSERT INTO api_logs (tool_name,input_json,output_json,success,called_at) VALUES ('memos_search',?,?,?,?)",
  );
  const input = JSON.stringify({
    agent: "orca",
    type: "turn_start",
    sessionId: "codex:abc",
    query: "test",
  });
  insert.run(input, JSON.stringify({ candidates: [{ refId: "other" }], filtered: [] }), 1, 1);
  insert.run(input, "not json", 0, 2);
  insert.run(
    input,
    JSON.stringify({ filtered: [{ refId: "deleted", refKind: "trace", snippet: "hidden" }] }),
    1,
    3,
  );
  const { events } = activity(db, 0);
  expect(events.map((e) => e.status)).toEqual(["hit", "failed", "miss"]);
  expect(events[0].sources[0].agent).toBeNull();
  expect(JSON.stringify(events)).not.toContain("hidden");
});

it("uses the terminal key for an exact local worktree and rejects other paths and hosts", () => {
  const cwd = process.cwd();
  const info = { path: cwd, id: "tree", hostId: "local" };
  expect(worktreeKey(info, cwd)).toBe(
    workspaceFor({ ORCA_WORKTREE_ID: "tree", ORCA_PANE_KEY: "a" }, cwd),
  );
  expect(() => worktreeKey({ ...info, hostId: "ssh" }, cwd)).toThrow();
  expect(() => worktreeKey(info, root)).toThrow();
});

it("serves only authorized read-only workspace activity on loopback", async () => {
  const viewer = await startOrcaViewer(root, "demo");
  try {
    const url = new URL(viewer.url);
    expect(url.hostname).toBe("127.0.0.1");
    const endpoint = url.origin + "/api/v1/orca/activity";
    const headers = { authorization: "Bearer " + url.hash.slice(1) };
    expect((await fetch(endpoint)).status).toBe(401);
    expect(
      (await fetch(endpoint, { headers: { ...headers, origin: "https://example.org" } })).status,
    ).toBe(403);
    expect((await fetch(endpoint, { headers, method: "POST" })).status).toBe(405);
    expect((await fetch(url.origin + "/api/v1/config", { headers })).status).toBe(404);
    expect((await fetch(endpoint + "?offset=-1", { headers })).status).toBe(400);
    const response = await fetch(endpoint, { headers });
    expect(response.headers.get("cache-control")).toContain("no-store");
    expect(await response.json()).toMatchObject({ workspace: "demo", events: [] });
    const conditional = { ...headers, "if-none-match": response.headers.get("etag") ?? "" };
    expect((await fetch(endpoint, { headers: conditional })).status).toBe(304);
    await memory.handle("claude", {
      session_id: "live",
      hook_event_name: "UserPromptSubmit",
      prompt: "Bluebird",
    });
    const updated = await fetch(endpoint, { headers: conditional });
    expect(updated.status).toBe(200);
    expect((await updated.json()).events[0]).toMatchObject({ kind: "recall", prompt: "Bluebird" });
  } finally {
    await viewer.close();
  }
  await expect(fetch(viewer.url)).rejects.toThrow();
});

it("opens one viewer for the workspace and closes it on worker shutdown", async () => {
  const { serve, requestViewer } = await import("../../../adapters/orca/service.js");
  const folder = join(root, "abc");
  const shutdown = await serve(folder, false);
  try {
    const url = await requestViewer(folder, "demo");
    const again = await requestViewer(folder, "demo");
    expect(new URL(again).origin).toEqual(new URL(url).origin);
    await shutdown!();
    await expect(fetch(url)).rejects.toThrow();
  } finally {
    await shutdown?.();
  }
});

it("installs an executable viewer shortcut and removes only the original shortcut", async () => {
  const { install, uninstall } = await import("../../../adapters/orca/install.js");
  const fs = await import("node:fs");
  const base = join(root, "m");
  const files = { codex: join(root, "x.json"), claude: join(root, "c.json") };
  const launcher = join(base, "viewer");
  const cli = "/tmp/its' kit/dist/adapters/orca/cli.js";
  install(base, cli, files);
  expect(fs.statSync(launcher).mode & 0o777).toBe(0o700);
  expect(fs.readFileSync(launcher, "utf8")).toContain('viewer "$@"');
  uninstall(base, files);
  expect(fs.existsSync(launcher)).toBe(false);
  install(base, cli, files);
  fs.writeFileSync(launcher, "user edits");
  uninstall(base, files);
  expect(fs.readFileSync(launcher, "utf8")).toBe("user edits");
});
