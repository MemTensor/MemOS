import { afterEach, beforeEach, expect, it } from "vitest";
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { createServer } from "node:net";
import { install, uninstall, configured } from "../../../adapters/orca/install.js";
import { connectService } from "../../../adapters/orca/hooks.js";

let dir: string;
let base: string;
let files: { claude: string; codex: string };
const script = "/tmp/my plugin/dist/adapters/orca/cli.js";
const other = { hooks: [{ type: "command", command: "other-plugin" }] };
const initial =
  JSON.stringify({ test: true, hooks: { Stop: [other], SessionStart: [other] } }) + "\n";
const config = (file: string) => JSON.parse(readFileSync(file, "utf8"));

beforeEach(() => {
  dir = mkdtempSync("/tmp/orca-install-");
  base = join(dir, "m");
  files = { claude: join(dir, "settings.json"), codex: join(dir, "hooks.json") };
  writeFileSync(files.claude, initial);
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

it("installs once, preserves existing hooks, and restores both original and absent files", () => {
  install(base, script, files);
  install(base, script, files);
  expect(configured(base, files)).toEqual({ claude: true, codex: true });
  for (const [host, path] of Object.entries(files)) {
    const data = config(path);
    expect(data.hooks.UserPromptSubmit).toHaveLength(1);
    expect(data.hooks.Stop.at(-1).hooks[0].command).toContain("ORCA_STRUCTURED_SESSION");
    expect(data.hooks.Stop.at(-1).hooks[0].command).toContain("hook " + host + " --auto");
  }
  expect(config(files.claude).hooks.Stop[0]).toEqual(other);
  expect(statSync(join(base, "install.json")).mode & 0o077).toBe(0);
  writeFileSync(join(base, "keep"), "data");
  uninstall(base, files);
  uninstall(base, files);
  expect(readFileSync(files.claude, "utf8")).toBe(initial);
  expect(existsSync(files.codex)).toBe(false);
  expect(existsSync(join(base, "keep"))).toBe(true);
  expect(configured(base, files)).toEqual({ claude: false, codex: false });
});

it("merges newer user settings on uninstall and repairs missing events", () => {
  install(base, script, files);
  const c = config(files.claude);
  c.newKey = 1;
  c.hooks.Stop.pop();
  c.hooks.UserPromptSubmit.push(other);
  writeFileSync(files.claude, JSON.stringify(c));
  expect(configured(base, files).claude).toBe(false);
  install(base, script, files);
  expect(configured(base, files).claude).toBe(true);
  uninstall(base, files);
  expect(config(files.claude)).toEqual({
    test: true,
    newKey: 1,
    hooks: { Stop: [other], SessionStart: [other], UserPromptSubmit: [other] },
  });
});

it.each(["{", '{"hooks":{"Stop":{}}}', '{"hooks":[]}'])(
  "preflights both configs before any mutation: %s",
  (bad) => {
    writeFileSync(files.codex, bad);
    expect(() => install(base, script, files)).toThrow();
    expect(readFileSync(files.claude, "utf8")).toBe(initial);
    expect(readFileSync(files.codex, "utf8")).toBe(bad);
    expect(existsSync(join(base, "install.json"))).toBe(false);
  },
);

it("does not remove commands owned by another installation or profile", () => {
  install(base, script, files);
  const original = readFileSync(files.claude, "utf8");
  expect(() => install(join(dir, "different"), script, files)).toThrow();
  expect(() => uninstall(base, { ...files, codex: join(dir, "another.json") })).toThrow();
  expect(readFileSync(files.claude, "utf8")).toBe(original);
});

it.skipIf(process.platform === "win32")("starts on demand and reuses the live socket", async () => {
  const tmp = mkdtempSync("/tmp/mos-sock-");
  const path = join(tmp, "test.sock");
  const server = createServer((s) => s.end());
  let starts = 0;
  const start = () => {
    starts++;
    server.listen(path);
  };
  try {
    await expect(connectService(path)).rejects.toThrow();
    (await connectService(path, start)).destroy();
    (await connectService(path, start)).destroy();
    expect(starts).toBe(1);
  } finally {
    server.close();
    rmSync(tmp, { recursive: true, force: true });
  }
});

it.skipIf(process.platform === "win32")(
  "allows one managed worker per database and stops it without removing data",
  async () => {
    const { serve, services } = await import("../../../adapters/orca/service.js");
    const key = "a".repeat(24);
    install(base, script, files);
    const root = join(base, key);
    const worker = await serve(root, true);
    try {
      expect(worker).toBeTruthy();
      expect(await serve(root, true)).toBeUndefined();
      expect(await services(base)).toEqual([{ key, mode: "auto" }]);
      uninstall(base, files);
      await services(base, true);
      expect(await services(base)).toEqual([]);
      expect(existsSync(join(root, "data", "memos.db"))).toBe(true);
    } finally {
      await worker?.();
    }
  },
  15000,
);

it.skipIf(process.platform === "win32")(
  "retries a failed worker start while waiting for readiness",
  async () => {
    const path = join(dir, "test.sock");
    const server = createServer((s) => s.end());
    let starts = 0;
    try {
      (
        await connectService(path, () => {
          if (++starts === 2) server.listen(path);
        })
      ).destroy();
      expect(starts).toBe(2);
    } finally {
      server.close();
    }
  },
  8000,
);
