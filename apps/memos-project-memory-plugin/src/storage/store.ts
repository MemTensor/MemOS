import { antigravityProjects } from '../adapters/antigravity-app/projects.ts';
import { sidebarAgent, sidebarKey } from '../adapters/_shared/sidebar-project.ts';
import { DirectoryBindings } from './directory-bindings.ts';
import { codexProjects, type CodexProject } from '../adapters/codex-cli/projects.ts';
import { workBuddyGap } from '../adapters/workbuddy/turn.ts';
import { workbuddyProjects, workbuddyScopePrefix } from '../adapters/workbuddy/projects.ts';
import { captureGap, isAnswer, orderCaptured } from './turn-capture.ts';
import { orderTurnTraces } from './trace-order.ts';
import { encodeTraceRaw, readTrace } from './trace-content.ts';
import { InternalIds, internalId } from './internal-ids.ts';
import { retentionMs, type Deliveries } from './deliveries.ts';
import { shiftCalendarMonths, connectionIdentity, defaultUploadMaxTokens, type Configuration } from '../config/config.ts';
import { hasTaskContent } from '../adapters/_shared/message-content.ts';
import { topicContent } from '../recall/format.ts';
import { DatabaseSync } from 'node:sqlite';
import { randomUUID, createHash } from 'node:crypto';
import { isDeepStrictEqual } from 'node:util';
import { basename, isAbsolute, resolve } from 'node:path';
import { chmodSync, existsSync } from 'node:fs';
import type { AgentEvent, TraceInput, Message } from '../adapters/types.ts';
import { normalizeTaskTrace } from '../adapters/_shared/task-trace.ts';
import { taskRecord } from '../adapters/_shared/task-records.ts';
import { captureCapacity, CaptureCapacityError } from './capture-capacity.ts';
import { sanitizeStoredContent } from './sanitize-content.ts';
import { stripImages } from '../adapters/_shared/image-content.ts';
import { CodexStorage } from './codex-store.ts';
import { MemoryScopes } from './memory-scopes.ts';
import { CloudDiagnostics } from './diagnostics.ts';
import { CreateContexts } from './create-contexts.ts';
import { projectHistoryDownloads } from './history-downloads.ts';
import { filterUploadTraces } from './upload-filter.ts';
import { isoTime, object } from '../adapters/_shared/transcript.ts';
import { filterBindRecords, isTraceControl } from '../adapters/_shared/bind-records.ts';
import type { CodexSnapshot } from '../adapters/codex-cli/types.ts';
export interface Session {
    id: string;
    title: string | null;
    titleRevision: number | null;
    agentType: string;
    nativeSessionId: string;
    cwd: string;
    taskId: string;
    objectId: string;
    currentTurnId: string | null;
    overview: string | null;
    overviewDelivered: number;
    parentNativeSessionId: string | null;
    createdAt: string;
}
export interface Binding {
    connectionId: string;
    objectId: string;
    spaceIds: string[];
    baseUrl: string;
    status: 'unbound' | 'creating' | 'bound';
}
export interface Batch {
    connectionId: string;
    id: string;
    conversationId: string | null;
    sessionId: string;
    objectId: string;
    spaceIds: string[] | null;
    messages: Message[];
    status: string;
    uploaded: boolean;
    attempts: number;
    error: string | null;
    taskId: string | null;
    processingStatus: string | null;
    createdAt: string;
}
type Row = Record<string, unknown>;
type TrimBudget = { maxId: number; limit: number; bytes: number };
interface Project { id: string; name: string; root: string; createdAt: string }
const now = () => new Date().toISOString();
const historyRetentionMonths = 3;
const traceRetentionDays = 7;
const visibleTraceSql = "COALESCE(json_extract(raw,'$.type'),'') NOT IN ('memos-bind-operation','memos-skill-read')";
export class Store {
    readonly directoryBindings = new DirectoryBindings(this);
    db: DatabaseSync;
    private ids: InternalIds;
    onUploadQueued?: () => void;
    admitsSnapshot?: (targets: number, bytes: number, replacing?: string) => boolean;
    codex: CodexStorage;
    memory: MemoryScopes;
    cloudDiagnostics: CloudDiagnostics;
    creation: CreateContexts;
    config?: Configuration;
    readonly home?: string;
    readonly antigravityProjects: ReturnType<typeof antigravityProjects>;
    readonly codexProjects: ReturnType<typeof codexProjects>;
    readonly workbuddyProjects: ReturnType<typeof workbuddyProjects>;
    private lastBoundAt = 0;
    // Transient holds do not rewrite the binding snapshot or consume upload attempts.
    readonly suspendedSpaces = new Set<string>();
    get uploadMaxTokens() { return this.config?.value.uploadMaxTokens ?? defaultUploadMaxTokens; }
    captureCapacity() { return captureCapacity(this.db); }
    requireCaptureSpace() {
        if (this.captureCapacity().status === 'stopped') throw new CaptureCapacityError();
    }
    constructor(path: string | DatabaseSync, config?: Configuration, home?: string) {
        this.config = config;
        this.home = home;
        this.codexProjects = codexProjects(home);
        this.antigravityProjects = antigravityProjects(home);
        this.workbuddyProjects = workbuddyProjects(home);
        // A history reader attaches to the already-migrated database with a read-only SQLite handle.
        if (typeof path !== 'string') {
            this.db = path;
            this.ids = new InternalIds(this.db, false);
            this.memory = new MemoryScopes(this);
            this.codex = new CodexStorage(this);
            this.creation = new CreateContexts(this);
            this.cloudDiagnostics = new CloudDiagnostics(path);
            return;
        }
        this.db = new DatabaseSync(path);
        this.db.function('space_suspended', id => Number(this.suspendedSpaces.has(String(id))));
        this.ids = new InternalIds(this.db, true);
        this.db.exec(`PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,root TEXT NOT NULL,createdAt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,name TEXT NOT NULL,projectId TEXT REFERENCES projects(id),objectId TEXT NOT NULL,createdAt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bindings(objectId TEXT PRIMARY KEY,spaceId TEXT,baseUrl TEXT NOT NULL,name TEXT NOT NULL,status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auto_space_attempts(scopeId TEXT NOT NULL,connectionId TEXT NOT NULL,nativeSessionId TEXT NOT NULL,
    PRIMARY KEY(scopeId,connectionId,nativeSessionId)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS space_names(connectionId TEXT NOT NULL,spaceId TEXT NOT NULL,name TEXT NOT NULL,PRIMARY KEY(connectionId,spaceId)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS space_domains(baseUrl TEXT NOT NULL,spaceId TEXT NOT NULL,domains TEXT NOT NULL,PRIMARY KEY(baseUrl,spaceId));
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,agentType TEXT NOT NULL,nativeSessionId TEXT NOT NULL,cwd TEXT NOT NULL,taskId TEXT REFERENCES tasks(id),objectId TEXT NOT NULL,currentTurnId TEXT,overview TEXT,parentNativeSessionId TEXT,createdAt TEXT NOT NULL,UNIQUE(agentType,nativeSessionId));
CREATE TABLE IF NOT EXISTS turns(id TEXT PRIMARY KEY,sessionId TEXT REFERENCES sessions(id),nativeKey TEXT NOT NULL,createdAt TEXT NOT NULL,UNIQUE(sessionId,nativeKey));
CREATE TABLE IF NOT EXISTS local_turn_state(
    conversationId TEXT PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE,
    outcome TEXT, pendingTargets TEXT, connectionId TEXT);
CREATE INDEX IF NOT EXISTS pending_local_turns ON local_turn_state(conversationId) WHERE pendingTargets IS NOT NULL;
CREATE TABLE IF NOT EXISTS traces(id INTEGER PRIMARY KEY AUTOINCREMENT,sessionId TEXT REFERENCES sessions(id),conversationId TEXT,sourceId TEXT NOT NULL,raw TEXT NOT NULL,message TEXT NOT NULL,batchId TEXT,createdAt TEXT NOT NULL,UNIQUE(sessionId,sourceId));
CREATE INDEX IF NOT EXISTS trace_source ON traces(sourceId);
CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY,sessionId TEXT REFERENCES sessions(id),objectId TEXT NOT NULL,spaceId TEXT,messages TEXT NOT NULL,status TEXT NOT NULL,uploaded INTEGER NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,error TEXT,taskId TEXT,processingStatus TEXT,createdAt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recalls(id TEXT PRIMARY KEY,sessionId TEXT REFERENCES sessions(id),conversationId TEXT,kind TEXT NOT NULL,query TEXT,data TEXT,content TEXT,status TEXT NOT NULL,createdAt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS history_downloads(agentType TEXT NOT NULL,nativeSessionId TEXT NOT NULL,digest TEXT NOT NULL,messageCount INTEGER NOT NULL,createdAt TEXT NOT NULL,
    PRIMARY KEY(agentType,nativeSessionId,digest)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS history_downloads_created ON history_downloads(createdAt);
CREATE TABLE IF NOT EXISTS mcp_tool_contexts(agentType TEXT NOT NULL,nativeSessionId TEXT NOT NULL,toolCallId TEXT NOT NULL,context TEXT NOT NULL,PRIMARY KEY(agentType,nativeSessionId,toolCallId));
CREATE TABLE IF NOT EXISTS mcp_submissions(id INTEGER PRIMARY KEY,scopeId TEXT NOT NULL,connectionId TEXT NOT NULL,spaceId TEXT NOT NULL,taskId TEXT,status TEXT NOT NULL,createdAt TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS project_submission_task ON mcp_submissions(taskId) WHERE taskId IS NOT NULL;
CREATE TABLE IF NOT EXISTS diagnostics(id INTEGER PRIMARY KEY AUTOINCREMENT,message TEXT NOT NULL,createdAt TEXT NOT NULL);`);
        if (!this.rows('PRAGMA table_info(sessions)').some(row => row.name === 'overviewDelivered'))
            this.db.exec('ALTER TABLE sessions ADD COLUMN overviewDelivered INTEGER NOT NULL DEFAULT 0');
        if (!this.rows('PRAGMA table_info(sessions)').some(row => row.name === 'title'))
            this.db.exec('ALTER TABLE sessions ADD COLUMN title TEXT');
        if (!this.rows('PRAGMA table_info(sessions)').some(row => row.name === 'titleRevision'))
            this.db.exec('ALTER TABLE sessions ADD COLUMN titleRevision INTEGER');
        this.resetLegacyTraces();
        // Retire the manual-upload label without changing snapshots, receipts or upload eligibility.
        this.db.exec("UPDATE batches SET status='local_only' WHERE status='manual'");
        // Existing rows have no first-insert provenance. A later live delivery does not prove live capture.
        if (!this.rows('PRAGMA table_info(traces)').some(column => column.name === 'isLive'))
            this.db.exec('ALTER TABLE traces ADD COLUMN isLive INTEGER NOT NULL DEFAULT 0');
        this.db.exec(`DROP INDEX IF EXISTS live_trace_age;
            CREATE INDEX IF NOT EXISTS trace_age ON traces(coalesce(julianday(createdAt),0));
            CREATE INDEX IF NOT EXISTS recall_age ON recalls(coalesce(julianday(createdAt),0));
            CREATE TABLE IF NOT EXISTS expired_trace_sources(agentType TEXT NOT NULL,nativeSessionId TEXT NOT NULL,sourceHash TEXT NOT NULL,
                PRIMARY KEY(agentType,nativeSessionId,sourceHash)) WITHOUT ROWID`);
        this.db.function('trace_expiry', createdAt => shiftCalendarMonths(new Date(String(createdAt)), historyRetentionMonths).getTime());
        sanitizeStoredContent(this.db);
        // Reuse the pages just read by sanitization when indexing an existing database.
        this.db.exec('CREATE INDEX IF NOT EXISTS trace_session_created ON traces(sessionId,createdAt)');
        this.migrateSpaceBindings(path);
        this.memory = new MemoryScopes(this, path);
        this.codex = new CodexStorage(this, path);
        this.cloudDiagnostics = new CloudDiagnostics(this.db, path);
        this.creation = new CreateContexts(this, path);
        this.migrateConnections(path);
        // The unbound placeholder is consumed in the same transaction as the next binding.
        this.db.exec('SAVEPOINT capture_schema');
        try {
            for (const [table, fields] of Object.entries({
                bindings: ['detachedFrom','triggerSession','triggerTurn','triggerAt'],
                traces: ['receivedAt'],
                local_turn_state: ['promptAt','captureStatus','contentHash','revision INTEGER DEFAULT 0','gapReason']
            })) {
                const columns = new Set(this.rows('PRAGMA table_info('+table+')').map(row=>row.name));
                for (const field of fields) if (!columns.has(field.split(' ')[0]))
                    this.db.exec('ALTER TABLE '+table+' ADD COLUMN '+field+(field.includes(' ')?'':' TEXT'));
            }
            if (this.row("SELECT 1 FROM sqlite_master WHERE name='detached_scopes'")) this.db.exec(`
                UPDATE bindings SET detachedFrom=(SELECT spaceId FROM detached_scopes WHERE scopeId=objectId) WHERE spaceId IS NULL;
                DROP TABLE detached_scopes`);
            if (this.row("SELECT 1 FROM sqlite_master WHERE name='prompt_receipts'")) this.db.exec(`
                INSERT INTO local_turn_state(conversationId,promptAt) SELECT conversationId,receivedAt FROM prompt_receipts WHERE 1
                ON CONFLICT(conversationId) DO UPDATE SET promptAt=excluded.promptAt;
                DROP TABLE prompt_receipts`);
            this.db.exec(`DROP TABLE IF EXISTS create_turn_exclusions;
                CREATE INDEX IF NOT EXISTS capture_gaps ON local_turn_state(conversationId) WHERE captureStatus='incomplete';
                CREATE TABLE IF NOT EXISTS native_checkpoints(agentType TEXT,source TEXT,revision TEXT NOT NULL,
                PRIMARY KEY(agentType,source)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS pending_fragments(sessionId TEXT REFERENCES sessions(id) ON DELETE CASCADE,
                sourceId TEXT,receivedAt TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(sessionId,sourceId));
                RELEASE capture_schema`);
        } catch(error) { this.db.exec('ROLLBACK TO capture_schema; RELEASE capture_schema'); throw error; }
        const metadata = this.rows('PRAGMA table_info(space_names)');
        for (const [column, type] of Object.entries({accessStatus:"TEXT NOT NULL DEFAULT 'unknown'", checkedAt:'INTEGER', deniedAt:'INTEGER', lastErrorCode:'TEXT'}))
            if (!metadata.some(item => item.name === column)) this.db.exec(`ALTER TABLE space_names ADD COLUMN ${column} ${type}`);
        if (!this.rows('PRAGMA table_info(project_agents)').some(item => item.name === 'revokedConnection'))
            this.db.exec('ALTER TABLE project_agents ADD COLUMN revokedConnection TEXT');
        if (!this.rows('PRAGMA table_info(create_hosts)').some(item => item.name === 'accessRevoked')) {
            this.db.exec(`ALTER TABLE create_hosts ADD COLUMN accessRevoked INTEGER NOT NULL DEFAULT 0;
                UPDATE create_hosts SET accessRevoked=1 WHERE EXISTS (
                    SELECT 1 FROM project_agents a JOIN projects p ON p.id=a.projectId
                    JOIN auto_space_attempts t ON t.scopeId=a.id AND t.connectionId=a.revokedConnection
                    WHERE a.agentType=create_hosts.agentType AND p.root=create_hosts.cwd
                        AND t.nativeSessionId=create_hosts.nativeSessionId)`);
        }
        if (!this.row("SELECT 1 FROM sqlite_master WHERE name='project_overviews'")) {
            if (path !== ':memory:' && this.row('SELECT 1 FROM bindings LIMIT 1')) {
                const backup = `${path}.before-project-overviews-${Date.now()}.sqlite`;
                this.db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600);
            }
            this.db.exec('CREATE TABLE project_overviews(scopeId TEXT NOT NULL,connectionId TEXT NOT NULL,spaceId TEXT NOT NULL,content TEXT,fetchedAt TEXT,PRIMARY KEY(scopeId,connectionId,spaceId))');
        } else if (this.rows('PRAGMA table_info(project_overviews)').some(column => column.name === 'data')) {
            this.migrateOverviewContent(path);
        }
        this.ids.migrate(path);
        this.lastBoundAt = Date.parse(String(this.row('SELECT max(boundAt) AS boundAt FROM bindings')?.boundAt)) || 0;
    }
    private migrateOverviewContent(path: string) {
        if (path !== ':memory:' && this.row('SELECT 1 FROM project_overviews LIMIT 1')) {
            const backup = `${path}.before-overview-content-${Date.now()}.sqlite`;
            this.db.prepare('VACUUM INTO ?').run(backup);
            chmodSync(backup, 0o600);
        }
        this.db.exec('BEGIN IMMEDIATE');
        try {
            this.db.exec('ALTER TABLE project_overviews RENAME COLUMN data TO content');
            const read = this.db.prepare('SELECT content FROM project_overviews WHERE rowid=?');
            const save = this.db.prepare('UPDATE project_overviews SET content=? WHERE rowid=?');
            // Hold only row IDs in memory; a legacy response can be large.
            for (const { rowid } of this.rows('SELECT rowid FROM project_overviews WHERE content IS NOT NULL')) {
                const id = Number(rowid);
                const data = JSON.parse(String(read.get(id)!.content));
                if (!Array.isArray(data?.topic_detail_list)) throw new Error('旧项目概览缺少主题列表');
                save.run(topicContent(data.topic_detail_list), id);
            }
            this.db.exec('COMMIT');
        } catch (error) {
            this.db.exec('ROLLBACK');
            this.db.close();
            throw error;
        }
    }
    connectionId(baseUrl = this.config?.value.baseUrl ?? ''): string {
        if (this.config && this.config.value.baseUrl === baseUrl) return connectionIdentity(this.config.value);
        return internalId('connection', JSON.stringify(['engineering', baseUrl.replace(/\/+$/, ''), '']));
    }
    matchesConnection(connectionId: string): boolean {
        return !this.config || internalId('connection', connectionId) === this.connectionId();
    }
    private migrateConnections(path: string) {
        if (this.rows('PRAGMA table_info(bindings)').some(column => column.name === 'connectionId')) {
            // Legacy identities contain no credential evidence. Preserve their ownership and require explicit rebinding.
            const backup = `${path}.before-credential-connections.sqlite`;
            if (this.config && path !== ':memory:' && !existsSync(backup)
                && this.row(`SELECT 1 FROM bindings WHERE CASE WHEN json_valid(connectionId) THEN json_array_length(connectionId) END=3
                    UNION ALL SELECT 1 FROM batches WHERE CASE WHEN json_valid(connectionId) THEN json_array_length(connectionId) END=3 LIMIT 1`)) {
                this.db.prepare('VACUUM INTO ?').run(backup);
                chmodSync(backup, 0o600);
            }
            return;
        }
        if (path !== ':memory:' && (this.row('SELECT 1 FROM bindings LIMIT 1') || this.row('SELECT 1 FROM space_domains LIMIT 1'))) {
            const backup = `${path}.before-cloud-connections-${Date.now()}.sqlite`;
            this.db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600);
        }
        this.db.exec('BEGIN');
        try {
            this.db.exec("ALTER TABLE bindings ADD COLUMN connectionId TEXT NOT NULL DEFAULT ''; ALTER TABLE batches ADD COLUMN connectionId TEXT NOT NULL DEFAULT ''; CREATE TABLE space_domains_connection(baseUrl TEXT NOT NULL,connectionId TEXT NOT NULL,spaceId TEXT NOT NULL,domains TEXT NOT NULL,PRIMARY KEY(connectionId,spaceId)); CREATE TABLE create_space_boundaries_connection(scopeId TEXT NOT NULL,spaceId TEXT NOT NULL,baseUrl TEXT NOT NULL,connectionId TEXT NOT NULL,startedAfter TEXT NOT NULL,PRIMARY KEY(scopeId,spaceId,connectionId))");
            const legacy = (baseUrl: unknown) => JSON.stringify(['engineering', String(baseUrl).replace(/\/+$/, ''), '']);
            for (const row of this.rows('SELECT DISTINCT baseUrl FROM bindings')) this.db.prepare('UPDATE bindings SET connectionId=? WHERE baseUrl=?').run(legacy(row.baseUrl), String(row.baseUrl));
            for (const row of this.rows('SELECT * FROM space_domains')) this.db.prepare('INSERT INTO space_domains_connection VALUES(?,?,?,?)').run(String(row.baseUrl), legacy(row.baseUrl), String(row.spaceId), String(row.domains));
            for (const row of this.rows('SELECT * FROM create_space_boundaries')) this.db.prepare('INSERT INTO create_space_boundaries_connection VALUES(?,?,?,?,?)').run(String(row.scopeId), String(row.spaceId), String(row.baseUrl), legacy(row.baseUrl), String(row.startedAfter));
            this.db.exec("UPDATE batches SET connectionId=COALESCE((SELECT connectionId FROM bindings WHERE bindings.objectId=batches.objectId LIMIT 1),''); CREATE TRIGGER batch_connection AFTER INSERT ON batches WHEN NEW.connectionId='' BEGIN UPDATE batches SET connectionId=COALESCE((SELECT connectionId FROM bindings WHERE bindings.objectId=NEW.objectId LIMIT 1),'') WHERE id=NEW.id; END");
            this.db.exec('DROP TABLE space_domains; ALTER TABLE space_domains_connection RENAME TO space_domains; DROP TABLE create_space_boundaries; ALTER TABLE create_space_boundaries_connection RENAME TO create_space_boundaries; COMMIT');
        } catch (error) { this.db.exec('ROLLBACK'); throw error; }
    }
    private migrateSpaceBindings(path: string) {
        const legacyBindings = !this.rows('PRAGMA table_info(bindings)').some(column => column.name === 'spaceId' && Number(column.pk) === 2);
        const legacyBatches = this.rows('PRAGMA table_info(batches)').some(column => column.name === 'spaceId');
        if ((legacyBindings || legacyBatches) && path !== ':memory:' && (this.row('SELECT objectId FROM bindings LIMIT 1') || this.row('SELECT id FROM batches LIMIT 1'))) {
            const backup = `${path}.before-multi-space-${Date.now()}.sqlite`;
            this.db.prepare('VACUUM INTO ?').run(backup);
            chmodSync(backup, 0o600);
        }
        this.db.exec('BEGIN');
        try {
            if (legacyBindings) {
                this.db.exec(`CREATE TABLE bindings_multi(objectId TEXT NOT NULL,spaceId TEXT,baseUrl TEXT NOT NULL,name TEXT NOT NULL,status TEXT NOT NULL,PRIMARY KEY(objectId,spaceId));
INSERT INTO bindings_multi SELECT objectId,spaceId,baseUrl,'',status FROM bindings;
DROP TABLE bindings;
ALTER TABLE bindings_multi RENAME TO bindings;`);
            }
            if (legacyBatches) {
                this.db.exec(`ALTER TABLE batches RENAME COLUMN spaceId TO spaceIds;
UPDATE batches SET spaceIds=CASE WHEN spaceIds IS NULL THEN NULL ELSE json_array(spaceIds) END;`);
            }
            this.db.exec(`CREATE UNIQUE INDEX IF NOT EXISTS bindings_empty ON bindings(objectId) WHERE spaceId IS NULL;
CREATE TABLE IF NOT EXISTS project_agents(projectId TEXT NOT NULL REFERENCES projects(id),agentType TEXT NOT NULL,PRIMARY KEY(projectId,agentType));
INSERT OR IGNORE INTO project_agents(projectId,agentType) SELECT t.projectId,s.agentType FROM sessions s JOIN tasks t ON t.id=s.taskId WHERE t.projectId IS NOT NULL;`);
            this.db.exec('COMMIT');
        } catch (error) { this.db.exec('ROLLBACK'); throw error; }
    }
    private resetLegacyTraces() {
        if (Number(this.row('PRAGMA user_version')?.user_version) >= 5) return;
        this.db.exec('BEGIN IMMEDIATE');
        try {
            if (Number(this.row('PRAGMA user_version')?.user_version) < 5) {
                const tables = new Set(this.rows("SELECT name FROM sqlite_master WHERE type='table'").map(row => row.name));
                // Discard snapshots and their references together before any later schema migration can back them up.
                for (const table of ['auto_history_sessions', 'auto_history_jobs', 'batch_deliveries', 'batch_traces',
                    'codex_receipts', 'claude_receipts', 'copilot_receipts', 'cursor_receipts', 'codex_sources',
                    'codex_event_sources', 'codex_execution_sources', 'codex_source_meta', 'codex_execution_map',
                    'codex_context_reservations', 'codex_rounds']) {
                    if (tables.has(table)) this.db.exec(`DELETE FROM ${table}`);
                }
                this.db.exec('DROP TABLE IF EXISTS codex_event_meta; DELETE FROM traces; DELETE FROM batches; UPDATE sessions SET currentTurnId=NULL; DELETE FROM turns');
                // Background transcript readers resume with the same bindings, at the new capture boundary.
                if (tables.has('agent_capture_periods')) this.db.prepare('UPDATE agent_capture_periods SET startedAt=max(startedAt,?) WHERE endedAt IS NULL').run(now());
                if (tables.has('capture_windows')) this.db.prepare('UPDATE capture_windows SET startedAt=max(startedAt,?) WHERE endedAt IS NULL').run(now());
                if (!this.rows('PRAGMA table_info(turns)').some(row => row.name === 'completedAt'))
                    this.db.exec('ALTER TABLE turns ADD COLUMN completedAt TEXT');
                if (!this.rows('PRAGMA table_info(batches)').some(row => row.name === 'conversationId'))
                    this.db.exec('ALTER TABLE batches ADD COLUMN conversationId TEXT');
                this.db.exec('CREATE UNIQUE INDEX IF NOT EXISTS batches_turn ON batches(conversationId) WHERE conversationId IS NOT NULL; PRAGMA user_version=5');
            }
            this.db.exec('COMMIT');
        } catch (error) { this.db.exec('ROLLBACK'); throw error; }
    }
    isExpiredSource(agentType: string, nativeSessionId: string, sourceId: string): boolean {
        return !!this.row('SELECT 1 FROM expired_trace_sources WHERE agentType=? AND nativeSessionId=? AND sourceHash=?',
            agentType, nativeSessionId, createHash('sha256').update(sourceId).digest('hex'));
    }
    isExpiredRecord(agentType: string, nativeSessionId: string, record: TraceInput): boolean {
        return this.isExpiredSource(agentType, nativeSessionId, record.sourceId);
    }
    // Bound each sweep, including upgrades with a backlog of detached source aliases.
    private sourceCursor = 0;
    private batchCursor = 0;
    private pruneSourceKeys(keys: unknown[]) {
        if (!keys.length) return;
        this.db.prepare(`DELETE FROM internal_id_values AS a WHERE kind='source' AND key IN (SELECT value FROM json_each(?))
            AND NOT EXISTS(SELECT 1 FROM traces WHERE sourceId=a.key)
            AND NOT EXISTS(SELECT 1 FROM codex_event_meta WHERE sourceId=a.key)
            AND NOT EXISTS(SELECT 1 FROM codex_event_sources WHERE sourceId=a.key)`).run(JSON.stringify(keys));
    }
    pruneMetadata() {
        const cutoff = shiftCalendarMonths(new Date(),-historyRetentionMonths).toISOString();
        const jobs = this.row("SELECT 1 FROM sqlite_master WHERE name='auto_history_jobs'");
        this.db.exec('BEGIN IMMEDIATE');
        try {
            const sources = this.rows("SELECT rowid,key,kind FROM internal_id_values WHERE rowid>? ORDER BY rowid LIMIT 500",this.sourceCursor);
            this.pruneSourceKeys(sources.filter(row=>row.kind==='source').map(row=>row.key));
            // Discard old terminal manifests through the existing cascade. Pending sends,
            // unresolved receipts and jobs that can resume on late acceptance stay intact.
            if (jobs) this.db.prepare(`DELETE FROM auto_history_jobs AS j WHERE phase IN ('cancelled','failed')
                AND cutoff<? AND NOT EXISTS(SELECT 1 FROM batch_deliveries d WHERE d.batchId=j.batchId
                    AND (d.acceptanceUnknown=1 OR d.status IN ('pending','sending','blocked','accepted')
                        OR (d.status='failed' AND nullif(trim(d.taskId),'') IS NOT NULL)))`).run(cutoff);
            const batches = this.rows('SELECT rowid,id FROM batches WHERE rowid>? ORDER BY rowid LIMIT 500',this.batchCursor);
            const page = JSON.stringify(batches.map(row=>row.id));
            // Failed/cancelled snapshots no longer reserve any range after a definitive rejection.
            this.db.prepare(`DELETE FROM history_receipts AS r WHERE batchId IN (SELECT value FROM json_each(?))
                AND NOT EXISTS(SELECT 1 FROM batch_deliveries d WHERE d.batchId=r.batchId
                    AND (d.acceptanceUnknown=1 OR nullif(trim(d.taskId),'') IS NOT NULL OR d.status NOT IN ('failed','cancelled','expired','skipped')))`).run(page);
            // A paused job may resume with an older, frozen window. Keep all its matching receipts.
            const window = jobs ? `min(?,coalesce((SELECT min(j.windowStart) FROM auto_history_jobs j
                WHERE j.scopeId=b.objectId AND j.phase IN ('scan','upload','failed')
                AND EXISTS(SELECT 1 FROM batch_deliveries d WHERE d.batchId=b.id AND d.spaceId=j.spaceId)),?))` : '?';
            const old = this.rows(`SELECT b.id FROM batches b WHERE b.id IN (SELECT value FROM json_each(?))
                AND octet_length(b.messages)=2 AND b.messages='[]'
                AND b.status NOT IN ('pending','sending','deferred','blocked')
                AND NOT EXISTS(SELECT 1 FROM batch_deliveries d WHERE d.batchId=b.id AND
                    (d.acceptanceUnknown=1 OR d.status IN ('pending','sending','blocked','deferred','accepted')))
                AND NOT EXISTS(SELECT 1 FROM batch_traces WHERE batchId=b.id)
                AND NOT EXISTS(SELECT 1 FROM traces WHERE conversationId=b.conversationId)
                ${jobs ? "AND NOT EXISTS(SELECT 1 FROM auto_history_jobs WHERE batchId=b.id)" : ""}
                AND julianday(coalesce((SELECT max(u.completedAt) FROM history_receipts r JOIN turns u ON u.id=r.turnId WHERE r.batchId=b.id),
                    (SELECT completedAt FROM turns WHERE id=b.conversationId),b.createdAt)) < julianday(${window})`,
                page,cutoff,...(jobs ? [cutoff] : []));
            if (old.length) {
                const ids = JSON.stringify(old.map(row=>row.id));
                this.db.prepare('DELETE FROM batch_deliveries WHERE batchId IN (SELECT value FROM json_each(?))').run(ids);
                this.db.prepare('DELETE FROM batches WHERE id IN (SELECT value FROM json_each(?))').run(ids);
            }
            this.db.exec('COMMIT');
            this.sourceCursor = sources.length===500 ? Number(sources.at(-1)!.rowid) : 0;
            this.batchCursor = batches.length===500 ? Number(batches.at(-1)!.rowid) : 0;
        } catch (error) { this.db.exec('ROLLBACK'); throw error; }
    }
    // Invalidate concurrent Codex reads only after the service commits an eviction.
    codexExpiryRevision = 0;
    private traceEvictionIds(today: Date, pressure?: TrimBudget) {
        const boundary = new Date(today);
        boundary.setDate(boundary.getDate() - traceRetentionDays);
        boundary.setHours(0, 0, 0, 0);
        const age = 'coalesce(julianday(t.createdAt),0)';
        const candidate = pressure ? 't.id<=?' : `${age}<julianday(?)`;
        const threshold = pressure?.maxId ?? boundary.toISOString();
        // The age index keeps an ordinary maintenance pass cheap when no rows are old enough.
        // Turn IDs are strings. A legacy trace without a turn keeps its own integer ID.
        const oldest = this.db.prepare(`SELECT DISTINCT coalesce(t.conversationId,t.id) AS key FROM traces t
            WHERE ${candidate} ORDER BY ${age},t.id`);
        // Every member must qualify, including late arrivals and protected uploads.
        const eligible = pressure ? `${candidate}
            AND NOT EXISTS(SELECT 1 FROM turns u WHERE u.id=t.conversationId AND u.completedAt IS NULL AND t.isLive=1)
            AND NOT EXISTS(SELECT 1 FROM batches b WHERE b.id=t.batchId AND b.status IN ('pending','sending','deferred','blocked'))
            AND NOT EXISTS(SELECT 1 FROM batch_traces bt JOIN batch_deliveries d ON d.batchId=bt.batchId
                WHERE bt.traceId=t.id AND (d.status IN ('pending','sending','blocked') OR d.acceptanceUnknown=1))` : candidate;
        const members = `SELECT t.id, (${eligible}) AS eligible,
            ${pressure ? 'octet_length(t.raw)+octet_length(t.message)' : '0'} AS bytes FROM traces t`;
        const turn = this.db.prepare(`${members} WHERE t.conversationId=?`);
        const orphan = this.db.prepare(`${members} WHERE t.id=?`);
        const ids: number[] = [];
        const limit = pressure?.limit ?? 100;
        let remaining = pressure ? Math.min(pressure.bytes, 16 * 1024 ** 2) : Infinity;
        for (const {key} of oldest.iterate(threshold)) {
            const group = (typeof key === 'string' ? turn : orphan).all(threshold, key);
            if (group.some(member => !member.eligible)) continue;
            // Bound work between turns. A single large turn must still make progress.
            if (ids.length && ids.length + group.length > limit) break;
            for (const member of group) {
                ids.push(Number(member.id));
                remaining -= Number(member.bytes);
            }
            if (ids.length >= limit || remaining <= 0) break;
        }
        return ids;
    }
    expireLiveTraces(deliveries: Deliveries, pressure?: TrimBudget): number {
        const instant = new Date();
        // Tomorrow shifted back gives the indexed scan a safe upper bound even at a short month's end.
        const ceiling = new Date(instant);
        ceiling.setHours(24, 0, 0, 0);
        ceiling.setMonth(ceiling.getMonth() - historyRetentionMonths);
        this.db.exec('BEGIN IMMEDIATE');
        try {
            if (!pressure) {
                const cutoff = instant.getTime() - retentionMs;
                this.db.prepare('DELETE FROM pending_fragments WHERE receivedAt<?').run(new Date(cutoff).toISOString());
                this.db.prepare('DELETE FROM history_downloads WHERE createdAt<? AND trace_expiry(createdAt)<?').run(ceiling.toISOString(), instant.getTime());
                this.db.prepare('DELETE FROM recalls WHERE coalesce(julianday(createdAt),0)<=julianday(?)').run(new Date(cutoff).toISOString());
                deliveries.expireHistoryBodies(cutoff);
            }
            const ids = this.traceEvictionIds(instant, pressure);
            const expired = ids.length ? this.rows(`SELECT t.id,t.sourceId,t.sourceId AS storedKey,m.sourceId AS eventKey,
                coalesce(s.agentType,'codex-cli') AS agentType,
                coalesce(m.originSessionId,s.nativeSessionId) AS nativeSessionId
                FROM traces t LEFT JOIN sessions s ON s.id=t.sessionId LEFT JOIN codex_event_meta m ON m.traceId=t.id
                WHERE t.id IN (SELECT value FROM json_each(?))`, JSON.stringify(ids)) : [];
            if (expired.length) {
                const remember = this.db.prepare('INSERT OR IGNORE INTO expired_trace_sources VALUES(?,?,?)');
                for (const row of expired) {
                    if (!row.nativeSessionId) continue;
                    remember.run(String(row.agentType), String(row.nativeSessionId), createHash('sha256').update(String(row.sourceId)).digest('hex'));
                }
                deliveries.expireTraces(ids);
                this.codex.expireTraces(ids);
                this.db.prepare('DELETE FROM traces WHERE id IN (SELECT value FROM json_each(?))').run(JSON.stringify(ids));
                this.pruneSourceKeys(expired.flatMap(row=>[row.storedKey,row.eventKey]).filter(Boolean));
            }
            this.db.exec('COMMIT');
            if (expired.some(row=>row.agentType==='codex-cli')) this.codexExpiryRevision++;
            return ids.length;
        } catch (error) { this.db.exec('ROLLBACK'); throw error; }
    }
    close() { this.db.close(); }
    sourceKey(value: string) { return this.ids.remember('source', value); }
    nativeSourceId(value: string) { return this.ids.original('source', value); }
    /** Adapters reconcile native values; SQLite stores their bounded lookup keys. */
    rows(sql: string, ...args: (string | number | null)[]): Row[] {
        return (this.db.prepare(sql).all(...args) as Row[]).map(row => this.ids.nativeRow(row));
    }
    row(sql: string, ...args: (string | number | null)[]): Row | undefined {
        const row = this.db.prepare(sql).get(...args) as Row | undefined;
        return row && this.ids.nativeRow(row);
    }
    createProject(name: string, root: string) {
        if (!name.trim() || !root.trim())
            throw new Error('Project name and directory must not be empty');
        const project = { id: randomUUID(), name: name.trim(), root: resolve(root), createdAt: now() };
        this.db.prepare('INSERT INTO projects VALUES(?,?,?,?)').run(project.id, project.name, project.root, project.createdAt);
        return project;
    }
    projectForDirectory(root: string): Project | undefined {
        return this.row(`SELECT * FROM projects WHERE root=? AND id NOT LIKE 'codex-project:%' AND id NOT LIKE 'antigravity-project:%'
            AND id NOT LIKE ? ORDER BY createdAt,rowid LIMIT 1`, resolve(root), workbuddyScopePrefix + '%') as unknown as Project | undefined;
    }
    sidebarCatalog(agent: string) {
        if (agent === 'antigravity-app') return this.antigravityProjects;
        if (agent === 'codex-cli') return this.codexProjects;
        if (agent === 'workbuddy') return this.workbuddyProjects;
    }
    // undefined allows a directory scope; null means the native owner is unresolved.
    projectIdentity(agent: string, id?: string, parent?: string): CodexProject | null | undefined {
        if (agent === 'workbuddy' && id) return this.workbuddyProjects.session(parent ?? id);
        if (agent === 'antigravity-app') return (id && this.antigravityProjects.session(id)) || null;
        if (agent === 'codex-cli') return (id && this.codexProjectForSession(id, parent)) || null;
    }
    codexProjectForSession(nativeSessionId: string, parent?: string): CodexProject | undefined {
        const seen = new Set<string>();
        let id: string | undefined = parent ?? nativeSessionId;
        while (id && !seen.has(id)) {
            seen.add(id);
            const links = this.rows(`SELECT parentNativeSessionId AS parent FROM codex_source_meta
                WHERE nativeSessionId=? AND sourceKind='subagent' AND parentNativeSessionId IS NOT NULL
                UNION SELECT parentNativeSessionId FROM sessions WHERE agentType='codex-cli'
                    AND nativeSessionId=? AND parentNativeSessionId IS NOT NULL`, id, id);
            if (links.length > 1) return;
            if (!links.length) return this.codexProjects.session(id);
            id = String(links[0]!.parent);
        }
    }
    ensureCodexProject(native: CodexProject) { return this.ensureSidebarProject(native, 'codex-cli'); }
    ensureSidebarProject(native: CodexProject, agent: string): Project {
        const project = { id: sidebarKey(agent, native.id), name: native.name, root: native.root, createdAt: now() };
        this.db.prepare(`INSERT INTO projects VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,root=excluded.root
            WHERE projects.name<>excluded.name OR projects.root<>excluded.root`).run(project.id, project.name, project.root, project.createdAt);
        return project;
    }
    private assignSidebarSession(session: Session, native?: CodexProject, directory?: Project) {
        const projectId = native ? this.ensureSidebarProject(native, session.agentType).id : directory?.id ?? null;
        const scopeId = projectId ? this.memory.ensure(projectId, session.agentType) : session.taskId;
        if (scopeId === session.objectId) return;
        this.db.exec('SAVEPOINT codex_assignment');
        try {
            this.db.prepare('UPDATE tasks SET projectId=?,objectId=?,name=? WHERE id=?').run(projectId, scopeId, native?.name ?? directory?.name ?? (basename(session.cwd) || '独立任务'), session.taskId);
            this.db.prepare('UPDATE sessions SET objectId=?,overview=NULL,overviewDelivered=0 WHERE id=?').run(scopeId, session.id);
            this.db.exec('RELEASE codex_assignment');
        } catch (error) { this.db.exec('ROLLBACK TO codex_assignment; RELEASE codex_assignment'); throw error; }
    }
    syncSidebarAssignments() {
        const active = ['codex-cli','antigravity-app','workbuddy'].filter(agent=>this.sidebarCatalog(agent)?.available());
        if (!active.length) return;
        for (const row of this.rows("SELECT * FROM sessions WHERE agentType IN (SELECT value FROM json_each(?))", JSON.stringify(active))) {
            const session = row as unknown as Session;
            this.refreshSessionProject(session, this.projectIdentity(session.agentType, session.nativeSessionId, session.parentNativeSessionId ?? undefined));
        }
    }
    private refreshSessionProject(session: Session, native: CodexProject | null | undefined) {
        if (sidebarAgent(session.agentType)) {
            this.assignSidebarSession(session, native ?? undefined);
        } else if (session.agentType === 'workbuddy') {
            if (native) this.assignSidebarSession(session, native);
            else if (native === undefined) {
                const prior = this.row('SELECT projectId FROM tasks WHERE id=?', session.taskId);
                if (String(prior?.projectId).startsWith(workbuddyScopePrefix))
                    this.assignSidebarSession(session, undefined, this.projectForDirectory(session.cwd) ?? this.createProject(basename(session.cwd) || session.cwd, session.cwd));
            }
        }
    }
    bindProject(name: string, root: string, spaceId: string, baseUrl: string, agentType?: string, spaceName = '', nextTurnOnly = false, native?: CodexProject): Project & { scopeId: string } {
        if (!name.trim() || !spaceId.trim() || !agentType?.trim() || (!native && (sidebarAgent(agentType) || !isAbsolute(root))))
            throw new Error('Select an Agent and provide a project name, absolute directory, and Space ID');
        root = native ? native.root : resolve(root);
        spaceId = spaceId.trim();
        this.db.exec('SAVEPOINT bind_project');
        try {
            const project = native ? this.ensureSidebarProject(native, agentType) : this.projectForDirectory(root) ?? this.createProject(agentType === 'doubao-work' ? basename(root) || root : name, root);
            const scopeId = this.memory.ensure(project.id, agentType);
            if (agentType === 'doubao-work') {
                const association = this.db.prepare('UPDATE project_agents SET localName=COALESCE(localName, ?) WHERE id=? RETURNING localName').get(name.trim(), scopeId);
                project.name = String(association!.localName);
            }
            if (native) this.syncSidebarAssignments();
            const sessions = native ? [] : this.rows('SELECT * FROM sessions WHERE agentType=? AND cwd=? AND (parentNativeSessionId IS NULL OR objectId=?)', agentType, root, scopeId);
            this.memory.captureStart(agentType);
            this.bind(scopeId, spaceId, baseUrl, spaceName, nextTurnOnly);
            for (const session of sessions) {
                if (agentType === 'workbuddy' && this.projectIdentity(agentType, String(session.nativeSessionId),
                    typeof session.parentNativeSessionId === 'string' ? session.parentNativeSessionId : undefined) !== undefined) continue;
                // Preserve session/turn identities, raw traces, payloads and retry counters.
                this.db.prepare('UPDATE tasks SET projectId=?,objectId=? WHERE id=?').run(project.id, scopeId, String(session.taskId));
                this.db.prepare('UPDATE sessions SET objectId=?,overview=NULL,overviewDelivered=0 WHERE id=?').run(scopeId, String(session.id));
                this.db.prepare('UPDATE batches SET objectId=? WHERE sessionId=? AND uploaded=0 AND attempts=0').run(scopeId, String(session.id));
            }
            this.db.exec('RELEASE bind_project');
            return { ...project, scopeId };
        } catch (error) { this.db.exec('ROLLBACK TO bind_project; RELEASE bind_project'); throw error; }
    }
    private associateProject(projectId: string, agentType: string) {
        this.memory.ensure(projectId, agentType);
    }
    registerSession(event: Pick<AgentEvent, 'agentType' | 'nativeSessionId' | 'cwd' | 'parentNativeSessionId' | 'title' | 'titleRevision'>): Session {
        if (!event.agentType || !event.nativeSessionId || !event.cwd)
            throw new Error('Reliable session identity or working directory is missing');
        const known = this.row('SELECT * FROM sessions WHERE agentType=? AND nativeSessionId=?', event.agentType, event.nativeSessionId);
        const native = this.projectIdentity(event.agentType, event.nativeSessionId, event.parentNativeSessionId);
        if (known) {
            if (this.sidebarCatalog(event.agentType)?.available())
                this.refreshSessionProject(known as unknown as Session, native);
            const task = this.row('SELECT projectId FROM tasks WHERE id=?', String(known.taskId));
            if (task?.projectId) this.associateProject(String(task.projectId), event.agentType);
            this.setSessionTitle(String(known.id), event.title, event.titleRevision);
            return this.session(String(known.id))!;
        }
        const cwd = resolve(event.cwd);
        const parent = event.parentNativeSessionId ? this.row('SELECT * FROM sessions WHERE agentType=? AND nativeSessionId=?', event.agentType, event.parentNativeSessionId) as unknown as Session | undefined : undefined;
        const scope = native !== undefined ? undefined : (parent && this.memory.localSession(parent)) || (this.home || this.config ? this.memory.local(event.agentType, cwd) : undefined) || this.memory.resolve(event.agentType, cwd);
        const project = native !== undefined ? native && this.ensureSidebarProject(native, event.agentType)
            : scope ? this.row('SELECT * FROM projects WHERE id=?', scope.projectId) as unknown as Project : this.projectForDirectory(cwd);
        const taskId = randomUUID(), objectId = String(native && project ? this.memory.ensure(project.id, event.agentType) : scope?.id ?? project?.id ?? taskId), id = randomUUID(), createdAt = now();
        const ownTransaction = !this.db.isTransaction;
        if (ownTransaction) this.db.exec('BEGIN');
        try {
            this.db.prepare('INSERT INTO tasks VALUES(?,?,?,?,?)').run(taskId, project ? String(project.name) : basename(cwd) || '独立任务', project ? String(project.id) : null, objectId, createdAt);
            this.db.prepare('INSERT INTO sessions(id,agentType,nativeSessionId,cwd,taskId,objectId,currentTurnId,overview,parentNativeSessionId,createdAt,overviewDelivered) VALUES(?,?,?,?,?,?,?,?,?,?,?)').run(id, event.agentType, event.nativeSessionId, cwd, taskId, objectId, null, null, event.parentNativeSessionId ?? null, createdAt, this.hostContextDelivered(event.agentType, event.nativeSessionId) ? 1 : 0);
            if (project) this.associateProject(project.id, event.agentType);
            if (ownTransaction) this.db.exec('COMMIT');
        }
        catch (error) {
            if (ownTransaction) this.db.exec('ROLLBACK');
            throw error;
        }
        this.setSessionTitle(id, event.title, event.titleRevision);
        return this.session(id)!;
    }
    setSessionTitle(id: string, title: unknown, revision?: number) {
        if (typeof title !== 'string' || !title.trim()) return;
        if (revision !== undefined && (!Number.isSafeInteger(revision) || revision < 0)) return;
        this.db.prepare(`UPDATE sessions SET title=?,titleRevision=COALESCE(?,titleRevision)
            WHERE id=? AND (titleRevision IS NULL OR ? >= titleRevision)
            AND (title IS NOT ? OR titleRevision IS NOT COALESCE(?,titleRevision))`)
            .run(title.trim(), revision ?? null, id, revision ?? null, title.trim(), revision ?? null);
    }
    session(id: string) { return this.row('SELECT * FROM sessions WHERE id=?', id) as unknown as Session | undefined; }
    startTurn(sessionId: string, key: string, activate = true) {
        if (!key || !this.session(sessionId))
            throw new Error('A reliable user-turn boundary is required');
        const existing = this.row('SELECT * FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)', sessionId, key);
        if (existing)
            return existing as {
                id: string;
                sessionId: string;
                nativeKey: string;
                createdAt: string;
            };
        const turn = { id: randomUUID(), sessionId, nativeKey: key, createdAt: now() };
        const storedKey = this.ids.remember('turn', key);
        this.db.prepare('INSERT INTO turns(id,sessionId,nativeKey,createdAt) VALUES(?,?,?,?)').run(turn.id, sessionId, storedKey, turn.createdAt);
        if (activate)
            this.db.prepare('UPDATE sessions SET currentTurnId=? WHERE id=?').run(turn.id, sessionId);
        return turn;
    }
    validContext(sessionId: string, conversationId: string) {
        const session = this.session(sessionId);
        return !!conversationId && session?.currentTurnId === conversationId
            && !!this.row('SELECT id FROM turns WHERE id=? AND sessionId=? AND completedAt IS NULL', conversationId, sessionId);
    }
    applyCodexSnapshots(snapshots: CodexSnapshot[], options: { prepareUploads?: boolean; requireBinding?: boolean } = {}) { return this.codex.apply(snapshots, options); }
    prepareCodexUploads(requireBinding = false, rootIds?: string[]) { this.codex.prepareUploads(requireBinding, rootIds); this.onUploadQueued?.(); }
    reserveCodexContext(nativeSessionId: string, nativeTurnId: string, rootTurnId?: string, source?: Pick<CodexSnapshot, 'nativeSessionId' | 'cwd' | 'sourceKind'>) { return this.codex.reserveContext(nativeSessionId, nativeTurnId, rootTurnId, source); }
    contextForCodex(nativeSessionId: string, nativeTurnId?: string) { return this.codex.context(nativeSessionId, nativeTurnId); }
    spaceDomains(baseUrl: string, spaceId: string, connectionId = this.connectionId(baseUrl)): string[] | undefined {
        const row = this.row('SELECT domains FROM space_domains WHERE connectionId=? AND spaceId=?', connectionId, spaceId);
        return row ? JSON.parse(String(row.domains)) as string[] : undefined;
    }
    setSpaceDomains(baseUrl: string, spaceId: string, domains: string[], connectionId = this.connectionId(baseUrl)): void {
        this.db.prepare('INSERT INTO space_domains(baseUrl,connectionId,spaceId,domains) VALUES(?,?,?,?) ON CONFLICT(connectionId,spaceId) DO UPDATE SET domains=excluded.domains')
            .run(baseUrl, connectionId, spaceId, JSON.stringify(domains));
    }
    ensureProjectOverview(scopeId: string, spaceId: string): void {
        const binding = this.binding(scopeId);
        if (!binding?.spaceIds.includes(spaceId) || !this.matchesConnection(binding.connectionId)) return;
        this.db.prepare('INSERT OR IGNORE INTO project_overviews(scopeId,connectionId,spaceId) VALUES(?,?,?)')
            .run(scopeId, binding.connectionId, spaceId);
    }
    projectOverview(scopeId: string, spaceId: string): { content: string | null; fetchedAt: string | null } | undefined {
        const binding = this.binding(scopeId);
        if (!binding?.spaceIds.includes(spaceId) || !this.matchesConnection(binding.connectionId)) return undefined;
        const row = this.row('SELECT content,fetchedAt FROM project_overviews WHERE scopeId=? AND connectionId=? AND spaceId=?', scopeId, binding.connectionId, spaceId);
        return row ? { content: row.content === null ? null : String(row.content), fetchedAt: row.fetchedAt === null ? null : String(row.fetchedAt) } : undefined;
    }
    saveProjectOverview(scopeId: string, connectionId: string, spaceId: string, boundAt: string, content: string): boolean {
        if (!this.matchesConnection(connectionId)) return false;
        const result = this.db.prepare(`UPDATE project_overviews SET content=?,fetchedAt=? WHERE scopeId=? AND connectionId=? AND spaceId=?
AND EXISTS(SELECT 1 FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=? AND boundAt=?)`)
            .run(content, now(), scopeId, connectionId, spaceId, scopeId, connectionId, spaceId, boundAt);
        return !!result.changes;
    }
    projectOverviewContent(scopeId: string): string | null {
        const binding = this.binding(scopeId);
        if (!binding || !this.matchesConnection(binding.connectionId)) return null;
        const rows = this.rows(`SELECT o.content FROM bindings b JOIN project_overviews o
            ON o.scopeId=b.objectId AND o.connectionId=b.connectionId AND o.spaceId=b.spaceId
            WHERE b.objectId=? AND b.connectionId=? AND o.content IS NOT NULL ORDER BY b.rowid`, scopeId, binding.connectionId);
        return rows.length ? rows.map(row => String(row.content)).filter(Boolean).join('\n\n') : null;
    }
    binding(objectId: string): Binding | undefined {
        const rows = this.rows('SELECT * FROM bindings WHERE objectId=? ORDER BY rowid', objectId);
        if (!rows.length) return undefined;
        const spaceIds = rows.filter(row => row.spaceId !== null).map(row => String(row.spaceId));
        return { objectId, spaceIds, connectionId: String(rows[0]!.connectionId), baseUrl: String(rows[0]!.baseUrl), status: spaceIds.length ? 'bound' : rows[0]!.status === 'creating' ? 'creating' : 'unbound' };
    }
    spaces(objectId: string): { spaceId: string; name: string }[] {
        return this.rows('SELECT spaceId,name FROM bindings WHERE objectId=? AND spaceId IS NOT NULL ORDER BY rowid', objectId).map(row => ({ spaceId: String(row.spaceId), name: String(row.name) }));
    }
    cacheSpaceNames(names: ReadonlyMap<string, string>) {
        const connection = this.connectionId(), page = JSON.stringify(Object.fromEntries(names));
        // Only refresh IDs present in this response. Do not rebind or change upload boundaries.
        this.db.exec('SAVEPOINT cache_space_names');
        try {
            this.db.prepare(`INSERT INTO space_names(connectionId,spaceId,name)
                SELECT ?,key,value FROM json_each(?) WHERE true
                ON CONFLICT(connectionId,spaceId) DO UPDATE SET name=excluded.name WHERE name<>excluded.name`).run(connection, page);
            this.db.prepare(`UPDATE bindings AS b SET name=n.value FROM json_each(?) AS n
                WHERE b.connectionId=? AND b.spaceId=n.key AND b.name<>n.value`).run(page, connection);
            this.db.exec('RELEASE cache_space_names');
        } catch (error) { this.db.exec('ROLLBACK TO cache_space_names; RELEASE cache_space_names'); throw error; }
    }
    setSpaceName(objectId: string, spaceId: string, name: string) {
        this.db.prepare('UPDATE bindings SET name=? WHERE objectId=? AND spaceId=?').run(name, objectId, spaceId);
    }
    objectName(objectId: string) { return this.memory.get(objectId)?.name ?? String(this.row('SELECT name FROM projects WHERE id=? UNION ALL SELECT name FROM tasks WHERE id=?', objectId, objectId)?.name ?? '项目记忆'); }
    bind(objectId: string, spaceId: string, baseUrl: string, name = '', nextTurnOnly = false) {
        if (!spaceId.trim())
            throw new Error('Space ID must not be empty');
        if (!this.memory.get(objectId) && !this.row('SELECT id FROM projects WHERE id=? UNION ALL SELECT id FROM tasks WHERE id=?', objectId, objectId))
            throw new Error('Binding target not found');
        spaceId = spaceId.trim();
        if (this.suspendedSpaces.has(spaceId)) throw new Error('Space authorization is pending');
        if (this.row("SELECT 1 FROM space_names WHERE connectionId=? AND spaceId=? AND accessStatus='denied'", this.connectionId(baseUrl), spaceId))
            throw new Error('Space access has been revoked');
        const old = this.binding(objectId);
        if (old && (old.spaceIds.length || old.status !== 'unbound') && old.connectionId !== this.connectionId(baseUrl))
            throw new Error('A binding cannot switch cloud connections');
        if (old?.status === 'creating') throw new Error('Space creation is in progress. Try again shortly.');
        if (old?.spaceIds.includes(spaceId)) {
            if (name) this.setSpaceName(objectId, spaceId, name);
            this.ensureProjectOverview(objectId, spaceId);
            return old;
        }
        const own = !this.db.isTransaction;
        if (own) this.db.exec('BEGIN');
        try {
            if ((this.binding(objectId)?.spaceIds.length ?? 0) >= 20)
                throw new Error('A project cannot bind more than 20 Spaces');
            // A same-millisecond rebind must invalidate responses for the old binding.
            this.lastBoundAt = Math.max(Date.now(), this.lastBoundAt + 1);
            const boundAt = new Date(this.lastBoundAt).toISOString();
            this.db.prepare('DELETE FROM bindings WHERE objectId=? AND spaceId IS NULL').run(objectId);
            const connection = this.connectionId(baseUrl);
            if (!name) name = String(this.row('SELECT name FROM space_names WHERE connectionId=? AND spaceId=?', connection, spaceId)?.name ?? '');
            this.db.prepare('INSERT INTO bindings(objectId,spaceId,baseUrl,name,status,boundAt,connectionId) VALUES(?,?,?,?,?,?,?)').run(objectId, spaceId, baseUrl, name, 'bound', boundAt, connection);
            this.db.prepare('DELETE FROM auto_space_attempts WHERE scopeId=?').run(objectId);
            this.db.prepare('UPDATE project_agents SET revokedConnection=NULL WHERE id=?').run(objectId);
            this.memory.activate(objectId, boundAt);
            this.ensureProjectOverview(objectId, spaceId);
            if (nextTurnOnly) this.creation.markBinding(objectId, spaceId, baseUrl);
            this.db.prepare('UPDATE sessions SET overview=NULL,overviewDelivered=0 WHERE objectId=?').run(objectId);
            if (own) this.db.exec('COMMIT');
            return this.binding(objectId)!;
        } catch (error) { if (own) this.db.exec('ROLLBACK'); throw error; }
    }
    unbind(objectId: string, spaceId: string): Binding {
        const binding = this.binding(objectId);
        if (!binding) throw new Error('Space binding not found');
        if (binding.status === 'creating') throw new Error('Space creation is in progress. Try again shortly.');
        this.db.exec('SAVEPOINT unbind_space');
        try {
            const removed = this.db.prepare('DELETE FROM bindings WHERE objectId=? AND spaceId=?').run(objectId, spaceId.trim());
            if (removed.changes) this.db.prepare(`UPDATE batches SET spaceIds=(SELECT json_group_array(value) FROM json_each(spaceIds) WHERE value<>?)
                WHERE objectId=? AND status IN ('pending','deferred') AND attempts=0 AND spaceIds IS NOT NULL`).run(spaceId.trim(),objectId);
            if (removed.changes) this.db.prepare('DELETE FROM project_overviews WHERE scopeId=? AND connectionId=? AND spaceId=?').run(objectId, binding.connectionId, spaceId.trim());
            if (removed.changes && this.row("SELECT name FROM sqlite_master WHERE type='table' AND name='batch_deliveries'"))
                this.db.prepare("UPDATE batch_deliveries SET status='cancelled' WHERE spaceId=? AND baseUrl=? AND connectionId=? AND status IN ('pending','sending','blocked') AND batchId IN(SELECT id FROM batches WHERE objectId=?)")
                    .run(spaceId.trim(), binding.baseUrl, binding.connectionId, objectId);
            if (!this.binding(objectId)) {
                this.db.prepare('INSERT INTO bindings(objectId,spaceId,baseUrl,name,status,connectionId) VALUES(?,NULL,?,?,?,?)').run(objectId, binding.baseUrl, '', 'unbound', binding.connectionId);
                this.db.prepare('UPDATE bindings SET detachedFrom=? WHERE objectId=? AND spaceId IS NULL').run(spaceId.trim(),objectId);
                this.memory.deactivate(objectId, now());
            }
            if (removed.changes) this.db.prepare('UPDATE sessions SET overview=NULL WHERE objectId=?').run(objectId);
            this.db.exec('RELEASE unbind_space');
            return this.binding(objectId)!;
        } catch (error) { this.db.exec('ROLLBACK TO unbind_space; RELEASE unbind_space'); throw error; }
    }
    revokeSessions(scopeId: string, connection: string) {
        this.db.prepare('UPDATE project_agents SET revokedConnection=? WHERE id=?').run(connection, scopeId);
        // Some capture-only hosts have a session but no tool context yet.
        this.db.prepare(`INSERT OR IGNORE INTO create_hosts(agentType,nativeSessionId,cwd,parentNativeSessionId)
            SELECT agentType,nativeSessionId,cwd,parentNativeSessionId FROM sessions WHERE objectId=?`).run(scopeId);
        this.db.prepare(`UPDATE create_hosts SET accessRevoked=1 WHERE (agentType,cwd) IN (
            SELECT a.agentType,p.root FROM project_agents a JOIN projects p ON p.id=a.projectId WHERE a.id=? AND a.agentType NOT IN ('codex-cli','antigravity-app') AND p.id NOT LIKE ?)
            OR (agentType,nativeSessionId) IN (SELECT agentType,nativeSessionId FROM sessions WHERE objectId=?)`)
            .run(scopeId, workbuddyScopePrefix + '%', scopeId);
    }
    revokedSession(agentType: string, nativeSessionId: string) {
        return !!this.row('SELECT 1 FROM create_hosts WHERE agentType=? AND nativeSessionId=? AND accessRevoked=1',
            agentType, nativeSessionId);
    }
    revokedProject(agentType: string, cwd: string, nativeSessionId?: string) {
        const project = this.projectIdentity(agentType, nativeSessionId);
        if (project !== undefined) {
            return !!project && !!this.row('SELECT 1 FROM project_agents WHERE agentType=? AND projectId=? AND revokedConnection IS NOT NULL',
                agentType, sidebarKey(agentType, project.id));
        }
        return !!this.row(`SELECT 1 FROM project_agents a JOIN projects p ON p.id=a.projectId
            WHERE a.agentType=? AND p.root=? AND p.id NOT LIKE ? AND a.revokedConnection IS NOT NULL`, agentType, resolve(cwd), workbuddyScopePrefix + '%');
    }
    setCreating(objectId: string, baseUrl: string) {
        const binding = this.binding(objectId);
        if (binding?.spaceIds.length) throw new Error('A Space binding already exists');
        if (binding && binding.status !== 'unbound' && binding.connectionId !== this.connectionId(baseUrl)) throw new Error('A binding cannot switch cloud connections');
        if (binding) this.db.prepare("UPDATE bindings SET status='creating',baseUrl=?,connectionId=? WHERE objectId=? AND spaceId IS NULL").run(baseUrl, this.connectionId(baseUrl), objectId);
        else this.db.prepare("INSERT INTO bindings(objectId,spaceId,baseUrl,name,status,connectionId) VALUES(?,NULL,?,?,'creating',?)").run(objectId, baseUrl, '', this.connectionId(baseUrl));
    }
    hostContextDelivered(agentType: string, nativeSessionId: string): boolean {
        return this.row('SELECT * FROM create_hosts WHERE agentType=? AND nativeSessionId=?', agentType, nativeSessionId)?.overviewDelivered === 1;
    }
    markHostContextDelivered(agentType: string, nativeSessionId: string): void {
        if (!this.row('SELECT 1 FROM create_hosts WHERE agentType=? AND nativeSessionId=?', agentType, nativeSessionId)) return;
        this.db.prepare('UPDATE create_hosts SET overviewDelivered=1 WHERE agentType=? AND nativeSessionId=?').run(agentType, nativeSessionId);
        const session = this.row('SELECT id FROM sessions WHERE agentType=? AND nativeSessionId=?', agentType, nativeSessionId);
        if (session) this.markContextDelivered(String(session.id));
    }
    markContextDelivered(sessionId: string) {
        const session = this.session(sessionId);
        if (!session)
            throw new Error('Session not found');
        this.db.prepare('UPDATE sessions SET overviewDelivered=1 WHERE id=?').run(sessionId);
        this.db.prepare('UPDATE create_hosts SET overviewDelivered=1 WHERE agentType=? AND nativeSessionId=?').run(session.agentType, session.nativeSessionId);
        this.db.prepare("UPDATE recalls SET status='delivered-to-host' WHERE sessionId=? AND kind='initial' AND status='prepared'").run(sessionId);
    }
    admittedTraces(agentType: string, scopeId: string | undefined, records: TraceInput[]): TraceInput[] {
        const start = scopeId ? this.memory.captureStart(agentType) : undefined;
        if (scopeId && (!start || this.row('SELECT agentType FROM project_agents WHERE id=?',scopeId)?.agentType !== agentType)) return [];
        return records.flatMap(input => {
            const record = taskRecord(agentType, input);
            if (!record) return [];
            const time = isoTime(object(input.raw).createdAt) ?? isoTime(record.message.chat_time);
            return !start || !time || time >= start ? [record] : [];
        });
    }
    capture(sessionId: string, records: TraceInput[], replaceCursorHooks?: ReadonlySet<string>) {
        const session = this.session(sessionId);
        if (!session)
            throw new Error('Session not found');
        const scope = this.memory.get(session.objectId);
        if (scope && !this.memory.configured(session.agentType)) return 0;
        if (records.length) this.requireCaptureSpace();
        let added = 0, restored = false;
        const touched = new Set<string>();
        const own = !this.db.isTransaction;
        if (own) this.db.exec('BEGIN');
        try {
            if (session.agentType==='workbuddy') {
                const conflicts = this.workBuddyConflicts(sessionId,records);
                if (conflicts.size) {
                    this.diagnostic('WorkBuddy: conflicting request IDs in '+session.nativeSessionId);
                    records = records.filter(r=>!conflicts.has(r.nativeTurnId));
                }
            }
            records = this.filterBindings(sessionId, this.admittedTraces(session.agentType, scope?.id, records));
            for (const input of records) {
                const record = isTraceControl(input) ? input : stripImages(input);
                if (!record?.message || !isTraceControl(record) && !hasTaskContent(record.message)) continue;
                if (!record.sourceId)
                    throw new Error('Raw record lacks a stable source identifier');
                const receivedAt = input.receivedAt === null ? null : isoTime(input.receivedAt) ?? isoTime(object(input.raw).createdAt) ?? now();
                if (Object.hasOwn(object(record.raw), 'createdAt')) {
                    const { createdAt: _receipt, ...raw } = object(record.raw);
                    record.raw = raw;
                }
                if (this.isExpiredRecord(session.agentType, session.nativeSessionId, record)) continue;
                if (session.agentType === 'workbuddy' && this.mergeWorkBuddyTrace(session, record)) continue;
                if (Array.isArray(object(input.raw).bindCallIds)) record.raw = { ...object(record.raw), bindCallIds: object(input.raw).bindCallIds };
                const message = record.message;
                const existing = this.row('SELECT id FROM traces WHERE sessionId=? AND sourceId=source_key(?)', sessionId, record.sourceId);
                if (existing) {
                    if (this.restoreTrace(Number(existing.id), record)) { restored = true; continue; }
                    if (session.agentType === 'cursor-cli' && replaceCursorHooks?.has(record.sourceId)) {
                        const changed = this.db.prepare(`UPDATE traces SET message=?,raw=? WHERE sessionId=? AND sourceId=source_key(?) AND batchId IS NULL
                            AND conversationId=(SELECT id FROM turns WHERE sessionId=? AND nativeKey=turn_key(?) AND completedAt IS NULL)
                            AND NOT EXISTS(SELECT 1 FROM batch_traces WHERE traceId=traces.id)`)
                            .run(JSON.stringify(message), encodeTraceRaw(record.raw, record.message), sessionId, record.sourceId, sessionId, record.nativeTurnId!);
                        if (!changed.changes) throw new Error('The Cursor tool call already has a delivery; its frozen record cannot be modified');
                    }
                    continue;
                }
                const turn = record.nativeTurnId ? this.startTurn(sessionId, record.nativeTurnId, false).id : session.currentTurnId;
                const result = this.db.prepare('INSERT OR IGNORE INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,isLive,receivedAt) VALUES(?,?,?,?,?,?,?,?)').run(sessionId, turn ? String(turn) : null, this.sourceKey(record.sourceId), encodeTraceRaw(record.raw, record.message), JSON.stringify(message), now(), scope?.agentType === session.agentType ? 1 : 0,receivedAt);
                added += Number(result.changes);
                if (turn && result.changes) touched.add(String(turn));
            }
            for (const id of touched) {
                if (this.row('SELECT 1 FROM turns WHERE id=? AND completedAt IS NOT NULL',id))
                    this.updateCaptureState(session,id);
            }
            if (added || restored || records.some(record => isTraceControl(record) || Array.isArray(object(record.raw).bindCallIds))) this.refreshUnsentBatches(session.id);
            if (own) this.db.exec('COMMIT');
            if (added && this.onUploadQueued && this.row(`SELECT 1 FROM traces t JOIN turns u ON u.id=t.conversationId
                WHERE t.sessionId=? AND t.isLive=1 AND t.batchId IS NULL AND u.completedAt IS NOT NULL LIMIT 1`,sessionId))
                this.onUploadQueued();
        }
        catch (error) {
            if (own) this.db.exec('ROLLBACK');
            throw error;
        }
        return added;
    }
    /** Rehydrate only this session's matching turns, so a later result or restart
     * can use already-redacted call identities without a process-global cache. */
    private filterBindings(sessionId: string, records: TraceInput[]): TraceInput[] {
        const session = this.session(sessionId);
        if (!session) return records;
        const current = session.currentTurnId ? this.row('SELECT nativeKey FROM turns WHERE id=?', session.currentTurnId)?.nativeKey : undefined;
        const incoming = records.map(record => ({ ...record, nativeTurnId: record.nativeTurnId ?? (typeof current === 'string' ? current : undefined) }));
        const prior: TraceInput[] = [];
        const stored: Row[] = [];
        for (const key of new Set(incoming.map(record => record.nativeTurnId))) {
            if (!key) continue;
            for (const row of this.rows('SELECT t.id,t.sourceId,t.raw,t.message,COALESCE(b.attempts,0) AS attempts,COALESCE(b.uploaded,0) AS uploaded FROM traces t JOIN turns u ON u.id=t.conversationId LEFT JOIN batches b ON b.id=t.batchId WHERE t.sessionId=? AND u.nativeKey=turn_key(?) ORDER BY t.id', sessionId, key)) {
                prior.push({ sourceId: String(row.sourceId), nativeTurnId: key, ...readTrace(row) });
                stored.push(row);
            }
        }
        const filtered = filterBindRecords([...prior, ...incoming]);
        const indexedDeliveries = !!this.row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='batch_traces'");
        // A delayed call can identify a formerly unknown result. Repair only
        // unsent rows in this active capture; never rewrite an accepted audit.
        for (let index = 0; index < prior.length; index++) {
            const row = stored[index]!, clean = isTraceControl(filtered[index]!) ? filtered[index]! : stripImages(normalizeTaskTrace(session.agentType, filtered[index]!));
            if (clean && Array.isArray(object(filtered[index]!.raw).bindCallIds)) clean.raw = { ...object(clean.raw), bindCallIds: object(filtered[index]!.raw).bindCallIds };
            // Keep old partial-exclusion evidence until native replay restores the body.
            if (clean && Array.isArray(object(filtered[index]!.raw).skillCallIds)) clean.raw = { ...object(clean.raw), skillCallIds: object(filtered[index]!.raw).skillCallIds };
            if (row.attempts || row.uploaded || !clean?.message) continue;
            const message = JSON.stringify(clean.message), raw = encodeTraceRaw(clean.raw, clean.message);
            if (message === row.message && raw === row.raw) continue;
            if (indexedDeliveries && this.row('SELECT 1 FROM batch_traces bt JOIN batches b ON b.id=bt.batchId WHERE bt.traceId=? AND (b.attempts>0 OR b.uploaded=1) LIMIT 1', Number(row.id))) continue;
            this.db.prepare('UPDATE traces SET raw=?,message=? WHERE id=?').run(raw, message, Number(row.id));
        }
        return filtered.slice(prior.length);
    }
    /** Project a copy for upload; captured messages and Viewer details stay complete. */
    uploadTraces<T extends { message?: unknown; raw?: unknown }>(sessionId: string, records: T[]): T[] {
        const session = this.session(sessionId);
        const rows = filterUploadTraces(records.map(row => typeof row.raw === 'string'
            ? { ...row, ...readTrace(row) } : row), session?.agentType);
        return session ? projectHistoryDownloads(this.db, session, rows) : rows;
    }
    private recoverChatTime(traceId: number, stored: Record<string,unknown>, incoming: Message) {
        const {chat_time: time, ...body} = incoming;
        if (stored.chat_time != null || typeof time !== 'string' || !Number.isFinite(Date.parse(time))) return false;
        const {chat_time: _oldTime, ...oldBody} = stored;
        if (!isDeepStrictEqual(oldBody, body)) return false;
        this.db.prepare("UPDATE traces SET message=json_set(message,'$.chat_time',?) WHERE id=?").run(time,traceId);
        return true;
    }
    /** Reconcile newly available source evidence on the local trace only. */
    restoreTrace(traceId: number, record: TraceInput): boolean {
        const stored = this.row('SELECT raw,message FROM traces WHERE id=?', traceId);
        if (!stored || !record.message) return false;
        const raw = object(JSON.parse(String(stored.raw))), message = object(JSON.parse(String(stored.message)));
        const projectedCall = (value: unknown) => {
            const call = object(value), fn = object(call.function);
            if ((fn.name ?? call.name) !== 'skill') return false;
            const args = fn.arguments ?? call.input ?? call.arguments;
            try { return typeof object(typeof args === 'string' ? JSON.parse(args) : args).skill_name === 'string'; }
            catch { return false; }
        };
        const projectedResult = (value: unknown) => {
            const result = object(value);
            if (result.name !== 'skill') return false;
            try {
                const summary = object(JSON.parse(String(result.content)));
                return typeof summary.skill_name === 'string' && 'call_id' in summary && 'status' in summary;
            } catch { return false; }
        };
        const legacy = raw.type === 'memos-skill-read' || Array.isArray(raw.skillCallIds) && raw.skillCallIds.length > 0
            || Array.isArray(message.tool_calls) && message.tool_calls.some(projectedCall)
            || Array.isArray(message.content) && message.content.some(value => projectedCall(value) || projectedResult(value))
            || projectedResult(message);
        if (!legacy) return this.recoverChatTime(traceId,message,record.message);
        const encoded = JSON.stringify(record.message), metadata = encodeTraceRaw(record.raw, record.message);
        if (encoded === stored.message && metadata === stored.raw) return false;
        this.db.prepare('UPDATE traces SET raw=?,message=? WHERE id=?').run(metadata, encoded, traceId);
        return true;
    }
    /** A rewritten JSONL cannot reassign an already collected source to another request. */
    workBuddyConflicts(sessionId: string, records: TraceInput[]) {
        const pairs = records.filter(r=>r.nativeTurnId).map(r=>[r.sourceId,r.nativeTurnId]);
        const rows = this.rows(`SELECT DISTINCT json_extract(j.value,'$[1]') AS requestId FROM json_each(?) j
            JOIN traces t ON t.sessionId=? AND t.sourceId=source_key(json_extract(j.value,'$[0]'))
            JOIN turns u ON u.id=t.conversationId WHERE u.nativeKey<>turn_key(json_extract(j.value,'$[1]'))`,
            JSON.stringify(pairs),sessionId);
        return new Set(rows.map(r=>r.requestId));
    }
    /** Update a partial native snapshot without changing its trace or delivery identity. */
    mergeWorkBuddyTrace(session: Session, record: TraceInput): boolean {
        const raw = object(record.raw), message = record.message!;
        const existing = this.row('SELECT id,raw,message,batchId FROM traces WHERE sessionId=? AND sourceId=source_key(?)',
            session.id,record.sourceId);
        if (!existing) return false;
        const id = Number(existing.id), prior = object(JSON.parse(String(existing.raw)));
        const stored = JSON.parse(String(existing.message));
        if (this.recoverChatTime(id,stored,message)) this.refreshUnsentBatches(session.id);
        const completing = raw.status==='completed' && prior.status!=='completed'
            || raw.type==='function_call_result' && prior.status==='incomplete' && message.isError===true && !stored.isError;
        if (!completing && (!raw.workBuddyEnd || prior.workBuddyEnd===raw.workBuddyEnd)) return true;
        if (existing.batchId || this.row("SELECT 1 FROM sqlite_master WHERE name='batch_traces'") &&
            this.row('SELECT 1 FROM batch_traces WHERE traceId=?',id)) return true;
        this.db.prepare('UPDATE traces SET raw=?,message=? WHERE id=?').run(encodeTraceRaw(record.raw,message),JSON.stringify(message),id);
        return true;
    }
    /** Late native records can complete a frozen-but-never-sent whole-turn snapshot. */
    refreshUnsentBatches(sessionId: string) {
        const partitioned = this.row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='batch_deliveries'")
            ? ` OR status='local_only' AND EXISTS(
                SELECT 1 FROM batch_traces own JOIN batch_traces part ON part.traceId=own.traceId AND part.batchId<>own.batchId
                JOIN batch_deliveries d ON d.batchId=part.batchId AND d.kind='live' WHERE own.batchId=b.id)` : '';
        for (const batch of this.rows(`SELECT id,sessionId,conversationId FROM batches b
            WHERE sessionId=? AND conversationId IS NOT NULL AND attempts=0 AND uploaded=0
            AND (status IN ('pending','blocked')${partitioned})`, sessionId)) this.refreshWorkBuddyBatch(batch);
    }
    private refreshWorkBuddyBatch(batch: Row) {
        const traces = batch.conversationId ? this.turnTraces(String(batch.sessionId), String(batch.conversationId))
            : this.rows('SELECT t.* FROM traces t JOIN batch_traces bt ON bt.traceId=t.id WHERE bt.batchId=? ORDER BY t.id', String(batch.id)).map(row => ({ ...row, message: JSON.parse(String(row.message)) }));
        const messages = this.uploadTraces(String(batch.sessionId), traces).map(row => row.message);
        const previous = this.row('SELECT objectId,spaceIds FROM batches WHERE id=?', String(batch.id))!;
        const payload = JSON.stringify(messages);
        // Partial/history snapshots have their own original destination and subset of traces.
        // If the revised body cannot fit, retain the authorized snapshot and the corrected local trace.
        if (!batch.conversationId && this.admitsSnapshot && !this.admitsSnapshot(1, Buffer.byteLength(payload), String(batch.id))) return;
        const authorized: string[] | null = previous.spaceIds ? JSON.parse(String(previous.spaceIds)) : null;
        const snapshot = this.liveSnapshot(payload, String(previous.objectId), String(batch.id), batch.conversationId ? authorized : authorized ?? []);
        this.db.prepare('UPDATE batches SET messages=?,status=?,error=?,spaceIds=? WHERE id=? AND attempts=0 AND uploaded=0').run(snapshot.payload, snapshot.status, snapshot.error, snapshot.targets, String(batch.id));
        if (this.row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='batch_deliveries'"))
            this.db.prepare("UPDATE batch_deliveries SET status=?,error=? WHERE batchId=? AND attempts=0 AND status IN ('pending','blocked')").run(snapshot.status, snapshot.error, String(batch.id));
    }
    // A deferred turn is represented by its trace links and original targets only.
    // Standalone capture/repair stores have no delivery worker and retain their existing format.
    liveSnapshot(payload: string, objectId: string, batchId?: string, authorized?: string[] | null) {
        const targets = authorized ?? this.binding(objectId)?.spaceIds ?? [];
        const bytes = Buffer.byteLength(payload);
        if (targets.length && this.admitsSnapshot && !this.admitsSnapshot(targets.length, bytes, batchId)) {
            if (batchId) this.db.prepare("DELETE FROM batch_deliveries WHERE batchId=? AND kind='live' AND attempts=0 AND status IN ('pending','blocked')").run(batchId);
            return { payload: '[]', status: 'deferred', error: null, targets: JSON.stringify(targets) };
        }
        return { payload, status: 'pending', error: null, targets: targets.length ? JSON.stringify(targets) : null };
    }
    restoreDeferred(batch: Batch) {
        const round = this.row('SELECT captureStatus FROM codex_rounds WHERE conversationId=?', batch.conversationId);
        if (round && round.captureStatus !== 'complete') return;
        const records = round ? this.codex.orderedRoundRecords(batch.conversationId!) : this.turnTraces(batch.sessionId, batch.conversationId!);
        const payload = JSON.stringify(this.uploadTraces(batch.sessionId, records).map(row => row.message));
        const snapshot = this.liveSnapshot(payload, batch.objectId, batch.id, batch.spaceIds);
        if (snapshot.status === 'deferred') return false;
        this.db.prepare('UPDATE batches SET messages=?,status=?,error=? WHERE id=?').run(snapshot.payload, snapshot.status, snapshot.error, batch.id);
        return true;
    }
    finalizeTurn(sessionId: string, nativeKey?: string, completedAt?: string, outcome?: 'cancelled' | 'failed' | 'interrupted') {
        const session = this.session(sessionId);
        if (!session) throw new Error('Session not found');
        let turn = nativeKey
            ? this.row('SELECT * FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)', sessionId, nativeKey)
            : session.currentTurnId ? this.row('SELECT * FROM turns WHERE id=?', session.currentTurnId) : undefined;
        // Completed child transcripts can arrive without a prompt hook or native turn ID.
        if (!turn) {
            const first = this.row('SELECT id FROM traces WHERE sessionId=? AND conversationId IS NULL ORDER BY id LIMIT 1', sessionId);
            if (!first) return;
            turn = this.startTurn(sessionId, nativeKey ?? `completed-transcript:${first.id}`, false);
            this.db.prepare('UPDATE traces SET conversationId=? WHERE sessionId=? AND conversationId IS NULL').run(String(turn.id), sessionId);
        }
        if (turn.completedAt) {
            if (session.agentType === 'workbuddy' && this.row("SELECT 1 FROM local_turn_state WHERE conversationId=? AND captureStatus='incomplete'",String(turn.id)))
                this.updateCaptureState(session,String(turn.id));
            return;
        }
        const scope = this.memory.forSession(session);
        const destinations = scope && this.rows('SELECT spaceId,boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId IS NOT NULL',
            session.objectId,scope.connectionId);
        const id = String(turn.id);
        this.db.exec('SAVEPOINT complete_local_turn');
        try {
            this.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(completedAt ?? now(), id);
            this.db.prepare(`INSERT INTO local_turn_state(conversationId,outcome,pendingTargets,connectionId) VALUES(?,?,?,?)
                ON CONFLICT(conversationId) DO UPDATE SET outcome=excluded.outcome,pendingTargets=excluded.pendingTargets,connectionId=excluded.connectionId`).run(id,outcome ?? null,
                destinations?.length ? JSON.stringify(destinations) : null,scope?.connectionId ?? null);
            this.updateCaptureState(session,id);
            this.db.exec('RELEASE complete_local_turn');
        } catch (error) {
            this.db.exec('ROLLBACK TO complete_local_turn; RELEASE complete_local_turn');
            throw error;
        }
        // An upload failure must not roll back captured records, including in adapter transactions.
        try { this.prepareTurnUpload(session, id); }
        catch (error) { this.diagnostic('Upload projection deferred: '+String(error)); }
        this.onUploadQueued?.();
    }

    updateCaptureState(session: Session, turnId: string) {
        const rows = this.turnTraces(session.id,turnId);
        const messages = rows.map(row=>row.message as Message);
        let gap: string | null = captureGap(messages,!!session.parentNativeSessionId);
        if (session.agentType === 'workbuddy' && rows.length) {
            const raw = readTrace(rows.at(-1)!).raw;
            if (['failed','cancelled','interrupted'].includes(String(raw.workBuddyEnd)))
                this.db.prepare('UPDATE local_turn_state SET outcome=? WHERE conversationId=?').run(String(raw.workBuddyEnd),turnId);
            if (raw.type) gap ??= workBuddyGap(messages,raw);
        }
        const digest = createHash('sha256').update(JSON.stringify(messages));
        // A late terminal marker can resolve the gap without changing the message body.
        if (session.agentType === 'workbuddy' && gap) digest.update(gap);
        const hash = digest.digest('hex');
        this.db.prepare(`UPDATE local_turn_state SET captureStatus=?,gapReason=?,contentHash=?,revision=revision+1
            WHERE conversationId=? AND contentHash IS NOT ?`).run(gap ? 'incomplete' : 'complete',gap,hash,turnId,hash);
    }

    private prepareTurnUpload(session: Session, turnId: string, targets?: string[]) {
        if (this.row("SELECT 1 FROM local_turn_state WHERE conversationId=? AND (captureStatus='incomplete' OR outcome IS NOT NULL)",turnId)) return;
        const sessionId = session.id;
        if (this.memory.get(session.objectId) && !this.memory.forSession(session)) return;
        if (this.batchForTurn(turnId)) return;
        const traces = this.uploadTraces(sessionId, this.turnTraces(sessionId, turnId));
        if (!traces.length) return;
        const snapshot = this.liveSnapshot(JSON.stringify(traces.map(trace => trace.message)), session.objectId, undefined, targets);
        const id = randomUUID();
        this.db.exec('SAVEPOINT prepare_live_turn');
        try {
            this.db.prepare('INSERT INTO batches(id,sessionId,objectId,conversationId,messages,status,error,createdAt,spaceIds) VALUES(?,?,?,?,?,?,?,?,?)')
                .run(id, sessionId, session.objectId, turnId, snapshot.payload, snapshot.status, snapshot.error, now(), snapshot.targets);
            this.db.prepare('UPDATE traces SET batchId=? WHERE sessionId=? AND conversationId=?').run(id, sessionId, turnId);
            this.db.prepare('UPDATE local_turn_state SET pendingTargets=NULL WHERE conversationId=?').run(turnId);
            this.db.exec('RELEASE prepare_live_turn');
        } catch (error) {
            this.db.exec('ROLLBACK TO prepare_live_turn; RELEASE prepare_live_turn');
            throw error;
        }
    }

    // Only an exact creation grant may wake a previously unbound local round.
    preparePendingUploads() {
        // Resume interrupted projections only for the exact original binding generation.
        for (const row of this.rows(`SELECT u.sessionId,l.* FROM local_turn_state l JOIN turns u ON u.id=l.conversationId
            WHERE pendingTargets IS NOT NULL AND outcome IS NULL AND captureStatus IS NOT 'incomplete' AND EXISTS(SELECT 1 FROM traces t WHERE t.conversationId=u.id)`)) {
            const session = this.session(String(row.sessionId));
            if (!session || !this.matchesConnection(String(row.connectionId))) continue;
            const targets = this.rows(`SELECT b.spaceId FROM bindings b JOIN json_each(?) j
                ON b.spaceId=json_extract(j.value,'$.spaceId') AND b.boundAt=json_extract(j.value,'$.boundAt')
                WHERE b.objectId=? AND b.connectionId=?`,String(row.pendingTargets),session.objectId,String(row.connectionId));
            if (targets.length) this.prepareTurnUpload(session,String(row.conversationId),targets.map(r=>String(r.spaceId)));
            else this.db.prepare('UPDATE local_turn_state SET pendingTargets=NULL WHERE conversationId=?').run(String(row.conversationId));
        }
        for (const row of this.rows(`SELECT s.id AS sessionId,u.id AS turnId,g.spaceId,r.rootTurnId FROM creation_upload_grants g
            JOIN bindings b ON b.objectId=g.scopeId AND b.spaceId=g.spaceId AND b.boundAt=g.boundAt AND b.connectionId=g.connectionId
            JOIN sessions s ON s.nativeSessionId=g.nativeSessionId AND s.objectId=g.scopeId
            JOIN turns u ON u.sessionId=s.id AND u.nativeKey=turn_key(g.nativeTurnId)
            LEFT JOIN codex_rounds r ON r.conversationId=u.id
            WHERE (u.completedAt IS NOT NULL OR r.captureStatus='complete')
            AND NOT EXISTS(SELECT 1 FROM batches WHERE conversationId=u.id)`)) {
            const owner = this.session(String(row.sessionId));
            if (!owner || !this.memory.forSession(owner)) continue;
            if (row.rootTurnId) this.prepareCodexUploads(true,[String(row.rootTurnId)]);
            else this.prepareTurnUpload(owner,String(row.turnId),[String(row.spaceId)]);
        }
    }
    private turnTraces(sessionId: string, conversationId: string) {
        const rows = this.rows('SELECT * FROM traces WHERE sessionId=? AND conversationId=? ORDER BY id', sessionId, conversationId);
        return orderTurnTraces(orderCaptured(rows.map(row => ({ ...row, message: JSON.parse(String(row.message)) }))));
    }
    private get batchOrder() {
        // Legacy migrations run before the Codex schema is initialized.
        return this.codex ? "COALESCE((SELECT r.startedAt FROM codex_rounds r WHERE r.conversationId=batches.conversationId),createdAt),(SELECT MIN(m.sourceOrdinal) FROM traces t JOIN codex_event_meta m ON m.traceId=t.id JOIN sessions s ON s.id=batches.sessionId WHERE t.conversationId=batches.conversationId AND m.originSessionId=s.nativeSessionId AND json_extract(t.message,'$.role')='user'),rowid" : 'createdAt,rowid';
    }
    private decodeBatch(row: Row): Batch {
        return { ...row, spaceIds: 'spaceIds' in row ? row.spaceIds === null ? null : JSON.parse(String(row.spaceIds)) : row.spaceId ? [String(row.spaceId)] : null, messages: JSON.parse(String(row.messages)), uploaded: !!row.uploaded } as Batch;
    }
    /** A trace without a batch link is durable work even if the service exits before fan-out. */
    *lateCandidates() {
        const ids = this.rows(`SELECT DISTINCT b.id FROM traces t JOIN batches b
            ON b.conversationId=t.conversationId AND b.sessionId=t.sessionId
            LEFT JOIN codex_rounds r ON r.conversationId=t.conversationId
            WHERE t.isLive=1 AND t.batchId IS NULL AND (b.attempts>0 OR b.uploaded=1)
              AND (r.captureStatus IS NULL OR r.captureStatus='complete')
              AND EXISTS(SELECT 1 FROM batch_deliveries d WHERE d.batchId=b.id AND d.kind='live')`);
        for (const {id} of ids) yield this.batch(String(id))!;
    }
    *liveCandidates(status: 'pending' | 'deferred' | 'blocked') {
        // Keep the order stable across mutations without retaining all queue bodies in JS.
        const ids = this.rows(`SELECT id FROM batches WHERE status=? AND uploaded=0 AND attempts=0
            ORDER BY ${this.batchOrder}`, status);
        for (const {id} of ids) {
            const batch = this.row('SELECT * FROM batches WHERE id=? AND status=?',String(id),status);
            if (batch) yield this.decodeBatch(batch);
        }
    }
    batches(status?: string): Batch[] {
        return this.rows('SELECT * FROM batches' + (status ? ' WHERE status=?' : '') + ` ORDER BY ${this.batchOrder}`, ...(status ? [status] : [])).map(row => this.decodeBatch(row));
    }
    batch(id: string) {
        const row = this.row('SELECT * FROM batches WHERE id=?',id);
        return row ? this.decodeBatch(row) : undefined;
    }
    batchForTurn(conversationId: string): Batch | undefined {
        const row = this.row('SELECT * FROM batches WHERE conversationId=?', conversationId);
        return row ? this.decodeBatch(row) : undefined;
    }
    sessionBatches(sessionId: string): Batch[] {
        return this.rows(`SELECT * FROM batches WHERE sessionId=? ORDER BY ${this.batchOrder}`, sessionId).map(row => this.decodeBatch(row));
    }
    updateBatch(id: string, values: Partial<Pick<Batch, 'status' | 'uploaded' | 'attempts' | 'error' | 'taskId' | 'processingStatus' | 'spaceIds'>>) {
        const entries = Object.entries(values);
        if (!entries.length)
            return;
        const allowed = ['status', 'uploaded', 'attempts', 'error', 'taskId', 'processingStatus', 'spaceIds'];
        if (entries.some(([key]) => !allowed.includes(key)))
            throw new Error('Invalid batch fields');
        this.db.prepare(`UPDATE batches SET ${entries.map(([key]) => `${key}=?`).join(',')} WHERE id=?`).run(...entries.map(([, value]) => Array.isArray(value) ? JSON.stringify(value) : typeof value === 'boolean' ? Number(value) : value ?? null), id);
    }
    recall(sessionId: string, conversationId: string | null, kind: string, query: string | null, content: string, status: string) {
        this.db.prepare('INSERT INTO recalls(id,sessionId,conversationId,kind,query,content,status,createdAt) VALUES(?,?,?,?,?,?,?,?)')
            .run(randomUUID(), sessionId, conversationId, kind, query, content, status, now());
    }
    diagnostic(message: string) { this.db.prepare('INSERT INTO diagnostics(message,createdAt) VALUES(?,?)').run(message, now()); }
    orderedSessions() {
        // Look up the latest trace time by index. Codex counts come from eligible rounds.
        return this.codex.decorateSessions(this.rows(`SELECT s.*,
            CASE WHEN s.agentType='codex-cli' THEN 0 ELSE (
                SELECT count(DISTINCT coalesce(t.conversationId,'trace:' || t.id))
                FROM traces t WHERE t.sessionId=s.id AND coalesce(json_extract(t.raw,'$.type'),'') NOT IN ('memos-bind-operation','memos-skill-read')
            ) END AS turnCount,
            max(s.createdAt,coalesce((SELECT max(t.createdAt) FROM traces t WHERE t.sessionId=s.id),s.createdAt)) AS updatedAt
            FROM sessions s`)).sort((left, right) => String(left.sourceStartedAt ?? left.createdAt).localeCompare(String(right.sourceStartedAt ?? right.createdAt)) || String(left.id).localeCompare(String(right.id)));
    }
    state() {
        const scope = (objectId: string) => {
            const binding = this.binding(objectId);
            return { spaceIds: binding?.spaceIds ?? [], bindingStatus: binding?.status ?? null };
        };
        const sessions = this.orderedSessions();
        const projects = this.rows('SELECT * FROM projects').map((project): Row => {
            const members = sessions.filter(session => session.projectId === project.id);
            const times = members.map(session => String(session.sourceStartedAt ?? session.createdAt)).sort();
            const recent = members.map(session => String(session.lastActivityAt ?? session.sourceStartedAt ?? session.createdAt)).sort();
            return { ...project, ...scope(String(project.id)), agentTypes: this.rows('SELECT agentType FROM project_agents WHERE projectId=? ORDER BY agentType', String(project.id)).map(row => String(row.agentType)), sessionCount: members.length, turnCount: members.reduce((total, session) => total + Number(session.turnCount), 0), firstActivityAt: times[0] ?? null, lastActivityAt: recent.at(-1) ?? null };
        });
        const quarantinedSessions = this.rows("SELECT s.id,s.nativeSessionId,s.createdAt FROM sessions s WHERE s.agentType='codex-cli' AND NOT EXISTS(SELECT 1 FROM codex_source_meta m WHERE m.nativeSessionId=s.nativeSessionId AND m.sourceKind IN ('user','subagent'))");
        const batches = this.rows('SELECT id,conversationId,sessionId,objectId,spaceIds,status,uploaded,attempts,error,taskId,processingStatus,createdAt FROM batches ORDER BY createdAt,rowid')
            .map(row => ({ ...row, spaceIds: row.spaceIds === null ? null : JSON.parse(String(row.spaceIds)), uploaded: !!row.uploaded })) as unknown as Omit<Batch, 'messages'>[];
        return { projects, bindings: this.memory.all(), quarantinedSessions, tasks: this.rows('SELECT * FROM tasks').map((task): Row => ({ ...task, ...scope(String(task.objectId)) })), sessions, batches, recalls: this.rows('SELECT * FROM recalls ORDER BY createdAt DESC').map((r): Row => ({ ...r, data: JSON.parse(String(r.data)) })), cloudDiagnosticCount: Number(this.row('SELECT count(*) n FROM cloud_diagnostics')!.n), diagnostics: this.rows('SELECT * FROM diagnostics ORDER BY id DESC LIMIT 100') };
    }
    private tracePage(id: string, page: number, size: number, byTurn: boolean) {
        // Missing turn IDs stay separate rather than merging unrelated tasks.
        const groupKey = "COALESCE(conversationId, 'trace:' || id)";
        const selected = byTurn
            ? this.rows(`SELECT * FROM traces WHERE sessionId=? AND ${visibleTraceSql} AND ${groupKey} IN (SELECT ${groupKey} FROM traces WHERE sessionId=? AND ${visibleTraceSql} GROUP BY ${groupKey} ORDER BY MIN(id) LIMIT ? OFFSET ?) ORDER BY id`, id, id, size, (page - 1) * size)
            : this.rows(`SELECT * FROM traces WHERE sessionId=? AND ${visibleTraceSql} ORDER BY id LIMIT ? OFFSET ?`, id, size, (page - 1) * size);
        const traces = orderCaptured(selected.map((r): Row => ({ ...r, ...readTrace(r) })));
        const grouped = new Map<string, { id: string; traces: Row[]; captureStatus?: string; uploadOutOfDate?: boolean }>();
        if (byTurn) for (const trace of traces) {
            const key = String(trace.conversationId ?? `trace:${trace.id}`);
            if (!grouped.has(key)) grouped.set(key, { id: key, traces: [] });
            grouped.get(key)!.traces.push(trace);
        }
        const total = Number(this.row(`SELECT count(${byTurn ? `DISTINCT ${groupKey}` : '*'}) AS total FROM traces WHERE sessionId=? AND ${visibleTraceSql}`, id)?.total ?? 0);
        const groups = [...grouped.values()];
        for (const group of groups) group.traces = orderTurnTraces(group.traces);
        return { session: this.session(id)!, traces: byTurn ? groups.flatMap(group => group.traces) : traces, groups, total };
    }
    private viewerTurnState(session: Session, group: Row & { traces: Row[] }) {
        const id = String(group.id);
        const state = this.row(`SELECT u.completedAt,l.outcome,l.captureStatus,l.gapReason,b.status,b.uploaded FROM turns u
            LEFT JOIN local_turn_state l ON l.conversationId=u.id LEFT JOIN batches b ON b.conversationId=u.id
            WHERE u.id=? AND u.sessionId=?`,id,session.id);
        const messages = group.traces.map(row=>row.message as Message);
        const hasUser = messages.some(message=>message.role==='user');
        const hasAnswer = messages.some(isAnswer);
        const executionStatus = group.executionStatus ?? state?.outcome ?? (state?.completedAt ? 'completed' : 'running');
        const captureStatus = group.captureStatus ?? state?.captureStatus ?? (!state?.completedAt ? 'collecting'
            : (hasUser || session.parentNativeSessionId) && (hasAnswer || state.outcome) ? 'complete' : 'incomplete');
        const uploadStatus = state?.uploaded ? 'uploaded' : state?.status ?? (this.binding(session.objectId)?.spaceIds.length ? 'local_only' : 'waiting_space');
        const bindingOperation = !!this.row(`SELECT 1 FROM traces WHERE conversationId=? AND
            (json_extract(raw,'$.type')='memos-bind-operation' OR json_array_length(raw,'$.bindCallIds')>0) LIMIT 1`,id);
        return { executionStatus, captureStatus, gapReason:state?.gapReason, uploadStatus, bindingOperation, missingTime: messages.some(message=>!message.chat_time),
            userOnly: hasUser && !hasAnswer, assistantOnly: !hasUser && hasAnswer };
    }
    viewerSessionDetail(id: string, page: number, size: number) {
        const { session, groups, total } = this.codex.hasSession(id)
            ? this.codex.roundPage(id, page, size, 'turn') : this.tracePage(id, page, size, true);
        const owner = this.session(id)!;
        const { nativeSessionId, agentType, title, cwd, createdAt } = session;
        return {
            session: { id, nativeSessionId, agentType, title, cwd, createdAt,
                sourceStartedAt: 'sourceStartedAt' in session ? session.sourceStartedAt : undefined },
            groups: groups.map((group: Row & { traces: Row[] }) => ({
                roundNumber: group.roundNumber, startedAt: group.startedAt,
                ...this.viewerTurnState(owner, group),
                traces: group.traces.map(({ message, sessionId, originSessionId, agentPath }) =>
                    ({ message, sessionId, originSessionId, agentPath })),
            })),
            total, page, size,
        };
    }
    sessionDetail(id: string, page = 1, size = 50, unit: 'trace' | 'turn' = 'trace') {
        if (this.codex.hasSession(id)) return this.codex.detail(id, page, size, unit);
        const byTurn = unit === 'turn';
        const { session, traces, groups, total } = this.tracePage(id, page, size, byTurn);
        return { session, turns: this.rows(`SELECT * FROM turns WHERE sessionId=? AND EXISTS(SELECT 1 FROM traces WHERE conversationId=turns.id AND sessionId=turns.sessionId AND ${visibleTraceSql}) ORDER BY createdAt`, id), traces, groups: byTurn ? groups : undefined, recalls: this.rows('SELECT * FROM recalls WHERE sessionId=? ORDER BY createdAt DESC',id).map(row => ({ ...row, data: JSON.parse(String(row.data)) })), batches: this.sessionBatches(id), total, page, size };
    }
}
