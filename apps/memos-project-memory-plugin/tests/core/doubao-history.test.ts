import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';
import { appendFile, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { installAdapter } from '../../src/adapters/installer.ts';
import { doubaoSessionsPath } from '../../src/adapters/doubao-work/capture.ts';
import { HistoryService } from '../../src/server/history.ts';
import { Store } from '../helpers/configured-service.ts';
import { ack, lifecycle, logName, metadata } from '../helpers/doubao-log.ts';

async function fixture(t: TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'memos-doubao-history-'));
    const store = new Store(':memory:'), history = new HistoryService(store, {home});
    t.after(async () => { history.close(); store.close(); await rm(home, {recursive:true, force:true}); });
    const root = join(home, 'explicit'), started = Date.now()-5000, ended = started+1500;
    const dir = join(home, 'Library/Application Support/DoubaoWork/sdk_storage/log');
    await mkdir(dir, {recursive:true});
    const path = join(dir, logName(ended));
    async function session(sid: string, cwd: string, q: string, a: string, complete = true) {
        const system = join(doubaoSessionsPath(home),sid,'agents','m_test','system');
        await mkdir(system, {recursive:true});
        await writeFile(join(system,'assignment.md'), '# Assignment\n- Role: main\n\n## ['+new Date(started).toISOString()+'] 需求\nrequest '+q+'\n');
        const journal = join(system,'trajectory.jsonl');
        await writeFile(journal, JSON.stringify({role:'assistant',content:'final '+a})+'\n');
        await appendFile(path,ack(sid,q,1)+metadata(sid,cwd,a,started)+lifecycle(sid,q,a)+(complete ? lifecycle(sid,q,a,true,{},ended) : ''));
        return journal;
    }
    const journal = await session('100',root,'201','301');
    await session('101', join(root,'nested'), '202','302');
    await session('102', root, '203','303', false);
    const {scopeId} = store.bindProject('explicit',root,'test-space','http://localhost','doubao-work');
    return {home, store, root, path, journal, ended, started, history, scopeId};
}

test('automatic history skips changed bodies with stable native IDs or changed project membership', async t => {
    const {home,store,history,scopeId,journal,path,started,ended} = await fixture(t);
    await installAdapter('doubao-work',{home});
    const from = new Date(started - 1000).toISOString(), cutoff = new Date(ended + 1000).toISOString();
    const original = await history.selectTurns(scopeId,from,cutoff,10);
    assert.equal(original.turns.length,1);
    await writeFile(journal,JSON.stringify({role:'assistant',content:'replaced'})+'\n');
    assert.deepEqual(await history.materializeSelected(scopeId,original.turns,cutoff),{records:[],skipped:1});
    const replaced = await history.selectTurns(scopeId,from,cutoff,10);
    assert.equal(replaced.turns.length,1);
    await writeFile(journal,'');
    assert.deepEqual(await history.materializeSelected(scopeId,replaced.turns,cutoff),{records:[],skipped:1});
    await appendFile(path,metadata('100','/other','301',started));
    assert.deepEqual(await history.materializeSelected(scopeId,replaced.turns,cutoff),{records:[],skipped:1});
    assert.equal(store.row('SELECT COUNT(*) n FROM sessions')?.n,0);
    assert.equal(store.row('SELECT COUNT(*) n FROM traces')?.n,0);
});
