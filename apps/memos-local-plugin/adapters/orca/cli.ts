import { execFileSync } from "node:child_process";
import { existsSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { join, basename } from "node:path";
import { fileURLToPath } from "node:url";
import { forward, hookConfig } from "./hooks.js";
import { configured, install, privateDir, uninstall } from "./install.js";
import { serve, services, startWorker, requestViewer } from "./service.js";
import { workspaceFor, worktreeKey, orca } from "./workspace.js";

async function main() {
  const [, , action, host, flag] = process.argv;
  const script = fileURLToPath(import.meta.url);
  const base = process.env.MEMOS_ORCA_HOME || join(homedir(), ".memos-orca");
  if (action === "install" || action === "status" || action === "uninstall") {
    if (action === "install") {
      if (!script.endsWith(".js")) throw new Error("Build the Orca adapter before installing");
      install(base, script);
    }
    if (action === "uninstall") {
      uninstall(base);
      await services(base, true);
    }
    const hooks = configured(base);
    const model = join(homedir(), ".cache/memos/models/Xenova/all-MiniLM-L6-v2");
    const cached = [
      "config.json",
      "tokenizer.json",
      "tokenizer_config.json",
      "onnx/model_quantized.onnx",
    ].every((f) => existsSync(join(model, f)));
    process.stdout.write(
      JSON.stringify(
        { base, hooks, modelCached: cached, services: await services(base) },
        null,
        2,
      ) + "\n",
    );
    if (action === "install")
      process.stderr.write(
        "Review both MemOS commands in Codex /hooks, then start new Orca chats.\n",
      );
    return;
  }
  if (action === "viewer") {
    if (!existsSync(fileURLToPath(new URL("../../../viewer/dist/index.html", import.meta.url))))
      throw new Error("Run npm run build:viewer before opening the Orca Viewer");
    privateDir(base);
    if (!existsSync(join(base, "install.json"))) throw new Error("Run npm run orca:install first");
    const target =
      host === "--worktree"
        ? flag
        : host ||
          (process.env.npm_lifecycle_event === "orca:viewer" && process.env.INIT_CWD) ||
          process.cwd();
    if (!target) throw new Error("Specify the local Orca worktree root");
    const cwd = realpathSync(target);
    const env = {
      PATH: "/usr/bin:/bin:/usr/sbin:/sbin",
      HOME: homedir(),
      ORCA_USER_DATA_PATH: process.env.ORCA_USER_DATA_PATH,
    };
    function command(args: string[]) {
      try {
        const result = JSON.parse(
          execFileSync(orca, [...args, "--environment", "local", "--json"], {
            env,
            encoding: "utf8",
            stdio: ["ignore", "pipe", "ignore"],
            timeout: 12000,
            maxBuffer: 512 * 1024,
          }),
        );
        if (result.ok) return result.result;
      } catch {
        /* Avoid surfacing a launch URL containing a private fragment. */
      }
      throw new Error(
        "Open Orca and specify an existing local worktree with --worktree /path/to/project",
      );
    }
    const selector = ["--worktree", "path:" + cwd];
    const key = worktreeKey(command(["worktree", "show", ...selector]).worktree, cwd);
    const root = join(base, key);
    privateDir(root, true);
    const url = await requestViewer(root, basename(cwd), () => startWorker(base, key, script));
    const tab = command(["tab", "create", ...selector, "--url", url, "--focus"]);
    process.stdout.write(
      JSON.stringify({
        workspace: basename(cwd),
        viewer: "opened",
        page: tab.browserPageId ?? tab.pageId ?? tab.tab?.browserPageId,
      }) + "\n",
    );
    return;
  }
  if (action === "config" && (host === "claude" || host === "codex")) {
    process.stdout.write(JSON.stringify(hookConfig(host, script), null, 2) + "\n");
    return;
  }
  if (action === "worker" && /^[a-f0-9]{24}$/.test(host)) {
    privateDir(base);
    await serve(join(base, host), true);
    return;
  }
  const key = workspaceFor(process.env, process.cwd());
  if (action === "hook" && !key) return;
  if (!key) throw new Error("Expected install, status, uninstall, or serve in an Orca terminal");
  const root = join(base, key);
  const path = join(root, "hook.sock");
  if (Buffer.byteLength(path) > 103) throw new Error("Use a shorter MEMOS_ORCA_HOME");
  privateDir(base, action === "serve");
  if (action === "serve") {
    await serve(root, false);
  } else if (action === "hook" && (host === "claude" || host === "codex" || host === "opencode")) {
    const auto = flag === "--auto";
    if (auto && !existsSync(join(base, "install.json"))) return;
    privateDir(root, auto);
    await forward(path, host, auto ? () => startWorker(base, key, script) : undefined);
  } else throw new Error("Invalid command");
}

main().catch((err) => {
  if (process.argv[2] === "hook") return;
  process.stderr.write(String(err) + "\n");
  process.exitCode = 1;
});
