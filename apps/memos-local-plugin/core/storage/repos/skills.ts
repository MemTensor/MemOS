import type { EmbeddingVector, ShareScope, SkillId, SkillRow } from "../../types.js";
import type { SkillListFilter, StorageDb } from "../types.js";
import { buildInsert, buildUpdate } from "../tx.js";
import { scanAndTopK, type VectorHit } from "../vector.js";
import {
  clampLimit,
  fromBlob,
  fromJsonText,
  joinWhere,
  MAX_PAGE_LIMIT,
  normalizeShareForStorage,
  ownerFieldsFromRaw,
  ownerParamsFromRow,
  toBlob,
  toJsonText,
} from "./_helpers.js";

export const IDLE_ARCHIVE_BATCH_LIMIT = 500;

const IDLE_ARCHIVE_PREDICATE =
  "status = 'active' AND eta < @min_eta AND COALESCE(last_used_at, created_at) <= @cutoff";

const COLUMNS = [
  "id",
  "owner_agent_kind",
  "owner_profile_id",
  "owner_workspace_id",
  "name",
  "status",
  "invocation_guide",
  "procedure_json",
  "eta",
  "support",
  "gain",
  "trials_attempted",
  "trials_passed",
  "source_policies_json",
  "source_world_json",
  "vec",
  "created_at",
  "updated_at",
  "version",
  "share_scope",
  "share_target",
  "shared_at",
  "edited_at",
  "evidence_anchors_json",
  "usage_count",
  "last_used_at",
];

export interface SkillSearchMeta {
  name: string;
  status: SkillRow["status"];
  eta: number;
  gain: number;
  owner_agent_kind?: string;
  owner_profile_id?: string;
  owner_workspace_id?: string | null;
}

