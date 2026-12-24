import { randomUUID } from "node:crypto";
import {
  existsSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { dirname, isAbsolute, join } from "node:path";
import { homedir } from "node:os";
import { isDeepStrictEqual } from "node:util";
import { hookConfig, quote } from "./hooks.js";
import { pathToFileURL } from "node:url";

const hosts = ["claude", "codex"] as const;
const events = ["UserPromptSubmit", "Stop"] as const;
type HookHost = (typeof hosts)[number];
type Files = Record<HookHost, string> & { opencode?: string };
type Snapshot = { path: string; original: string | null; command: string };
type State = Record<HookHost, Snapshot> & {
  launcher?: string;
  opencode?: { path: string; source: string };
};
type Config = {
  hooks?: Record<string, { hooks?: { command?: string }[] }[]>;
  disableAllHooks?: boolean;
};

export function settingsFiles(): Files {
  return {
    opencode: join(
      process.env.XDG_CONFIG_HOME || join(homedir(), ".config"),
      "opencode",
      "plugins",
      "memos-local-orca.js",
    ),
    claude: join(process.env.CLAUDE_CONFIG_DIR || join(homedir(), ".claude"), "settings.json"),
    codex: join(process.env.CODEX_HOME || join(homedir(), ".codex"), "hooks.json"),
  };
}

export function privateDir(path: string, create = false) {
  if (!isAbsolute(path)) throw new Error("Use an absolute MemOS directory");
  if (create) mkdirSync(path, { recursive: true, mode: 0o700 });
  const info = lstatSync(path);
  if (!info.isDirectory() || info.uid !== process.getuid?.() || info.mode & 0o077)
    throw new Error("Orca memory requires a private directory owned by this user");
}

function read(path: string) {
  if (!isAbsolute(path)) throw new Error("Use absolute configuration paths");
  const info = lstatSync(path, { throwIfNoEntry: false });
  if (!info) return null;
  if (!info.isFile() || info.uid !== process.getuid?.())
    throw new Error("Expected a regular user-owned file: " + path);
  return readFileSync(path, "utf8");
}
function parse(text: string | null, path: string): Config {
  let data;
  try {
    data = JSON.parse(text ?? "{}");
  } catch {
    throw new Error("Invalid JSON: " + path);
  }
  const object = (v: unknown) => v !== null && typeof v === "object" && !Array.isArray(v);
  if (!object(data) || (data.hooks !== undefined && !object(data.hooks)))
    throw new Error("Invalid settings: " + path);
  for (const e of events) {
    const groups = data.hooks?.[e];
    if (
      groups !== undefined &&
      (!Array.isArray(groups) || groups.some((g: Config) => !g || !Array.isArray(g.hooks)))
    )
      throw new Error("Invalid hook groups: " + path);
  }
  return data;
}

type Change = { path: string; before: string | null; after: string | null; mode: number };
function change(path: string, before: string | null, after: string | null): Change {
  return { path, before, after, mode: before === null ? 0o600 : lstatSync(path).mode & 0o777 };
}
function replace({ path, before, after, mode }: Change) {
  if (read(path) !== before) throw new Error("Settings changed during installation: " + path);
  if (after === null) {
    unlinkSync(path);
    return;
  }
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  const temp = path + "." + randomUUID() + ".tmp";
  try {
    writeFileSync(temp, after, { flag: "wx", mode });
    renameSync(temp, path);
  } finally {
    if (existsSync(temp)) unlinkSync(temp);
  }
}
function apply(changes: Change[]) {
  const completed: Change[] = [];
  try {
    for (const c of changes)
      if (c.before !== c.after) {
        replace(c);
        completed.push(c);
      }
  } catch (error) {
    for (const c of completed.reverse()) replace({ ...c, before: c.after, after: c.before });
    throw error;
  }
}

function stateFor(text: string | null, files: Files): State | undefined {
  if (!text) return;
  const state = JSON.parse(text);
  for (const h of hosts)
    if (state[h]?.path !== files[h] || typeof state[h]?.command !== "string")
      throw new Error("Use the same Claude and Codex profiles as the original Orca installation");
  if (
    state.opencode &&
    (state.opencode.path !== files.opencode || typeof state.opencode.source !== "string")
  )
    throw new Error("Use the original OpenCode profile");
  return state;
}
function group(command: string) {
  return { hooks: [{ type: "command", command, timeout: 14 }] };
}

export function configured(base: string, files = settingsFiles()) {
  const result: { claude: boolean; codex: boolean; opencode?: boolean } = {
    claude: false,
    codex: false,
  };
  if (files.opencode) result.opencode = false;
  if (!existsSync(base)) return result;
  privateDir(base);
  const state = stateFor(read(join(base, "install.json")), files);
  if (!state) return result;
  if (state.opencode) result.opencode = read(state.opencode.path) === state.opencode.source;
  for (const host of hosts) {
    const data = parse(read(files[host]), files[host]);
    result[host] =
      !data.disableAllHooks &&
      events.every(
        (e) =>
          data.hooks?.[e]?.filter((g) => isDeepStrictEqual(g, group(state[host].command)))
            .length === 1,
      );
  }
  return result;
}

function update(base: string, files: Files, script?: string) {
  if (!script && !existsSync(base)) return;
  privateDir(base, !!script);
  const path = join(base, "install.json");
  const saved = read(path);
  const previous = stateFor(saved, files);
  if (!script && !previous) return;
  const next = {} as State;
  const changes = hosts.map((host) => {
    const file = files[host];
    const before = read(file);
    const data = parse(before, file);
    const old = previous?.[host];
    const original = old ? old.original : before;
    const initial = parse(original, file);
    if (script && data.disableAllHooks) throw new Error("Hooks disabled in " + file);
    if (script)
      next[host] = {
        path: file,
        original,
        // Avoid even starting Node in non-Orca clients.
        command:
          'if [ "${ORCA_STRUCTURED_SESSION:-}" = 1 ] || [ -n "${ORCA_PANE_KEY:-}" ]; then ' +
          hookConfig(host, script, base).hooks.Stop[0].hooks[0].command +
          " --auto; fi",
      };
    for (const e of events) {
      const groups = data.hooks?.[e] ?? [];
      const kept = groups.filter((g) => !old || !isDeepStrictEqual(g, group(old.command)));
      if (script) {
        if (
          kept.some((g) =>
            g.hooks?.some(
              (h) =>
                h.command?.includes("/adapters/orca/cli.js") && h.command.includes("hook " + host),
            ),
          )
        )
          throw new Error("An unmanaged MemOS Orca hook already exists in " + file);
        (data.hooks ??= {})[e] = [...kept, group(next[host].command)];
      } else if (data.hooks && kept.length !== groups.length) {
        if (!kept.length && !initial.hooks?.[e]) delete data.hooks[e];
        else data.hooks[e] = kept;
      }
    }
    if (!script && !initial.hooks && data.hooks && !Object.keys(data.hooks).length)
      delete data.hooks;
    const after =
      !script && before === null
        ? null
        : isDeepStrictEqual(data, initial)
          ? original
          : JSON.stringify(data, null, 2) + "\n";
    return change(file, before, after);
  });
  if (files.opencode) {
    const path = files.opencode;
    const before = read(path);
    if (script) {
      if (before !== null && previous?.opencode?.source !== before)
        throw new Error("Refusing to overwrite " + path);
      const entry = pathToFileURL(join(dirname(script), "opencode.js")).href;
      const args = [process.execPath, script, base].map((s) => JSON.stringify(s)).join(", ");
      const source = [
        "// Managed by MemOS Local for Orca.",
        "async function load(ctx,version) {",
        '  if (!process.env.ORCA_PANE_KEY && process.env.ORCA_STRUCTURED_SESSION !== "1") return;',
        "  try {",
        "    const plugin = await import(" + JSON.stringify(entry) + ");",
        "    return await plugin[version](ctx, " + args + ");",
        "  } catch { return; }",
        "}",
        "export default {",
        '  id: "memos-local-orca",',
        '  server: async ctx => (await load(ctx,"openCodePlugin")) ?? {},',
        '  setup: ctx => load(ctx,"openCode2Plugin"),',
        "};",
        "",
      ].join("\n");
      next.opencode = { path, source };
      changes.push(change(path, before, source));
    } else if (before !== null && previous?.opencode?.source === before) {
      changes.push(change(path, before, null));
    }
  }
  const shortcut = join(base, "viewer");
  const current = read(shortcut);
  if (script) {
    if (current !== null && previous?.launcher !== current)
      throw new Error("Refusing to overwrite " + shortcut);
    next.launcher = [
      "#!/bin/sh",
      "export MEMOS_ORCA_HOME=" + quote(base),
      "exec " + quote(process.execPath) + " " + quote(script) + ' viewer "$@"',
      "",
    ].join("\n");
    changes.push({ ...change(shortcut, current, next.launcher), mode: 0o700 });
  } else if (current !== null && current === previous?.launcher) {
    changes.push(change(shortcut, current, null));
  }
  // Keep the recovery record until both clients have been restored.
  const manifest = change(path, saved, script ? JSON.stringify(next) : null);
  apply(script ? [manifest, ...changes] : [...changes, manifest]);
}

export function install(base: string, script: string, files = settingsFiles()) {
  if (Buffer.byteLength(join(base, "0".repeat(24), "hook.sock")) > 103)
    throw new Error("Use a shorter MEMOS_ORCA_HOME");
  update(base, files, script);
}
export function uninstall(base: string, files = settingsFiles()) {
  update(base, files);
}
