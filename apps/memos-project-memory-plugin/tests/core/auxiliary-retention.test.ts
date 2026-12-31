import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService } from '../helpers/configured-service.ts';
import { addMemory } from '../../src/server/add.ts';
import { mcpToolContext } from '../../src/mcp/identity.ts';
import { Store } from '../../src/storage/store.ts';
import { ClaudeCapture } from '../../src/adapters/claude-code/capture.ts';
import { CopilotCapture } from '../../src/adapters/copilot-cli/capture.ts';
import { CursorCapture } from '../../src/adapters/cursor-cli/capture.ts';
import { initializeAuxiliaryRetention, pruneAuxiliary } from '../../src/storage/auxiliary-retention.ts';

const old = '2025-01-01T00:00:00.000Z', cutoff = '2026-09-30T00:00:00.000Z', week = '2026-12-24T00:00:00.000Z';
function fixture(t: TestContext) {
    t.mock.timers.enable({apis:['Date'], now:Date.parse('2026-12-31T00:00:00Z')});
    const store = new Store(':memory:');
    t.after(() => store.close());
    initializeAuxiliaryRetention(store.db);
    return store;
}

test('diagnostics roll over even under continuous errors and status ownership expires strictly after its window', t => {
    const s = fixture(t);
    const failure = { endpoint: 'add/message', method: 'POST', kind: 'network', message: 'offline',
        httpStatus: null, businessCode: null, responseBody: null, context: {} } as const;
    s.cloudDiagnostics.record(failure);
    s.db.exec(`UPDATE cloud_diagnostics SET createdAt='${old}';
        INSERT INTO diagnostics(message,createdAt) VALUES ('gone','${old}'),('recent','2026-12-30');
        INSERT INTO mcp_submissions(scopeId,connectionId,spaceId,taskId,status,createdAt)
            VALUES ('scope','c','a','old','ok','${old}'), ('scope','c','a','now','ok','${cutoff}')`);
    s.cloudDiagnostics.record(failure);
    s.cloudDiagnostics.record(failure);
    assert.equal(s.rows('SELECT id FROM cloud_diagnostics').length, 2);
    pruneAuxiliary(s, cutoff, week);
    assert.deepEqual(s.rows('SELECT message FROM diagnostics').map(r => r.message), ['recent']);
    assert.deepEqual(s.rows('SELECT occurrences FROM cloud_diagnostics').map(r => r.occurrences), [2]);
    assert.deepEqual(s.rows('SELECT taskId FROM mcp_submissions').map(r => r.taskId), ['now']);
});

test('pending hook receipts age from their first receipt, including legacy rows and late adapter initialization', t => {
    const s = fixture(t);
    s.db.exec(`CREATE TABLE claude_receipts(id TEXT PRIMARY KEY,event TEXT NOT NULL,error TEXT);
        INSERT INTO claude_receipts VALUES('legacy','{}','offline')`);
    initializeAuxiliaryRetention(s.db);
    const first = s.row('SELECT receivedAt FROM claude_receipts')!.receivedAt;
    assert.ok(first);
    new ClaudeCapture(s);
    new CopilotCapture(s);
    new CursorCapture(s);
    assert.equal(s.row('SELECT receivedAt FROM claude_receipts')!.receivedAt, first);
    s.db.exec(`INSERT INTO copilot_receipts(id,event,scopeId,enabledAt,receivedAt) VALUES('new','{}','s','${old}','${week}');
        INSERT INTO cursor_receipts(id,event,receivedAt) VALUES('old','{}','${old}');
        CREATE TABLE codex_receipts(id TEXT PRIMARY KEY,event TEXT NOT NULL,status TEXT NOT NULL,createdAt TEXT NOT NULL,error TEXT);
        INSERT INTO codex_receipts VALUES ('old','{}','pending','${old}',NULL),('live','{}','pending','${cutoff}',NULL),
            ('done','{}','processed','${cutoff}',NULL),('ignored','{}','filtered','${cutoff}',NULL)`);
    pruneAuxiliary(s, cutoff, week);
    assert.deepEqual(s.rows('SELECT id FROM codex_receipts').map(r => r.id), ['live']);
    assert.ok(s.row('SELECT id FROM copilot_receipts'));
    assert.ok(s.row('SELECT id FROM claude_receipts'));
    assert.equal(s.row('SELECT id FROM cursor_receipts'), undefined);
    pruneAuxiliary(s, '2099-01-01', '2099-03-25');
    for (const table of ['claude_receipts','copilot_receipts','cursor_receipts','codex_receipts'])
        assert.equal(s.row(`SELECT 1 FROM ${table}`), undefined);
});