export function makeSkillsRepo(db: StorageDb) {
  const insert = db.prepare(buildInsert({ table: "skills", columns: COLUMNS }));
  const upsert = db.prepare(
    buildInsert({ table: "skills", columns: COLUMNS, onConflict: "replace" }),
  );
  const updateStatus = db.prepare(
    buildUpdate({ table: "skills", columns: ["id", "status", "updated_at"] }),
  );
  const updateTrials = db.prepare(
    buildUpdate({
      table: "skills",
      columns: ["id", "trials_attempted", "trials_passed", "eta", "updated_at"],
    }),
  );
  const selectById = db.prepare<{ id: string }, RawSkillRow>(
    `SELECT ${COLUMNS.join(", ")} FROM skills WHERE id=@id`,
  );
  const selectByName = db.prepare<{ name: string }, RawSkillRow>(
    `SELECT ${COLUMNS.join(", ")} FROM skills WHERE name=@name`,
  );

  return {
    insert(row: SkillRow): void {
      insert.run(rowToParams(row));
    },

    upsert(row: SkillRow): void {
      upsert.run(rowToParams(row));
    },

    setStatus(id: SkillId, status: SkillRow["status"], updatedAt: number): void {
      updateStatus.run({ id, status, updated_at: updatedAt });
    },

    /**
     * Atomically select and archive one oldest-first batch. Keeping candidate
     * selection and the conditional transition in one SQLite statement
     * removes the read/update race and avoids hundreds of UPDATE round-trips.
     */
    archiveNextIdleBatch(input: {
      minEtaForRetrieval: number;
      cutoff: number;
      updatedAt: number;
      limit?: number;
    }): SkillRow[] {
      const requestedLimit = Number.isFinite(input.limit)
        ? Math.floor(input.limit!)
        : IDLE_ARCHIVE_BATCH_LIMIT;
      const params = {
        min_eta: input.minEtaForRetrieval,
        cutoff: input.cutoff,
        updated_at: input.updatedAt,
        limit: Math.max(1, Math.min(IDLE_ARCHIVE_BATCH_LIMIT, requestedLimit)),
      };
      const sql = `
        WITH candidates AS (
          SELECT id
            FROM skills
           WHERE ${IDLE_ARCHIVE_PREDICATE}
           ORDER BY COALESCE(last_used_at, created_at) ASC
           LIMIT @limit
        )
        UPDATE skills
           SET status = 'archived', updated_at = @updated_at
         WHERE id IN (SELECT id FROM candidates)
           AND ${IDLE_ARCHIVE_PREDICATE}
        RETURNING ${COLUMNS.join(", ")}`;
      return db.prepare<typeof params, RawSkillRow>(sql).all(params).map(mapRow);
    },

    bumpTrial(
      id: SkillId,
      passed: boolean,
      updatedAt: number,
    ): { trialsAttempted: number; trialsPassed: number; eta: number } {
      const row = selectById.get({ id });
      if (!row) throw new Error(`[skills] bumpTrial: not found: ${id}`);
      const trialsAttempted = row.trials_attempted + 1;
      const trialsPassed = row.trials_passed + (passed ? 1 : 0);
      const eta = trialEtaWithPrior(
        row.eta,
        row.trials_attempted,
        row.trials_passed,
        trialsAttempted,
        trialsPassed,
      );
      updateTrials.run({
        id,
        trials_attempted: trialsAttempted,
        trials_passed: trialsPassed,
        eta,
        updated_at: updatedAt,
      });
      return { trialsAttempted, trialsPassed, eta };
    },

    getById(id: SkillId): SkillRow | null {
      const r = selectById.get({ id });
      return r ? mapRow(r) : null;
    },

    getByName(name: string): SkillRow | null {
      const r = selectByName.get({ name });
      return r ? mapRow(r) : null;
    },

    getByOwnerName(
      ownerAgentKind: string | undefined,
      ownerProfileId: string | undefined,
      name: string,
    ): SkillRow | null {
      const owner = ownerParamsFromRow({ ownerAgentKind, ownerProfileId });
      const params = {
        owner_agent_kind: owner.owner_agent_kind as string,
        owner_profile_id: owner.owner_profile_id as string,
        name,
      };
      const sql = `
        SELECT ${COLUMNS.join(", ")}
          FROM skills
         WHERE owner_agent_kind = @owner_agent_kind
           AND owner_profile_id = @owner_profile_id
           AND name = @name
         LIMIT 1`;
      const row = db.prepare<typeof params, RawSkillRow>(sql).get(params);
      return row ? mapRow(row) : null;
    },

    findLiveByPolicyId(policyId: string): SkillRow | null {
      const sql = `
        SELECT ${COLUMNS.join(", ")}
          FROM skills
         WHERE status != 'archived'
           AND EXISTS (
             SELECT 1
               FROM json_each(skills.source_policies_json) j
              WHERE j.value = @policy_id
           )
         ORDER BY updated_at DESC, id DESC
         LIMIT 1`;
      const row = db
        .prepare<{ policy_id: string }, RawSkillRow>(sql)
        .get({ policy_id: policyId });
      return row ? mapRow(row) : null;
    },

    resolveUniqueName(row: SkillRow): string {
      const owner = ownerParamsFromRow(row);
      const ownerKind = owner.owner_agent_kind as string;
      const ownerProfile = owner.owner_profile_id as string;
      const existing = db
        .prepare<{ owner_agent_kind: string; owner_profile_id: string; name: string }, { id: string }>(
          `SELECT id FROM skills WHERE owner_agent_kind = @owner_agent_kind AND owner_profile_id = @owner_profile_id AND name = @name LIMIT 1`,
        );
      const isFree = (candidate: string): boolean => {
        const hit = existing.get({ owner_agent_kind: ownerKind, owner_profile_id: ownerProfile, name: candidate });
        return !hit || hit.id === row.id;
      };
      if (isFree(row.name)) return row.name;
      for (let suffix = 2; suffix <= 50; suffix++) {
        const candidate = `${row.name}_${suffix}`;
        if (isFree(candidate)) return candidate;
      }
      return `${row.name}_${row.id.slice(-6)}`;
    },

    insertIfNoLiveForPolicy(
      policyId: string,
      row: SkillRow,
    ): { inserted: boolean; row: SkillRow } {
      return db.tx(() => {
        const liveSql = `
          SELECT 1
            FROM skills
           WHERE status != 'archived'
             AND EXISTS (
               SELECT 1
                 FROM json_each(skills.source_policies_json) j
                WHERE j.value = @policy_id
             )
           LIMIT 1`;
        if (db.prepare<{ policy_id: string }>(liveSql).get({ policy_id: policyId })) {
          return { inserted: false, row };
        }
        const owner = ownerParamsFromRow(row);
        const ownerKind = owner.owner_agent_kind as string;
        const ownerProfile = owner.owner_profile_id as string;
        const names = new Set(
          db
            .prepare<{ owner_agent_kind: string; owner_profile_id: string }, { id: string; name: string }>(
              `SELECT id, name FROM skills WHERE owner_agent_kind = @owner_agent_kind AND owner_profile_id = @owner_profile_id`,
            )
            .all({ owner_agent_kind: ownerKind, owner_profile_id: ownerProfile })
            .filter((r) => r.id !== row.id)
            .map((r) => r.name),
        );
        let name = row.name;
        if (names.has(name)) {
          let chosen: string | null = null;
          for (let suffix = 2; suffix <= 50; suffix++) {
            const candidate = `${row.name}_${suffix}`;
            if (!names.has(candidate)) {
              chosen = candidate;
              break;
            }
          }
          name = chosen ?? `${row.name}_${row.id.slice(-6)}`;
        }
        const nextRow: SkillRow = name === row.name ? row : { ...row, name };
        upsert.run(rowToParams(nextRow));
        return { inserted: true, row: nextRow };
      });
    },

    list(filter: SkillListFilter = {}): SkillRow[] {
      const fragments: string[] = [];
      const params: Record<string, unknown> = {};
      if (filter.status) {
        fragments.push(`status = @status`);
        params.status = filter.status;
      }
      if (filter.minEta !== undefined) {
        fragments.push(`eta >= @min_eta`);
        params.min_eta = filter.minEta;
      }
      const where = joinWhere(fragments);
      const dir = filter.newestFirst !== false ? "DESC" : "ASC";
      const limit = clampLimit(filter.limit ?? MAX_PAGE_LIMIT);
      const offset = Math.max(filter.offset ?? 0, 0);
      const page = `ORDER BY updated_at ${dir}, id ${dir} LIMIT ${limit} OFFSET ${offset}`;
      const sql = `SELECT ${COLUMNS.join(", ")} FROM skills ${where} ${page}`;
      return db.prepare<typeof params, RawSkillRow>(sql).all(params).map(mapRow);
    },

    count(filter: Omit<SkillListFilter, "limit" | "offset"> = {}): number {
      const fragments: string[] = [];
      const params: Record<string, unknown> = {};
      if (filter.status) {
        fragments.push(`status = @status`);
        params.status = filter.status;
      }
      if (filter.minEta !== undefined) {
        fragments.push(`eta >= @min_eta`);
        params.min_eta = filter.minEta;
      }
      const where = joinWhere(fragments);
      const sql = `SELECT COUNT(*) AS n FROM skills ${where}`;
      return db.prepare<typeof params, { n: number }>(sql).get(params)?.n ?? 0;
    },

    searchByVector(
      query: EmbeddingVector,
      k: number,
      opts: { statusIn?: SkillRow["status"][]; hardCap?: number } = {},
    ): Array<VectorHit<string, SkillSearchMeta>> {
      const statusIn = opts.statusIn;
      const whereParts: string[] = ["vec IS NOT NULL"];
      const params: Record<string, unknown> = {};
      if (statusIn && statusIn.length > 0) {
        const placeholders = statusIn.map((_, i) => `@status_${i}`).join(",");
        whereParts.push(`status IN (${placeholders})`);
        statusIn.forEach((s, i) => {
          params[`status_${i}`] = s;
        });
      }
      return scanAndTopK<SkillSearchMeta>(
        db,
        "skills",
        ["name", "status", "eta", "gain", "owner_agent_kind", "owner_profile_id", "owner_workspace_id"],
        query,
        k,
        {
          vecColumn: "vec",
          where: whereParts.join(" AND "),
          params,
          hardCap: opts.hardCap,
        },
      );
    },

    /**
     * Keyword channel — FTS5 trigram MATCH against `skills_fts`.
     * Indices `name` + `invocation_guide`. Returns hits with the same
     * `meta` shape `searchByVector` produces so the retrieval ranker
     * can fuse channels via RRF.
     */
    searchByText(
      ftsMatch: string,
      k: number,
      opts: { statusIn?: SkillRow["status"][] } = {},
    ): Array<VectorHit<string, SkillSearchMeta>> {
      if (!ftsMatch || k <= 0) return [];
      const params: Record<string, unknown> = {
        match: ftsMatch,
        k: Math.max(1, Math.min(200, Math.floor(k))),
      };
      const whereParts: string[] = [];
      if (opts.statusIn && opts.statusIn.length > 0) {
        const placeholders = opts.statusIn.map((_, i) => `@status_${i}`).join(",");
        whereParts.push(`s.status IN (${placeholders})`);
        opts.statusIn.forEach((st, i) => {
          params[`status_${i}`] = st;
        });
      }
      const extra = whereParts.length > 0 ? ` AND ${whereParts.join(" AND ")}` : "";
      const sql = `
        SELECT s.id   AS id,
               s.name AS name,
               s.status AS status,
               s.eta  AS eta,
               s.gain AS gain,
               s.owner_agent_kind AS owner_agent_kind,
               s.owner_profile_id AS owner_profile_id,
               s.owner_workspace_id AS owner_workspace_id
          FROM skills_fts f
          JOIN skills      s ON s.id = f.skill_id
         WHERE skills_fts MATCH @match${extra}
         ORDER BY rank
         LIMIT @k`;
      const rows = db
        .prepare<typeof params, { id: string; name: string; status: SkillRow["status"]; eta: number; gain: number; owner_agent_kind: string; owner_profile_id: string; owner_workspace_id: string | null }>(sql)
        .all(params);
      return rows.map((r, idx) => ({
        id: r.id,
        score: 1 / (idx + 1),
        meta: { name: r.name, status: r.status, eta: r.eta, gain: r.gain, owner_agent_kind: r.owner_agent_kind, owner_profile_id: r.owner_profile_id, owner_workspace_id: r.owner_workspace_id },
      }));
    },

    /**
     * Pattern channel — substring fallback for short queries (e.g. 2-char
     * CJK). Searched over `name` + `invocation_guide`.
     */
    searchByPattern(
      terms: readonly string[],
      k: number,
      opts: { statusIn?: SkillRow["status"][] } = {},
    ): Array<VectorHit<string, SkillSearchMeta>> {
      if (!terms || terms.length === 0 || k <= 0) return [];
      const dedup = Array.from(new Set(terms.map((t) => String(t).trim()).filter(Boolean)));
      if (dedup.length === 0) return [];
      const params: Record<string, unknown> = {
        k: Math.max(1, Math.min(200, Math.floor(k))),
      };
      const ors: string[] = [];
      const matchScores: string[] = [];
      const limitedTerms = dedup.slice(0, 16);
      limitedTerms.forEach((t, i) => {
        const key = `pat_${i}`;
        const escaped = t.replace(/[\\%_]/g, (m) => `\\${m}`);
        params[key] = `%${escaped}%`;
        const match =
          `(name LIKE @${key} ESCAPE '\\' OR invocation_guide LIKE @${key} ESCAPE '\\')`;
        ors.push(match);
        matchScores.push(`CASE WHEN ${match} THEN 1 ELSE 0 END`);
      });
      const whereParts: string[] = [`(${ors.join(" OR ")})`];
      if (opts.statusIn && opts.statusIn.length > 0) {
        const placeholders = opts.statusIn.map((_, i) => `@status_${i}`).join(",");
        whereParts.push(`status IN (${placeholders})`);
        opts.statusIn.forEach((st, i) => {
          params[`status_${i}`] = st;
        });
      }
      const sql = `
        SELECT id, name, status, eta, gain, owner_agent_kind, owner_profile_id,
               owner_workspace_id, (${matchScores.join(" + ")}) AS pattern_matches
          FROM skills
         WHERE ${whereParts.join(" AND ")}
         ORDER BY pattern_matches DESC, updated_at DESC
         LIMIT @k`;
      const rows = db
        .prepare<typeof params, { id: string; name: string; status: SkillRow["status"]; eta: number; gain: number; owner_agent_kind: string; owner_profile_id: string; owner_workspace_id: string | null; pattern_matches: number }>(sql)
        .all(params);
      return rows.map((r) => ({
        id: r.id,
        score: r.pattern_matches / limitedTerms.length,
        meta: { name: r.name, status: r.status, eta: r.eta, gain: r.gain, owner_agent_kind: r.owner_agent_kind, owner_profile_id: r.owner_profile_id, owner_workspace_id: r.owner_workspace_id },
      }));
    },

    deleteById(id: SkillId): void {
      db.prepare<{ id: string }>(`DELETE FROM skills WHERE id=@id`).run({ id });
    },

    /**
     * Apply a share-state transition. `scope = null` clears the share
     * fields and resets `shared_at`. Mirrors `traces.updateShare`.
     */
    updateShare(
      id: SkillId,
      share: {
        scope: ShareScope | null;
        target?: string | null;
        sharedAt?: number | null;
      },
    ): void {
      db.prepare<{
        id: string;
        share_scope: string | null;
        share_target: string | null;
        shared_at: number | null;
      }>(
        `UPDATE skills SET share_scope=@share_scope, share_target=@share_target, shared_at=@shared_at WHERE id=@id`,
      ).run({
        id,
        share_scope: normalizeShareForStorage(share.scope),
        share_target: share.target ?? null,
        shared_at: share.sharedAt ?? null,
      });
    },

    /**
     * User-driven content patch from the viewer's edit modal. Only the
     * narrowly user-facing fields are mutable here; trial counters,
     * vectors, and source ids stay owned by the algorithm pipeline.
     * Stamps `edited_at = Date.now()` whenever any field changes.
     */
    updateContent(
      id: SkillId,
      patch: { name?: string; invocationGuide?: string },
    ): void {
      const sets: string[] = [];
      const params: Record<string, unknown> = { id };
      if (patch.name !== undefined) {
        sets.push("name = @name");
        params.name = patch.name;
      }
      if (patch.invocationGuide !== undefined) {
        sets.push("invocation_guide = @invocation_guide");
        params.invocation_guide = patch.invocationGuide;
      }
      if (sets.length === 0) return;
      sets.push("edited_at = @edited_at");
      params.edited_at = Date.now();
      const sql = `UPDATE skills SET ${sets.join(", ")} WHERE id = @id`;
      db.prepare<typeof params>(sql).run(params);
    },

    updateVector(id: SkillId, vec: EmbeddingVector): boolean {
      const res = db.prepare<{ id: string; vec: Buffer; updated_at: number }>(
        `UPDATE skills SET vec=@vec, updated_at=@updated_at WHERE id=@id`,
      ).run({ id, vec: toBlob(vec)!, updated_at: Date.now() });
      return res.changes > 0;
    },

    recordUse(id: SkillId, usedAt: number): boolean {
      const res = db.prepare<{ id: string; last_used_at: number }>(
        `UPDATE skills
            SET usage_count = COALESCE(usage_count, 0) + 1,
                last_used_at = @last_used_at
          WHERE id = @id`,
      ).run({ id, last_used_at: usedAt });
      return res.changes > 0;
    },
  };
}

