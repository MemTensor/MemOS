import { spawn } from "node:child_process";
import { existsSync, lstatSync, readdirSync, unlinkSync } from "node:fs";
import { createServer } from "node:net";
import { homedir } from "node:os";
import { join, dirname } from "node:path";
import { connectService, readBounded } from "./hooks.js";
import { privateDir } from "./install.js";

export function startWorker(base: string, key: string, script: string) {
  // Don't retain model keys, shell overrides, or unrelated adapter settings in the worker.
  const child = spawn(process.execPath, [script, "worker", key], {
    cwd: base,
    detached: true,
    stdio: "ignore",
    env: { HOME: homedir(), MEMOS_ORCA_HOME: base, PATH: "/usr/bin:/bin:/usr/sbin:/sbin" },
  });
  child.on("error", () => {}); // The client bounds its wait for readiness.
  child.unref();
}

export async function services(base: string, stop = false) {
  if (!existsSync(base)) return [];
  privateDir(base);
  const keys = readdirSync(base).filter((key) => /^[a-f0-9]{24}$/.test(key));
  const results = await Promise.all(
    keys.map(async (key) => {
      const root = join(base, key);
      privateDir(root);
      try {
        const socket = await connectService(join(root, "hook.sock"));
        socket.setTimeout(stop ? 7500 : 1200, () => socket.destroy());
        socket.end(JSON.stringify({ control: stop ? "stop" : "status" }));
        const mode = await readBounded(socket);
        if (mode === "manual" || mode === "auto") return { key, mode };
      } catch (error) {
        if (!["ENOENT", "ECONNREFUSED"].includes((error as NodeJS.ErrnoException).code ?? ""))
          throw error;
      }
      return undefined;
    }),
  );
  return results.filter((r) => r !== undefined);
}

export async function requestViewer(root: string, workspace: string, start?: () => void) {
  const socket = await connectService(join(root, "hook.sock"), start);
  socket.setTimeout(5000, () => socket.destroy());
  socket.end(JSON.stringify({ control: "viewer", workspace }));
  const url = await readBounded(socket);
  if (!/^http:\/\/127\.0\.0\.1:\d+\/\?workspace=1#[-_a-zA-Z0-9]{43}$/.test(url))
    throw new Error("Viewer unavailable. Restart the Orca memory worker after upgrading.");
  return url;
}

export async function serve(root: string, managed: boolean) {
  privateDir(root, true);
  const path = join(root, "hook.sock");
  // SQLite releases this separate lease on process exit, even after SIGKILL.
  const { default: Database } = await import("better-sqlite3");
  const lease = new Database(join(root, "service.lock"), { timeout: 300 });
  try {
    lease.exec("BEGIN EXCLUSIVE");
  } catch (err) {
    lease.close();
    if (managed && (err as { code?: string }).code === "SQLITE_BUSY") return;
    throw err;
  }
  const installed = () => existsSync(join(dirname(root), "install.json"));
  try {
    if (managed && !installed()) {
      lease.close();
      return;
    }
    if (lstatSync(path, { throwIfNoEntry: false })?.isSocket()) {
      try {
        const active = await connectService(path);
        active.destroy();
        lease.close();
        return;
      } catch (err) {
        if ((err as NodeJS.ErrnoException).code !== "ECONNREFUSED") throw err;
        unlinkSync(path);
      }
    }
    const { createOrcaMemory } = await import("./memory.js");
    const memory = await createOrcaMemory(root);
    let queue = Promise.resolve();
    let viewer:
      | Promise<Awaited<ReturnType<typeof import("./viewer.js").startOrcaViewer>>>
      | undefined;
    let closing: Promise<void> | undefined;
    let idle: NodeJS.Timeout | undefined;
    const signal = () => void shutdown();
    function shutdown() {
      if (!closing) {
        clearTimeout(idle);
        process.off("SIGTERM", signal);
        process.off("SIGINT", signal);
        server.close();
        closing = queue
          .then(async () => {
            const active = await viewer?.catch(() => undefined);
            await active?.close();
            await memory.close();
          })
          .finally(() => lease.close());
      }
      return closing;
    }
    const server = createServer({ allowHalfOpen: true }, async (socket) => {
      socket.on("error", () => socket.destroy());
      socket.setTimeout(6000, () => socket.destroy());
      try {
        const input = JSON.parse(await readBounded(socket));
        if (input.control === "viewer" && !closing && typeof input.workspace === "string") {
          idle?.refresh();
          viewer ??= import("./viewer.js")
            .then(({ startOrcaViewer }) =>
              startOrcaViewer(root, input.workspace, memory.core, () => idle?.refresh()),
            )
            .catch((error) => {
              viewer = undefined;
              throw error;
            });
          socket.end((await viewer).url);
          return;
        }
        if (input.control === "status" || input.control === "stop") {
          if (input.control === "stop" && managed) await shutdown();
          socket.end(managed ? "auto" : "manual");
          return;
        }
        if (
          closing ||
          (input.host !== "claude" && input.host !== "codex" && input.host !== "opencode")
        )
          throw new Error("Invalid request");
        idle?.refresh();
        // Serialize access to the core's mutable episode state.
        queue = queue
          .then(async () => {
            if (socket.destroyed) return;
            const result = await memory.handle(input.host, input);
            socket.end(result ? JSON.stringify(result) : "");
          })
          .catch(() => {
            process.stderr.write("MemOS Orca hook failed\n");
            socket.destroy();
          });
      } catch {
        socket.destroy();
      }
    });
    try {
      await new Promise<void>((resolve, reject) => {
        server.once("error", reject);
        server.listen(path, () => {
          server.off("error", reject);
          resolve();
        });
      });
    } catch (err) {
      await memory.close();
      throw err;
    }
    if (managed && !installed()) {
      await shutdown();
      return;
    }
    if (managed) idle = setTimeout(signal, 65 * 60_000);
    process.once("SIGTERM", signal);
    process.once("SIGINT", signal);
    process.stderr.write("MemOS Orca ready\n");
    return shutdown;
  } catch (err) {
    if (lease.open) lease.close();
    throw err;
  }
}
