import assert from 'node:assert/strict';
import { appendFile, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { configureAgent, PluginService } from '../helpers/configured-service.ts';

test('Claude Code backfills captured session titles and follows native renames', async t => {
    const home = await mkdtemp(join(tmpdir(), 'claude-title-'));
    const service = new PluginService(join(home, 'plugin'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    configureAgent(home, 'claude-code');
    const cwd = join(home, 'workspace');
    const nativeSessionId = 'session-one';
    const session = service.store.registerSession({ agentType: 'claude-code', nativeSessionId, cwd });
    const title = () => service.store.session(session.id)?.title;
    const directory = join(home, '.claude/projects/host-project');
    const transcript = join(directory, `${nativeSessionId}.jsonl`);
    const record = (customTitle: string, sessionId = nativeSessionId) => JSON.stringify({ type: 'custom-title', sessionId, customTitle }) + '\n';
    await mkdir(directory, { recursive: true });
    assert.equal(title(), null);
    await writeFile(transcript, record('Original title') + JSON.stringify({ type: 'user', title: 'Not a session title', message: 'a'.repeat(70_000) }) + '\n'
        + record('Unrelated session', 'session-two'));
    await service.refreshSessionTitles();
    assert.equal(title(), 'Original title');
    await appendFile(transcript, record('Renamed session') + '{"type":"custom-title",');
    await service.refreshSessionTitles();
    assert.equal(title(), 'Renamed session');
    assert.equal(service.store.rows('SELECT * FROM traces').length, 0);
});
