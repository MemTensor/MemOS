import { randomBytes } from "node:crypto";
import { createServer } from "node:http";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import Database from "better-sqlite3";
import { serveStatic } from "../../server/middleware/static.js";
import type { Host } from "./memory.js";

interface Source {
  id: string;
  agent: Host | null;
  prompt?: string;
  reply?: string;
  score?: number;
}
export interface Activity {
  id: string;
  agent: Host;
  session: string;
  at: number;
  kind: "write" | "recall";
  status: "stored" | "hit" | "miss" | "failed";
  prompt: string;
  reply?: string;
  sources: Source[];
  candidates: number;
  duration?: number;
}
export interface ActivityPage {
  workspace: string;
  events: Activity[];
  more: boolean;
}
const pageSize = 100;
function agent(session: string): Host | null {
  if (session.startsWith("opencode:")) return "opencode";
  return session.startsWith("codex:") ? "codex" : session.startsWith("claude:") ? "claude" : null;
}

// Read committed traces and the original turn_start log. Re-running search here
// would change the historical result and create spurious retrievals.
export function activity(db: Database.Database, offset: number) {
  const rows = db
    .prepare(
      `
 SELECT 'write' kind,id,session_id session,ts at,substr(user_text,1,8193) prompt,substr(agent_text,1,8193) reply,
 NULL duration,NULL output,1 success FROM traces
 WHERE session_id GLOB 'opencode:*' OR session_id GLOB 'codex:*' OR session_id GLOB 'claude:*'
 UNION ALL
 SELECT 'recall',cast(id AS TEXT),json_extract(input_json,'$.sessionId'),called_at,
 substr(json_extract(input_json,'$.query'),1,8193),NULL,duration_ms,output_json,success
 FROM api_logs WHERE tool_name='memos_search' AND json_valid(input_json)
 AND json_extract(input_json,'$.type')='turn_start' AND json_extract(input_json,'$.agent')='orca'
 AND (json_extract(input_json,'$.sessionId') GLOB 'opencode:*' OR json_extract(input_json,'$.sessionId') GLOB 'claude:*' OR json_extract(input_json,'$.sessionId') GLOB 'codex:*')
 ORDER BY at DESC,id DESC LIMIT ? OFFSET ?
 `,
    )
    .all(pageSize + 1, offset) as {
    kind: Activity["kind"];
    id: string;
    session: string;
    at: number;
    prompt: string;
    reply: string;
    duration: number;
    output: string;
    success: number;
  }[];
  const lookup = db.prepare(
    "SELECT session_id session,substr(user_text,1,1025) prompt,substr(agent_text,1,2049) reply FROM traces WHERE id=?",
  );
  const events = rows.slice(0, pageSize).map((r): Activity => {
    const common = {
      id: r.kind + "-" + r.id,
      agent: agent(r.session)!,
      session: r.session,
      at: r.at,
      prompt: r.prompt ?? "",
      kind: r.kind,
    };
    if (r.kind === "write")
      return { ...common, status: "stored", reply: r.reply, sources: [], candidates: 0 };
    let result;
    try {
      result = JSON.parse(r.output);
    } catch {
      result = null;
    }
    const ok = r.success === 1 && Array.isArray(result?.filtered);
    const sources: Source[] = [];
    if (ok)
      for (const hit of result.filtered) {
        if (typeof hit?.refId !== "string") continue;
        const source =
          hit.refKind === "trace"
            ? (lookup.get(hit.refId) as
                | { session: string; prompt: string; reply: string }
                | undefined)
            : undefined;
        const origin = source ? agent(source.session) : null;
        sources.push({
          id: hit.refId,
          agent: origin,
          score: typeof hit.score === "number" ? hit.score : undefined,
          ...(source && origin ? { prompt: source.prompt, reply: source.reply } : {}),
        });
      }
    return {
      ...common,
      duration: r.duration,
      sources,
      candidates: Array.isArray(result?.candidates) ? result.candidates.length : 0,
      status: !ok ? "failed" : sources.length ? "hit" : "miss",
    };
  });
  return { events, more: rows.length > pageSize };
}

export async function startOrcaViewer(root: string, workspace: string, onRead?: () => void) {
  const db = new Database(join(root, "data", "memos.db"), {
    readonly: true,
    fileMustExist: true,
    timeout: 500,
  });
  const token = randomBytes(32).toString("base64url");
  const staticRoot = fileURLToPath(new URL("../../../viewer/dist/", import.meta.url));
  let authority = "";
  const server = createServer(async (req, res) => {
    const fail = (code: number) => {
      res.writeHead(code);
      res.end();
    };
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("Referrer-Policy", "no-referrer");
    res.setHeader("X-Content-Type-Options", "nosniff");
    res.setHeader(
      "Content-Security-Policy",
      "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'",
    );
    try {
      if (
        req.headers.host !== authority ||
        (req.headers.origin && req.headers.origin !== "http://" + authority)
      )
        return fail(403);
      if (req.method !== "GET") return fail(405);
      const url = new URL(req.url ?? "/", "http://" + authority);
      if (url.pathname === "/api/v1/orca/activity") {
        if (req.headers.authorization !== "Bearer " + token) return fail(401);
        const offset = Number(url.searchParams.get("offset") ?? 0);
        if (!Number.isSafeInteger(offset) || offset < 0) return fail(400);
        onRead?.();
        // Other connections own all writes. Skip scanning the log until SQLite sees a commit.
        const etag = '"' + db.pragma("data_version", { simple: true }) + "-" + offset + '"';
        res.setHeader("ETag", etag);
        if (req.headers["if-none-match"] === etag) return fail(304);
        const page = db.transaction(() => activity(db, offset))();
        res.setHeader("Content-Type", "application/json; charset=utf-8");
        res.end(JSON.stringify({ workspace, ...page }));
        return;
      }
      const path = url.pathname === "/" ? "/orca.html" : url.pathname;
      if (
        path !== "/orca.html" &&
        path !== "/memos-logo.svg" &&
        !/^\/assets\/[\w.-]+\.(js|css)$/.test(path)
      )
        return fail(404);
      await serveStatic(res, path, { staticRoot });
    } catch {
      if (!res.headersSent) fail(500);
      else res.end();
    }
  });
  try {
    await new Promise<void>((resolve, reject) => {
      server.once("error", reject);
      server.listen(0, "127.0.0.1", resolve);
    });
  } catch (error) {
    db.close();
    throw error;
  }
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("Viewer port unavailable");
  authority = "127.0.0.1:" + address.port;
  return {
    url: "http://" + authority + "/#" + token,
    close: () =>
      new Promise<void>((resolve) => {
        server.close(() => {
          db.close();
          resolve();
        });
        server.closeAllConnections();
      }),
  };
}