function trialEtaWithPrior(
  currentEta: number,
  previousAttempts: number,
  previousPasses: number,
  nextAttempts: number,
  nextPasses: number,
): number {
  const priorStrength = 1;
  const priorEta = clamp01(
    currentEta * (priorStrength + previousAttempts) - previousPasses,
  );
  return clamp01((priorEta * priorStrength + nextPasses) / (priorStrength + nextAttempts));
}

interface RawSkillRow {
  id: string;
  owner_agent_kind: string;
  owner_profile_id: string;
  owner_workspace_id: string | null;
  name: string;
  status: SkillRow["status"];
  invocation_guide: string;
  procedure_json: string;
  eta: number;
  support: number;
  gain: number;
  trials_attempted: number;
  trials_passed: number;
  source_policies_json: string;
  source_world_json: string;
  vec: Buffer | null;
  created_at: number;
  updated_at: number;
  version: number;
  share_scope: string | null;
  share_target: string | null;
  shared_at: number | null;
  edited_at: number | null;
  evidence_anchors_json: string;
  usage_count: number;
  last_used_at: number | null;
}

function rowToParams(row: SkillRow): Record<string, unknown> {
  return {
    id: row.id,
    ...ownerParamsFromRow(row),
    name: row.name,
    status: row.status,
    invocation_guide: row.invocationGuide,
    procedure_json: toJsonText(row.procedureJson ?? null),
    eta: row.eta,
    support: row.support,
    gain: row.gain,
    trials_attempted: row.trialsAttempted,
    trials_passed: row.trialsPassed,
    source_policies_json: toJsonText(row.sourcePolicyIds),
    source_world_json: toJsonText(row.sourceWorldModelIds),
    vec: toBlob(row.vec),
    created_at: row.createdAt,
    updated_at: row.updatedAt,
    version: row.version ?? 1,
    share_scope: normalizeShareForStorage(row.share?.scope),
    share_target: row.share?.target ?? null,
    shared_at: row.share?.sharedAt ?? null,
    edited_at: row.editedAt ?? null,
    evidence_anchors_json: toJsonText(row.evidenceAnchors),
    usage_count: row.usageCount ?? 0,
    last_used_at: row.lastUsedAt ?? null,
  };
}

