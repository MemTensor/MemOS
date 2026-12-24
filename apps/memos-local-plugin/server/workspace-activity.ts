import type Database from "better-sqlite3";
import type { TraceDTO } from "../agent-contract/dto.js";

type Reference = { id: string; agent: string | null; score?: number };
type RecordMeta = {
  id: string;
  logId: number;
  agent: string;
  session: string;
  at: number;
  kind: "write" | "recall";
  status: "stored" | "hit" | "miss" | "failed";
  sources: Reference[];
  candidates: number;
  duration?: number;
};
export type Activity = Omit<RecordMeta, "sources"> & {
  prompt: string;
  reply?: string;
  sources: (Reference & { prompt?: string; reply?: string })[];
};
export type WorkspaceTrace = TraceDTO & { client: string; readers: Record<string, number> };
export type AgentStats = {
  writes: number;
  recalls: number;
  hits: number;
  cross: number;
  failed: number;
};
export type ActivitySummary = {
  workspace: string;
  clients: Record<string, string>;
  stats: Record<string, AgentStats>;
  matrix: Record<string, Record<string, number>>;
  events: Activity[];
};

type TraceRow = Pick<
  TraceDTO,
  | "id"
  | "sessionId"
  | "ts"
  | "episodeId"
  | "turnId"
  | "userText"
  | "agentText"
  | "value"
  | "alpha"
  | "priority"
>;
type LogRow = {
  id: number;
  at: number;
  session: string;
  duration: number;
  ok: number;
  refs: string | null;
  candidates: number;
};
type Hit = { refKind?: string; refId?: string; score?: number };
const writersOf = (row: RecordMeta) =>
  new Set(row.sources.flatMap((s) => (s.agent ? [s.agent] : [])));
const cross = (row: RecordMeta) => row.sources.some((s) => s.agent && s.agent !== row.agent);

// Index only IDs, timestamps and retained edges. Fetch conversation text for
// the requested page on demand, never serialize raw log JSON or model inputs.
export class WorkspaceActivity {
  private records: RecordMeta[] = [];
  private writers = new Map<string, string>();
  private readers = new Map<string, Map<string, number>>();
  private version = -1;
  private traceById;
  private promptById;

  constructor(
    private db: Database.Database,
    readonly owner: string,
    readonly clients: Record<string, string>,
  ) {
    this.traceById = db.prepare<[string], TraceRow>(`
      SELECT id,session_id sessionId,ts,episode_id episodeId,turn_id turnId,
      substr(user_text,1,8193) userText,substr(agent_text,1,8193) agentText,value,alpha,priority
      FROM traces WHERE id=?`);
    this.promptById = db.prepare<[string], { prompt: string }>(`
      SELECT substr(json_extract(input_json,'$.query'),1,8193) prompt FROM api_logs WHERE id=?`);
  }

  private client(session: string) {
    const i = session.indexOf(":");
    const name = session.slice(0, i);
    return i > 0 && i + 1 < session.length && Object.hasOwn(this.clients, name) ? name : undefined;
  }

  // data_version is per connection. This reader is read-only, so all commits
  // come from other connections. Tests may supply a writable fixture.
  snapshot<T>(read: (version: number) => T) {
    return this.db.transaction(() => read(this.refresh()))();
  }

  private refresh() {
    const v = this.db.pragma("data_version", { simple: true }) as number;
    if (this.db.readonly && this.version === v) return v;
    const writers = new Map<string, string>();
    const readers = new Map<string, Map<string, number>>();
    const records: RecordMeta[] = [];
    // Keep the shared log card's numeric keys distinct from api_logs.id.
    // Navigation and joins always use the durable trace ID.
    const writes = this.db.prepare<
      [string],
      { id: string; logId: number; session: string; at: number }
    >(`
      SELECT id,-rowid logId,session_id session,ts at FROM traces WHERE owner_agent_kind=?`);
    for (const row of writes.iterate(this.owner)) {
      const agent = this.client(row.session);
      if (!agent) continue;
      writers.set(row.id, agent);
      records.push({ ...row, agent, kind: "write", status: "stored", sources: [], candidates: 0 });
    }
    const logs = this.db.prepare<[string], LogRow>(`
      SELECT id,called_at at,duration_ms duration,success ok,json_extract(input_json,'$.sessionId') session,
        CASE WHEN json_valid(output_json) THEN
          CASE WHEN json_type(output_json,'$.filtered')='array' THEN json_extract(output_json,'$.filtered') END
        END refs,
        CASE WHEN json_valid(output_json) THEN json_array_length(output_json,'$.candidates') END candidates
      FROM api_logs WHERE tool_name='memos_search' AND json_valid(input_json)
        AND json_extract(input_json,'$.type')='turn_start' AND json_extract(input_json,'$.agent')=?`);
    for (const row of logs.iterate(this.owner)) {
      const agent = typeof row.session === "string" && this.client(row.session);
      if (!agent) continue;
      const valid = row.ok === 1 && row.refs !== null;
      const refs: Hit[] = valid ? JSON.parse(row.refs!) : [];
      const seen = new Set<string>();
      const sources: Reference[] = [];
      for (const hit of refs) {
        if (typeof hit?.refId !== "string" || !hit.refId) continue;
        const id = hit.refId;
        const key = hit.refKind + ":" + id;
        if (seen.has(key)) continue;
        seen.add(key);
        const writer = hit.refKind === "trace" ? writers.get(id) : undefined;
        if (writer) {
          const counts = readers.get(id) ?? new Map<string, number>();
          counts.set(agent, (counts.get(agent) ?? 0) + 1);
          readers.set(id, counts);
        }
        sources.push({
          id,
          agent: writer ?? null,
          score: typeof hit.score === "number" ? hit.score : undefined,
        });
      }
      records.push({
        id: String(row.id),
        logId: row.id,
        at: row.at,
        session: row.session,
        agent,
        kind: "recall",
        sources,
        status: !valid ? "failed" : sources.length ? "hit" : "miss",
        duration: row.duration,
        candidates: row.candidates ?? 0,
      });
    }
    this.records = records.sort((a, b) => b.at - a.at || b.id.localeCompare(a.id));
    this.writers = writers;
    this.readers = readers;
    this.version = v;
    return v;
  }

