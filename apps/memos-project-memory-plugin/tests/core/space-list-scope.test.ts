import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { mkdtempSync, rmSync, mkdirSync, symlinkSync, realpathSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { run } from '../../src/cli/run.ts';

async function fixture(t: test.TestContext, agentType = 'qwen-code') {
    const home = mkdtempSync(join(tmpdir(), 'pm-space-scope-'));
    const service = new PluginService(home, { home, codexRoots: [] });
    const server = createLocalServer(service);
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    t.after(async () => {
        await new Promise<void>(resolve => server.close(() => resolve()));
        await service.stop(); rmSync(home, { recursive: true, force: true });
    });
    let cloudCalls = 0;
    service.personal.execute = async () => {
        cloudCalls++;
        return { ok: true, status: 'SUCCESS', data: { code: 0, data: { list: [{ space_id: 'account-only' }] } }, error: null };
    };
    const bind = (root: string, agent: string, id: string, name = '') => service.store.bindProject(root, root, id, service.config.value.baseUrl, agent, name);
    const source = { agentType, nativeSessionId: 'source', cwd: '/project', turnKey: 'one', event: 'turn-start' };
    bind(source.cwd, source.agentType, 'shared');
    bind(source.cwd, 'claude-code', 'shared', 'Shared');
    bind(source.cwd, 'claude-code', 'other-agent', 'Other');
    bind('/project-other', source.agentType, 'outside');
    const context = (await service.createContext(source)).createContext;
    const calls: { path: string; body: unknown; headers: Record<string, string> }[] = [];
    const request = async <T>(path: string, body: unknown, headers: Record<string, string> = {}) => {
        calls.push({ path, body, headers });
        const response = await fetch(`http://127.0.0.1:${address.port}${path}`, { method: 'POST', headers: { 'Content-Type': 'application/json', ...headers }, body: JSON.stringify(body) });
        return await response.json() as T;
    };
    return { service, source, context, bind, request, calls, url: `http://127.0.0.1:${address.port}`, home, cloudCalls: () => cloudCalls };
}

test('scope routes account and project lists, with host metadata outside business input', async t => {
    const f = await fixture(t);
    for (const args of [['space', 'list'], ['space', 'list', '--scope', 'account']]) {
        const result = await run(args, f.request, {});
        assert.equal(result.ok, true); assert.equal((result as any).scope, 'account');
    }
    assert.equal(f.cloudCalls(), 2);
    const result = await run(['space', 'list', '--scope', 'project'], f.request, { MEMOS_PM_BIND_CONTEXT: f.context });
    assert.equal(result.status, 'FOUND');
    assert.deepEqual(result.data, { root: '/project', spaces: [{ spaceId: 'shared', name: 'Shared' }, { spaceId: 'other-agent', name: 'Other' }] });
    assert.deepEqual(f.calls.at(-1), { path: '/api/spaces/list', body: { scope: 'project' }, headers: { 'x-memos-context': f.context } });
    assert.equal(f.cloudCalls(), 2);
    const before = f.calls.length;
    for (const args of [['--scope', 'invalid'], ['--scope'], ['--context', f.context], ['--scope', 'project', '--path', '/outside'], ['--scope', 'account', '--scope', 'project']])
        assert.equal((await run(['space', 'list', ...args], f.request, {})).status, 'INVALID_INPUT');
    assert.equal(f.calls.length, before);
});

test('server validates scope and host context without falling back to cloud', async t => {
    const f = await fixture(t);
    assert.equal((await f.request<any>('/api/spaces/list', { scope: 'project' })).status, 'CONTEXT_MISSING');
    assert.equal((await f.request<any>('/api/spaces/list', { scope: 'wrong' })).status, 'INVALID_INPUT');
    assert.equal((await f.request<any>('/api/spaces/list', { scope: 'project', context: f.context })).status, 'INVALID_INPUT');
    await f.service.createContext({ ...f.source, turnKey: 'two' });
    assert.equal((await f.request<any>('/api/spaces/list', { scope: 'project' }, { 'x-memos-context': f.context })).status, 'CONTEXT_MISSING');
    assert.equal(f.cloudCalls(), 0);
});

test('project selection follows host root across tool directories and concurrent sessions', async t => {
    const f = await fixture(t);
    const other = (await f.service.createContext({ ...f.source, nativeSessionId: 'other-session', cwd: '/project-other' })).createContext;
    for (const context of [f.context, other, f.context]) {
        const result = await f.request<any>('/api/spaces/list', { scope: 'project' }, { 'x-memos-context': context });
        assert.equal(result.data.root, context === other ? '/project-other' : '/project');
        assert.deepEqual(result.data.spaces.map((space: any) => space.spaceId), context === other ? ['outside'] : ['shared', 'other-agent']);
    }
    const empty = (await f.service.createContext({ ...f.source, nativeSessionId: 'empty', cwd: '/empty' })).createContext;
    assert.equal((await f.request<any>('/api/spaces/list', { scope: 'project' }, { 'x-memos-context': empty })).status, 'EMPTY');
    assert.equal(f.cloudCalls(), 0);
});

test('dialog unbind removes a directory Space from all Agent associations atomically', async t => {
    const f = await fixture(t);
    const unbind = f.service.store.unbind.bind(f.service.store);
    let attempts = 0;
    f.service.store.unbind = (...args) => { if (++attempts === 2) throw new Error('fixture failure'); return unbind(...args); };
    const input = { context: f.context, spaceId: 'shared' };
    assert.equal((await f.request<any>('/api/unbind-project', input)).status, 'UNAVAILABLE');
    assert.equal(f.service.store.rows("SELECT * FROM bindings WHERE spaceId='shared'").length, 2);
    f.service.store.unbind = unbind;
    assert.equal((await f.request<any>('/api/unbind-project', input)).status, 'UNBOUND');
    assert.equal(f.service.store.rows("SELECT * FROM bindings WHERE spaceId='shared'").length, 0);
    const other = await f.request<any>('/api/unbind-project', { context: f.context, spaceId: 'other-agent' });
    assert.equal(other.status, 'UNBOUND'); assert.deepEqual(other.data.spaces, []);
    assert.equal(f.service.store.rows("SELECT * FROM bindings WHERE spaceId='outside'").length, 1);
});

test('normal CLI sends only scope and automatically routes native host identity even from another cwd', async t => {
    const f = await fixture(t);
    const cli = fileURLToPath(new URL('../../src/cli/index.ts', import.meta.url));
    const { stdout } = await promisify(execFile)(process.execPath, [cli, 'space', 'list', '--scope', 'project'], {
        cwd: f.home,
        env: { PATH: process.env.PATH, MEMOS_PM_URL: f.url, MEMOS_PM_DATA_DIR: f.home,
            MEMOS_PM_BIND_SESSION: JSON.stringify({ agentType: f.source.agentType, nativeSessionId: f.source.nativeSessionId }) },
    });
    const result = JSON.parse(stdout);
    assert.equal(result.scope, 'project'); assert.equal(result.data.root, '/project');
    assert.deepEqual(result.data.spaces.map((space: any) => space.spaceId), ['shared', 'other-agent']);
    assert.equal(f.cloudCalls(), 0);
});

test('project lookup normalizes a host directory alias before reading bindings', async t => {
    const f = await fixture(t);
    const directory = join(f.home, 'real'); mkdirSync(directory);
    const root = realpathSync(directory), alias = join(f.home, 'alias'); symlinkSync(root, alias, 'dir');
    f.bind(root, 'claude-code', 'aliased-space');
    const context = (await f.service.createContext({ ...f.source, nativeSessionId: 'alias', cwd: alias })).createContext;
    const result = await f.request<any>('/api/spaces/list', { scope: 'project' }, { 'x-memos-context': context });
    assert.equal(result.data.root, root);
    assert.deepEqual(result.data.spaces, [{ spaceId: 'aliased-space', name: '' }]);
});

test('DSH CLI resolves the native session automatically for project scope', async t => {
    const f = await fixture(t, 'deepseek-harness');
    const cli = fileURLToPath(new URL('../../src/cli/index.ts', import.meta.url));
    const { stdout } = await promisify(execFile)(process.execPath, [cli, 'space', 'list', '--scope', 'project'], {
        cwd: f.home,
        env: { PATH: process.env.PATH, MEMOS_PM_URL: f.url, MEMOS_PM_DATA_DIR: f.home, DSH_SESSION_ID: f.source.nativeSessionId },
    });
    const result = JSON.parse(stdout);
    assert.equal(result.scope, 'project'); assert.equal(result.data.root, '/project');
    assert.deepEqual(result.data.spaces.map((space: any) => space.spaceId), ['shared', 'other-agent']);
    assert.equal(f.cloudCalls(), 0);
});
