import { createHash } from "node:crypto";
import type { ServerOptions } from "../types.js";
import { writeJson } from "../middleware/io.js";
import type { RouteContext, Routes } from "./registry.js";

export function registerWorkspaceRoutes(
  routes: Routes,
  workspace: NonNullable<ServerOptions["workspace"]>,
) {
  const { activity, name } = workspace;
  routes.set("GET /api/v1/health", () => ({
    ok: true,
    readOnly: true,
    workspace: name,
    agent: activity.owner,
    clients: activity.clients,
  }));

  function read({ req, res, url, params }: RouteContext) {
    const p = url.searchParams;
    const days = Number(p.get("days") ?? 0);
    const offset = Number(p.get("offset") ?? 0);
    const limit = Number(p.get("limit") ?? 20);
    if (
      ![0, 7, 30, 90].includes(days) ||
      !Number.isSafeInteger(offset) ||
      offset < 0 ||
      !Number.isInteger(limit) ||
      limit < 1 ||
      limit > 500
    )
      return writeJson(res, 400, { error: "Invalid range" });
    const since = days ? Date.now() - days * 86400000 : 0;
    workspace.onRead?.();
    return activity.snapshot((version) => {
      if (!days) {
        const tag =
          '"' +
          version +
          "-" +
          createHash("sha256")
            .update(url.pathname + url.search)
            .digest("hex") +
          '"';
        res.setHeader("ETag", tag);
        if (req.headers["if-none-match"] === tag) {
          res.writeHead(304).end();
          return;
        }
      }
      if (params.id)
        return activity.trace(params.id) ?? writeJson(res, 404, { error: "Unknown trace" });
      if (url.pathname === "/api/v1/traces") return activity.page(p, offset, limit, since, true);
      if (url.pathname === "/api/v1/api-logs") {
        const { events, ...page } = activity.page(p, offset, limit, since);
        return {
          ...page,
          logs: events!.map((event) => ({
            id: event.logId,
            inputJson: "{}",
            outputJson: "{}",
            toolName: event.kind === "write" ? "memory_add" : "memos_search",
            calledAt: event.at,
            durationMs: event.duration ?? 0,
            success: event.status !== "failed",
            activity: event,
          })),
        };
      }
      return activity.summary(name, since);
    });
  }
  for (const path of ["overview", "metrics", "traces", "api-logs"])
    routes.set("GET /api/v1/" + path, read);
  routes.setPattern("GET /api/v1/traces/:id", read);
}
