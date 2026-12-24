import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import Database from "better-sqlite3";
import { createOrcaMemory } from "../../../adapters/orca/memory.js";
import { LocalEmbeddingProvider } from "../../../core/embedding/providers/local.js";
import { WorkspaceActivity } from "../../../server/workspace-activity.js";
import { clients, startOrcaViewer } from "../../../adapters/orca/viewer.js";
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
  const events = new WorkspaceActivity(db, "orca", clients).summary("demo").events;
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
  expect(
    new WorkspaceActivity(db, "orca", clients).page(new URLSearchParams(), 3, 1).events,
  ).toHaveLength(0);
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
  const { events } = new WorkspaceActivity(db, "orca", clients).summary("demo");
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
  const viewer = await startOrcaViewer(root, "demo", memory.core);
  try {
    const url = new URL(viewer.url);
    expect(url.hostname).toBe("127.0.0.1");
    const endpoint = url.origin + "/api/v1/overview";
    const headers = { authorization: "Bearer " + url.hash.slice(1) };
    expect((await fetch(endpoint)).status).toBe(401);
    for (const path of ["health", "metrics", "traces", "api-logs"]) {
      expect((await fetch(url.origin + "/api/v1/" + path)).status).toBe(401);
    }
    for (const path of [
      "/hermes/api/v1/health",
      "/api/v1/admin/restart",
      "/api/v1/events",
      "/api/v1/logs",
      "/api/v1/auth/status",
      "/api/v1/orca/activity",
      "/orca.html",
    ]) {
      expect((await fetch(url.origin + path, { headers, redirect: "manual" })).status).toBe(404);
    }
    for (const method of ["PATCH", "DELETE", "POST", "PUT"]) {
      expect((await fetch(url.origin + "/api/v1/traces/id", { method, headers })).status).toBe(405);
    }
    expect(await (await fetch(url.origin + "/api/v1/health", { headers })).json()).toMatchObject({
      workspace: "demo",
      readOnly: true,
      agent: "orca",
    });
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

it("counts distinct requests per writer across pages and joins both directions, never rejected or foreign sources", async () => {
  for (const host of ["claude", "codex"] as const) {
    await memory.handle(host, {
      hook_event_name: "UserPromptSubmit",
      session_id: "w",
      prompt: "test " + host,
    });
    await memory.handle(host, {
      hook_event_name: "Stop",
      session_id: "w",
      last_assistant_message: "answer " + host,
    });
  }
  db.exec("DELETE FROM api_logs");
  const [a, b] = db.prepare("SELECT id FROM traces ORDER BY session_id").all() as { id: string }[];
  const insert = db.prepare(
    "INSERT INTO api_logs (tool_name,input_json,output_json,success,called_at) VALUES ('memos_search',?,?,?,?)",
  );
  const input = JSON.stringify({
    agent: "orca",
    type: "turn_start",
    sessionId: "opencode:r",
    query: "where",
  });
  const one = { refKind: "trace", refId: a.id, score: 0.73 };
  const two = { refKind: "trace", refId: b.id };
  const now = Date.now();
  for (let i = 0; i < 102; i++)
    insert.run(input, JSON.stringify({ candidates: [two], filtered: [one, one] }), 1, now - i);
  insert.run(input, JSON.stringify({ filtered: [one, two] }), 1, now - 300);
  insert.run(input, JSON.stringify({ filtered: [two] }), 0, now - 500);
  insert.run(input, JSON.stringify({ filtered: [two] }), 1, 1);
  insert.run(input, JSON.stringify({ filtered: [{ ...one, refKind: "policy" }] }), 1, now - 600);
  const server = await startOrcaViewer(root, "demo", memory.core);
  try {
    const url = new URL(server.url);
    const get = async (path: string) => {
      const r = await fetch(url.origin + "/api/v1/" + path, {
        headers: { Authorization: "Bearer " + url.hash.slice(1) },
      });
      expect(r.status).toBe(200);
      return r.json();
    };
    const summary = await get("metrics?days=7");
    expect(summary.matrix.opencode).toMatchObject({ claude: 103, codex: 1, opencode: 0 });
    expect(summary.stats.opencode).toMatchObject({
      cross: 103,
      recalls: 105,
      hits: 104,
      failed: 1,
    });
    const page = await get("traces?client=claude&limit=1");
    expect(page.total).toBe(1);
    expect(page.traces[0]).toMatchObject({
      id: a.id,
      client: "claude",
      readers: { opencode: 103 },
    });
    expect(await get("traces/" + b.id)).toMatchObject({
      client: "codex",
      readers: { opencode: 2 },
    });
    const history = await get("api-logs?trace=" + a.id + "&limit=2&offset=101");
    expect(history.total).toBe(103);
    expect(history.logs).toHaveLength(2);
    const drill = await get("api-logs?client=opencode&source=codex&days=7&status=cross");
    expect(drill.total).toBe(1);
    expect(drill.logs[0].activity.sources.map((s: { id: string }) => s.id)).toEqual([a.id, b.id]);
    expect((await get("api-logs?tools=memos_search,memory_search")).total).toBe(106);
    expect((await get("api-logs?event=" + drill.logs[0].id)).total).toBe(1);
    expect((await get("api-logs?status=failed")).total).toBe(1);
    expect((await get("api-logs?client=claude&tool=memory_add")).total).toBe(1);
    expect((await get("api-logs?q=answer%20codex&tool=memos_search")).total).toBe(2);
    expect((await get("api-logs?source=claude&client=codex")).total).toBe(0);
  } finally {
    await server.close();
  }
});