function clamp01(n: number): number {
  if (!Number.isFinite(n)) return 0;
  if (n < 0) return 0;
  if (n > 1) return 1;
  return n;
}

function mapRow(r: RawSkillRow): SkillRow {
  return {
    id: r.id,
    ...ownerFieldsFromRaw(r),
    name: r.name,
    status: r.status,
    invocationGuide: r.invocation_guide,
    procedureJson: fromJsonText(r.procedure_json, null),
    eta: r.eta,
    support: r.support,
    gain: r.gain,
    trialsAttempted: r.trials_attempted,
    trialsPassed: r.trials_passed,
    sourcePolicyIds: fromJsonText(r.source_policies_json, []),
    sourceWorldModelIds: fromJsonText(r.source_world_json, []),
    evidenceAnchors: fromJsonText(r.evidence_anchors_json, []),
    vec: fromBlob(r.vec),
    createdAt: r.created_at,
    updatedAt: r.updated_at,
    version: r.version ?? 1,
    share:
      r.share_scope != null
        ? {
            scope: normalizeShareForStorage(r.share_scope) as ShareScope,
            target: r.share_target,
            sharedAt: r.shared_at,
          }
        : null,
    editedAt: r.edited_at,
    usageCount: r.usage_count ?? 0,
    lastUsedAt: r.last_used_at ?? null,
  };
}
