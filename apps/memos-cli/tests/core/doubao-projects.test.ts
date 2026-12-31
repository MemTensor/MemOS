import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { Store } from '../helpers/configured-service.ts';

test('a Doubao-first binding keeps its host name local, including after a legacy schema upgrade', async t => {
    const home = await mkdtemp(join(tmpdir(), 'doubao-project-name-'));
    const path = join(home, 'memory.sqlite');
    let store = new Store(path);
    t.after(async () => { store.close(); await rm(home, { recursive: true, force: true }); });
    const legacy = store.bindProject('Shared name', '/legacy', 'a', 'http://local', 'claude-code');
    if (store.rows('PRAGMA table_info(project_agents)').some(column => column.name === 'localName'))
        store.db.exec('ALTER TABLE project_agents DROP COLUMN localName');
    store.close();
    store = new Store(path);
    assert.equal(store.memory.get(legacy.scopeId)?.name, 'Shared name');
    const doubao = store.bindProject('Host label', '/fixture/work', 'a', 'http://local', 'doubao-work');
    assert.equal(doubao.name, 'Host label');
    assert.equal(store.row('SELECT name FROM projects WHERE id=?', doubao.id)?.name, 'work');
    const other = store.bindProject('work', '/fixture/work', 'b', 'http://local', 'claude-code');
    assert.equal(other.id, doubao.id);
    assert.equal(store.memory.get(other.scopeId)?.name, 'work');
    assert.equal(store.memory.get(doubao.scopeId)?.name, 'Host label');
});