test('expired tool contexts cannot unlock a reused call or restore a revoked session', t => {
    const s = fixture(t);
    s.db.exec(`INSERT INTO create_hosts(agentType,nativeSessionId,cwd,accessRevoked,receivedAt)
        VALUES ('a','revoked','/root',1,'${old}'), ('a','orphan','/root',0,'${old}'), ('a','active','/root',0,'${old}');
        INSERT INTO create_contexts(token,agentType,nativeSessionId,cwd,nativeTurnId,startedAt,endedAt,current,result)
        VALUES ('old','a','orphan','/root','turn','${old}','${cutoff}',0,'old'),
            ('timeout','a','lost','/root','turn','${old}',NULL,1,NULL),
            ('new','a','active','/root','new','${week}',NULL,1,NULL);
        INSERT INTO mcp_tool_contexts(agentType,nativeSessionId,toolCallId,context,receivedAt)
        VALUES ('a','active','reused','','${old}'), ('a','orphan','expired','mcp.1.old','${old}')`);
    pruneAuxiliary(s, cutoff, week);
    assert.ok(s.revokedSession('a','revoked'));
    assert.equal(s.row("SELECT 1 FROM create_hosts WHERE nativeSessionId='orphan'"), undefined);
    assert.deepEqual(s.rows('SELECT token FROM create_contexts').map(r => r.token), ['new']);
    assert.deepEqual(s.rows('SELECT toolCallId FROM mcp_tool_contexts').map(r => r.toolCallId), ['reused']);
});

test('retirement preserves current capture windows, active boundaries and access denials', t => {
    const s = fixture(t);
    s.db.exec(`INSERT INTO agent_capture_periods VALUES ('a','2024-01-01','${old}','old'), ('a','${old}',NULL,'current');
        INSERT INTO capture_windows(scopeId,startedAt,endedAt) VALUES('project','2024-01-01','${old}'),('project','${old}',NULL);
        INSERT INTO bindings(objectId,spaceId,baseUrl,connectionId,name,status,boundAt) VALUES ('project','keep','url','conn','space','bound','${old}');
        INSERT INTO create_space_boundaries(scopeId,spaceId,baseUrl,connectionId,startedAfter)
            VALUES ('project','keep','url','conn','${old}'),('lost','gone','url','conn','${old}');
        INSERT INTO creation_upload_grants VALUES ('project','keep','conn','2024-01-01','s','t');
        INSERT INTO auto_space_attempts VALUES('lost','conn','s');
        INSERT INTO project_overviews VALUES ('lost','conn','gone','body','${old}');
        INSERT INTO space_names(connectionId,spaceId,name,accessStatus,checkedAt)
            VALUES ('conn','keep','A','unknown',1), ('conn','gone','B','unknown',1), ('conn','denied','C','denied',1);
        INSERT INTO space_domains(baseUrl,connectionId,spaceId,domains,receivedAt) VALUES ('url','conn','gone','[]','${old}')`);
    pruneAuxiliary(s, cutoff, week);
    for (const table of ['agent_capture_periods','capture_windows']) {
        assert.equal(s.rows(`SELECT * FROM ${table}`).length, 1);
        assert.equal(s.row(`SELECT endedAt FROM ${table}`)!.endedAt, null);
    }
    assert.deepEqual(s.rows('SELECT spaceId FROM create_space_boundaries').map(r => r.spaceId), ['keep']);
    assert.deepEqual(s.rows('SELECT spaceId FROM space_names ORDER BY spaceId').map(r => r.spaceId), ['denied','keep']);
    for (const table of ['space_domains','project_overviews','creation_upload_grants','auto_space_attempts'])
        assert.equal(s.row(`SELECT 1 FROM ${table}`), undefined, table);
});

