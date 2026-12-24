import { randomBytes } from "node:crypto";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import Database from "better-sqlite3";
import type { MemoryCore } from "../../agent-contract/memory-core.js";
import { startHttpServer } from "../../server/http.js";
import { WorkspaceActivity } from "../../server/workspace-activity.js";
import type { Host } from "./memory.js";

export const clients: Record<Host, string> = {
  claude: "Claude Code",
  codex: "Codex",
  opencode: "OpenCode",
};

export async function startOrcaViewer(
  root: string,
  name: string,
  core: MemoryCore,
  onRead?: () => void,
) {
  const db = new Database(join(root, "data", "memos.db"), {
    readonly: true,
    fileMustExist: true,
    timeout: 500,
  });
  try {
    const token = randomBytes(32).toString("base64url");
    const activity = new WorkspaceActivity(db, "orca", clients);
    const server = await startHttpServer(
      { core },
      {
        staticRoot: fileURLToPath(new URL("../../../viewer/dist/", import.meta.url)),
        workspace: { token, name, activity, onRead },
      },
    );
    return {
      url: server.url + "/?workspace=1#" + token,
      async close() {
        try {
          await server.close();
        } finally {
          db.close();
        }
      },
    };
  } catch (err) {
    db.close();
    throw err;
  }
}