  trace(id: string) {
    const client = this.writers.get(id);
    const row = client && this.traceById.get(id);
    if (!row) return;
    return {
      ...row,
      ownerAgentKind: this.owner,
      toolCalls: [],
      client,
      readers: Object.fromEntries(this.readers.get(id) ?? []),
    } satisfies WorkspaceTrace;
  }

  private detail(row: RecordMeta): Activity {
    if (row.kind === "write") {
      const trace = this.traceById.get(row.id);
      return { ...row, prompt: trace?.userText ?? "", reply: trace?.agentText };
    }
    const prompt = this.promptById.get(row.id)?.prompt;
    return {
      ...row,
      prompt: typeof prompt === "string" ? prompt : "",
      sources: row.sources.map((ref) => {
        const trace = ref.agent && this.traceById.get(ref.id);
        return trace
          ? { ...ref, prompt: trace.userText.slice(0, 1025), reply: trace.agentText.slice(0, 2049) }
          : ref;
      }),
    };
  }

  summary(workspace: string, since = 0): ActivitySummary {
    this.refresh();
    const names = Object.keys(this.clients);
    const stats: ActivitySummary["stats"] = {};
    const matrix: ActivitySummary["matrix"] = {};
    for (const name of names) {
      stats[name] = { writes: 0, recalls: 0, hits: 0, cross: 0, failed: 0 };
      matrix[name] = Object.fromEntries(names.map((n) => [n, 0]));
    }
    const events: Activity[] = [];
    for (const row of this.records) {
      if (row.at < since) break;
      if (events.length < 8) events.push(this.detail(row));
      const s = stats[row.agent];
      if (row.kind === "write") {
        s.writes++;
        continue;
      }
      s.recalls++;
      if (row.status === "hit") s.hits++;
      if (row.status === "failed") s.failed++;
      if (cross(row)) s.cross++;
      // A request contributes at most once per source, even with several traces.
      for (const writer of writersOf(row)) matrix[row.agent][writer]++;
    }
    return { workspace, clients: this.clients, stats, matrix, events };
  }

  page(params: URLSearchParams, offset: number, limit: number, since = 0, memories = false) {
    this.refresh();
    const client = params.get("client"),
      source = params.get("source"),
      trace = params.get("trace");
    const event = params.get("event");
    const status = params.get("status");
    // The shared Logs tab sends a comma-separated list for search aliases.
    const tool = memories ? "memory_add" : params.get("tool") || params.get("tools");
    const tools = tool ? new Set(tool.split(",")) : null;
    const q = params.get("q")?.trim().toLowerCase();
    const matches = q
      ? new Set(
          this.db
            .prepare<[string, string], { id: string }>(
              `
      SELECT id FROM traces WHERE owner_agent_kind=? AND instr(lower(user_text||char(10)||agent_text),?)>0`,
            )
            .all(this.owner, q)
            .map((r) => r.id),
        )
      : null;
    const queries =
      q && !memories
        ? new Set(
            this.db
              .prepare<[string], { id: number }>(
                `
      SELECT id FROM api_logs WHERE tool_name='memos_search' AND json_valid(input_json)
      AND instr(lower(json_extract(input_json,'$.query')),?)>0`,
              )
              .all(q)
              .map((r) => String(r.id)),
          )
        : null;
    const rows = this.records.filter((r) => {
      if (
        (event && (r.kind !== "recall" || r.id !== event)) ||
        r.at < since ||
        (client && client !== r.agent)
      )
        return false;
      if (tools && !tools.has(r.kind === "write" ? "memory_add" : "memos_search")) return false;
      if (status && (status === "cross" ? !cross(r) : r.status !== status)) return false;
      if (
        (source || trace) &&
        !r.sources.some(
          (s) => s.agent && (!source || s.agent === source) && (!trace || trace === s.id),
        )
      )
        return false;
      return (
        !q ||
        r.session.toLowerCase().includes(q) ||
        r.id.toLowerCase().includes(q) ||
        (r.kind === "write"
          ? matches?.has(r.id)
          : queries?.has(r.id) ||
            r.sources.some(
              (s) => s.id.toLowerCase().includes(q) || (s.agent && matches?.has(s.id)),
            ))
      );
    });
    const slice = rows.slice(offset, offset + limit);
    const pagination = {
      total: rows.length,
      offset,
      limit,
      nextOffset: offset + limit < rows.length ? offset + limit : undefined,
    };
    return {
      ...pagination,
      traces: memories ? slice.map((r) => this.trace(r.id)) : undefined,
      events: memories ? undefined : slice.map((r) => this.detail(r)),
    };
  }
}