test('a failed history job protects only the overlapping closed window until it terminates', t => {
    const s = fixture(t);
    s.db.exec(`CREATE TABLE auto_history_jobs(scopeId TEXT, phase TEXT, windowStart TEXT, cutoff TEXT);
        INSERT INTO auto_history_jobs VALUES ('p','failed','2026-08-01','2026-10-30');
        INSERT INTO capture_windows(scopeId,startedAt,endedAt)
            VALUES ('p','2025-01-01','2025-02-01'), ('p','2026-08-01','2026-09-01'), ('q','2026-08-01','2026-09-01')`);
    pruneAuxiliary(s, cutoff, week);
    assert.deepEqual(s.rows('SELECT startedAt FROM capture_windows').map(r => r.startedAt), ['2026-08-01']);
    s.db.exec("UPDATE auto_history_jobs SET phase='done'");
    pruneAuxiliary(s, cutoff, week);
    assert.equal(s.row('SELECT 1 FROM capture_windows'), undefined);
});

test('repeated sweeps drain a backlog without skipping rows or refreshing undated caches', t => {
    const s = fixture(t);
    s.db.exec(`WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<501)
        INSERT INTO diagnostics(message,createdAt) SELECT 'old','${old}' FROM seq;
        INSERT INTO space_names(connectionId,spaceId,name) VALUES ('c','unbound','name');
        INSERT INTO space_domains(baseUrl,connectionId,spaceId,domains) VALUES ('url','c','unbound','[]')`);
    pruneAuxiliary(s, cutoff, week);
    assert.equal(s.row('SELECT count(*) n FROM diagnostics')!.n, 1);
    for (const table of ['space_names','space_domains']) assert.ok(s.row(`SELECT receivedAt FROM ${table}`)!.receivedAt);
    pruneAuxiliary(s, '2099-01-01', '2099-03-25');
    for (const table of ['space_names','space_domains','diagnostics']) assert.equal(s.row(`SELECT 1 FROM ${table}`), undefined);
});

test('only acceptance starts project task ownership and retired tool credentials cannot be reused', async t => {
    const home = mkdtempSync(join(tmpdir(), 'auxiliary-mcp-'));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); rmSync(home, { recursive: true, force: true }); });
    t.mock.timers.enable({ apis: ['Date'], now: Date.parse('2026-12-31T00:00:00Z') });
    service.configure({ apiKey: 'fixture' });
    const s = service.store;
    s.bindProject('project', home, 'space', service.config.value.baseUrl, 'claude-code');
    const identity = { agentType: 'claude-code', nativeSessionId: 's', nativeTurnId: 'one', cwd: home, event: 'turn-start' as const };
    const first = await service.createContext(identity);
    const tool = { agentType: 'claude-code', nativeSessionId: 's', toolCallId: 'call' };
    assert.ok((await mcpToolContext(service, { ...tool, context: first.mcpContext })).context);
    t.mock.method(service.cloud, 'call', async () => {
        t.mock.timers.tick(1000);
        return { task_id: 'accepted' };
    });
    const result = await addMemory(service, { text: 'test', context: first.createContext });
    assert.equal(result.status, 'ACCEPTED');
    const accepted = new Date().toISOString();
    assert.equal(s.row('SELECT createdAt FROM mcp_submissions')!.createdAt, accepted);
    const second = await service.createContext({ ...identity, nativeTurnId: 'two' });
    pruneAuxiliary(s, accepted, week);
    assert.ok(s.row('SELECT 1 FROM mcp_submissions'));
    assert.equal(s.row('SELECT context FROM mcp_tool_contexts')!.context, '');
    assert.equal((await mcpToolContext(service, { ...tool, context: second.mcpContext })).context, '');
    pruneAuxiliary(s, new Date(Date.parse(accepted) + 1).toISOString(), week);
    assert.equal(s.row('SELECT 1 FROM mcp_submissions'), undefined);
});

test('an abandoned unbound trigger is not a creation in progress, while saved cloud results remain protected', t => {
    const s = fixture(t);
    s.db.exec(`INSERT INTO bindings(objectId,spaceId,baseUrl,connectionId,name,status,triggerSession,triggerAt,pendingSpaceId)
        VALUES ('abandoned',NULL,'url','c','','unbound','one','${old}',NULL),
               ('pending',NULL,'url','c','','unbound','two','${old}','confirmed'),
               ('running',NULL,'url','c','','creating','three','${week}',NULL);
        INSERT INTO auto_space_attempts VALUES('abandoned','c','one'),('pending','c','two'),('running','c','three')`);
    pruneAuxiliary(s, cutoff, week);
    assert.deepEqual(s.rows('SELECT scopeId FROM auto_space_attempts ORDER BY scopeId').map(r => r.scopeId), ['pending','running']);
});
