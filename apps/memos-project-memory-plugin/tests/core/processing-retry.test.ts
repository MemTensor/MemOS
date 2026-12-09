import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService } from '../helpers/configured-service.ts';

async function fixture(t: TestContext) {
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
    const home = await mkdtemp(join(tmpdir(), 'pm-processing-retry-'));
    const roots = join(home, 'sources'), root = join(home, 'project'), data = join(home, 'data');
    await mkdir(roots); await mkdir(root);
    const historicalTime = new Date(Date.now() - 86400000).toISOString();
    for (const id of ['A', 'B']) {
        const rows = [
            { type: 'session_meta', payload: { id, cwd: root, source: 'cli' } },
            { type: 'event_msg', payload: { type: 'task_started', turn_id: id } },
            { type: 'response_item', payload: { type: 'message', id: id+'u', role: 'user', content: id+'-user' } },
            { type: 'response_item', payload: { type: 'message', id: id+'a', role: 'assistant', phase: 'final_answer', content: id+'-assistant' } },
            { type: 'event_msg', payload: { type: 'task_complete', turn_id: id } },
        ];
        await writeFile(join(roots, 'rollout-'+id+'.jsonl'), rows.map(row => JSON.stringify({ timestamp: historicalTime, ...row })).join('\n')+'\n');
    }
    let service = new PluginService(data, { home, codexRoots: [roots] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-key' });
    const uploads: any[] = [], polls: string[] = [];
    let pauseNext = false;
    let status: (taskId: string) => Promise<any> = async () => ({ status: 'completed' });
    const cloud = async (endpoint: string, input: any): Promise<any> => {
        if (endpoint === 'get/memory') return { topic_detail_list: [] };
        if (endpoint === 'add/message') { uploads.push(input); if (pauseNext) {pauseNext=false;service.configure({paused:true});} return { success: true, task_id: 'task-'+uploads.length, status: 'running' }; }
        if (endpoint === 'get/status') { polls.push(input.task_id); return status(input.task_id); }
        throw new Error('unexpected '+endpoint);
    };
    service.cloud.call = cloud;
    return { get service() { return service; }, root, uploads, polls,
        pauseAfterNextUpload() { pauseNext = true; },
        setStatus(next: typeof status) { status = next; },
        bind: () => service.bindProject({ root, agentType: 'codex-cli', spaceId: 'one' }),
        async reopen() { await service.stop(); service = new PluginService(data, { home, codexRoots: [roots] }); service.cloud.call = cloud; },
        live(agentType = 'codex-cli') {
            const session = service.store.registerSession({ agentType, nativeSessionId: 'live', cwd: root });
            service.store.startTurn(session.id, 'live-turn');
            service.store.capture(session.id, [{ sourceId: 'live-message', raw: { timestamp: new Date().toISOString(), role: 'user', content: 'live-message' } }]);
            service.store.finalizeTurn(session.id, 'live-turn');
        },
    };
}

test('accepted history drains all sessions without querying downstream failure or resending earlier batches', async t => {
    const f = await fixture(t);
    f.setStatus(async () => ({status:'failed'}));
    await f.bind(); await f.service.sync();
    assert.deepEqual(f.uploads.map(body=>body.messages[0].content),['A-user','B-user']);
    assert.deepEqual(f.polls,[]);
    assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done');
    assert.ok(f.service.store.rows('SELECT status,taskId FROM batch_deliveries').every(row=>row.status==='accepted'&&row.taskId));
    f.live(); await f.service.sync();
    assert.equal(f.uploads.at(-1).messages[0].content,'live-message');
    assert.equal(f.uploads.length,3);
});

test('an accepted live receipt and frozen body survive restart and time passing without processing retries', async t => {
    const f=await fixture(t);
    f.service.store.bindProject('Project',f.root,'one',f.service.config.value.baseUrl,'qwen-code');
    t.mock.timers.tick(1);f.live('qwen-code');await f.service.sync();
    const first=f.service.store.row('SELECT * FROM batch_deliveries')!;
    const body=f.service.store.row('SELECT messages FROM batches')?.messages;
    await f.reopen();t.mock.timers.tick(7*86400000);await f.service.sync();
    assert.equal(f.uploads.length,1);assert.deepEqual(f.polls,[]);
    assert.equal(f.service.store.row('SELECT status FROM batch_deliveries')?.status,'accepted');
    assert.equal(f.service.store.row('SELECT taskId FROM batch_deliveries')?.taskId,first.taskId);
    assert.equal(f.service.store.row('SELECT messages FROM batches')?.messages,body);
});

test('legacy processing failure resumes the original history selection from its accepted receipt', async t => {
    const f=await fixture(t);await f.bind();f.pauseAfterNextUpload();await f.service.sync();
    assert.equal(f.uploads.length,1);
    const first=f.service.store.row('SELECT * FROM batch_deliveries')!,job=f.service.store.row('SELECT * FROM auto_history_jobs')!;
    f.service.deliveries.update(first,{status:'processing-failed',processingStatus:'failed'});
    f.service.store.db.exec("UPDATE auto_history_jobs SET phase='failed',error='old processing failure'");
    await f.reopen();
    assert.equal(f.service.store.row('SELECT status FROM batch_deliveries')?.status,'accepted');
    assert.equal(f.service.store.row('SELECT cutoff FROM auto_history_jobs')?.cutoff,job.cutoff);
    f.service.configure({paused:false});await f.service.sync();
    assert.deepEqual(f.uploads.map(body=>body.messages[0].content),['A-user','B-user']);
    assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done');
    assert.deepEqual(f.polls,[]);
});

test('unavailable status queries do not hold accepted history or introduce retries', async t => {
    const f=await fixture(t);f.setStatus(async()=>{throw new Error('status unavailable');});
    await f.bind();await f.service.sync();t.mock.timers.tick(60000);await f.service.sync();
    assert.equal(f.uploads.length,2);assert.deepEqual(f.polls,[]);
    assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done');
});

test('unbinding an accepted destination never restores its previous content to pending', async t => {
    const f=await fixture(t),binding=await f.bind();await f.service.sync();
    f.service.unbind(binding.scopeId,'one');await f.service.sync();
    assert.equal(f.uploads.length,2);assert.deepEqual(f.polls,[]);
    assert.equal(f.service.store.row("SELECT 1 FROM batch_deliveries WHERE status='pending'"),undefined);
    assert.equal(f.service.store.row('SELECT 1 FROM auto_history_jobs'),undefined);
});

test('each Space retains its acceptance receipt without downstream polling or duplicate submissions', async t => {
    const f=await fixture(t);
    const binding=f.service.store.bindProject('Project',f.root,'one',f.service.config.value.baseUrl,'qwen-code');
    f.service.store.bind(binding.scopeId,'two',f.service.config.value.baseUrl);
    t.mock.timers.tick(1);f.live('qwen-code');await f.service.sync();
    const receipts=f.service.store.rows('SELECT * FROM batch_deliveries ORDER BY spaceId');
    assert.ok(receipts.every(row=>row.status==='accepted'&&row.taskId));
    t.mock.timers.tick(60000);await f.service.sync();
    assert.deepEqual(f.uploads.map(body=>body.space_ids),[['one'],['two']]);
    assert.deepEqual(f.service.store.rows('SELECT * FROM batch_deliveries ORDER BY spaceId'),receipts);
    assert.deepEqual(f.polls,[]);
});

test('settling a known receipt needs no queue capacity but cannot clear an uncertain acceptance', async t => {
    const f=await fixture(t);await f.bind();f.pauseAfterNextUpload();await f.service.sync();
    const first=f.service.store.row('SELECT * FROM batch_deliveries')!;
    f.service.deliveries.update(first,{status:'processing-failed',processingStatus:'failed'});
    t.mock.method(f.service.deliveries,'queueUsage',()=>({targets:10000,bytes:512*1024*1024}));
    f.service.deliveries.settleAccepted();
    assert.equal(f.service.store.row('SELECT status FROM batch_deliveries')?.status,'accepted');
    f.service.deliveries.update(first,{status:'processing-failed',processingStatus:'failed'});
    f.service.store.db.exec('UPDATE batch_deliveries SET acceptanceUnknown=1');
    f.service.deliveries.settleAccepted();
    assert.equal(f.service.store.row('SELECT status FROM batch_deliveries')?.status,'processing-failed');
    assert.equal(f.uploads.length,1);assert.deepEqual(f.polls,[]);
});
