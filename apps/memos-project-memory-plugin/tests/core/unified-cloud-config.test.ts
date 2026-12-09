import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Configuration } from '../../src/config/config.ts';
import { prepareRequest } from '../../src/cloud/protocol.ts';
import { CloudClient } from '../../src/cloud/client.ts';
import { PersonalCloud } from '../../src/cloud/personal.ts';
import { createServer } from 'node:http';
import { once } from 'node:events';

test('one environment base and prefix serve every cloud operation without persisting overrides', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-unified-cloud-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    const config = new Configuration(directory, { home: directory, env: {
        MEMOS_BASE_URL: 'https://gateway.example/api/', MEMOS_API_PREFIX: '/openmem/v1/',
        MEMOS_PERSONAL_BASE_URL: 'https://retired-personal.example', MEMOS_PROJECT_BASE_URL: 'https://retired-project.example',
        MEMOS_API_KEY: 'environment-key',
    } });
    assert.equal(config.value.baseUrl, 'https://gateway.example/api/openmem/v1');
    assert.equal(Object.hasOwn(config.value, 'apiMode'), false);
    assert.equal(prepareRequest(config.value, 'search/memory', {}).url, 'https://gateway.example/api/openmem/v1/search/memory');
    assert.equal(Object.hasOwn(config.value, 'personalBaseUrl'), false);
    config.update({ apiKey: 'saved-key' });
    const saved = JSON.parse(readFileSync(config.path, 'utf8'));
    assert.equal(Object.hasOwn(saved, 'personalBaseUrl'), false);
    assert.ok(!JSON.stringify(saved).includes('gateway.example'));
    assert.equal(saved.apiKey, 'saved-key');
    assert.equal(config.value.apiKey, 'environment-key');
});

test('old split configuration is retired while preserving the shared Key and user settings', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-unified-upgrade-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    writeFileSync(join(directory, 'config.json'), JSON.stringify({ userId: 'memos-cli', installationId: 'fixture',
        baseUrl: 'https://test-memos-opensource.memtensor.cn/product', personalBaseUrl: 'https://memos.memtensor.cn/api/openmem/v1',
        apiMode: 'algorithm', authMode: 'token', apiKey: 'retained-key', paused: true }));
    const config = new Configuration(directory, { home: directory, env: {} });
    assert.equal(config.value.baseUrl, 'https://test-memos-playgroud.memtensor.cn/api/openmem/v1');
    assert.equal(Object.hasOwn(config.value, 'apiMode'), false);
    assert.equal(config.value.apiKey, 'retained-key');
    assert.equal(config.value.paused, true);
    assert.equal(Object.hasOwn(config.public(), 'personalBaseUrl'), false);
    assert.equal(Object.hasOwn(JSON.parse(readFileSync(config.path, 'utf8')), 'personalBaseUrl'), false);
});

test('prefix joining avoids duplication and rejects URL escapes before saving', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-unified-prefix-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    for (const prefix of ['https://other.example', '//other.example', '/v1?secret=x', '/../other', '/v1#fragment'])
        assert.throws(() => new Configuration(directory, { home: directory, env: { MEMOS_API_PREFIX: prefix } }));
    const config = new Configuration(directory, { home: directory, env: {
        MEMOS_BASE_URL: 'https://gateway.example/api/openmem/v1/', MEMOS_API_PREFIX: '/openmem/v1',
    } });
    assert.equal(config.value.baseUrl, 'https://gateway.example/api/openmem/v1');
});

test('project search, personal search and cloud Space listing use exactly the same environment endpoint and Key', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-unified-wire-'));
    const calls: { path: string; authorization?: string; body: Record<string, unknown> }[] = [];
    const server = createServer(async (req, res) => {
        let raw = ''; for await (const part of req) raw += part;
        const body = JSON.parse(raw || '{}');
        calls.push({ path: req.url!, authorization: req.headers.authorization, body });
        res.setHeader('Content-Type', 'application/json');
        res.end(JSON.stringify({ code: 0, data: body.space_ids ? { project_detail_list: { topics: [], decisions: [], experiences: [], timelines: [], episodes: [], messages: [] } }
            : req.url?.endsWith('/list/space') ? { list: [] } : { memory_detail_list: [] } }));
    });
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    const config = new Configuration(directory, { home: directory, env: {
        MEMOS_BASE_URL: `http://127.0.0.1:${address.port}/api`, MEMOS_API_PREFIX: '/openmem/v1', MEMOS_API_KEY: 'fixture-shared-key',
    } });
    const project = new CloudClient(config), personal = new PersonalCloud(config);
    t.after(async () => {
        project.close(); personal.close(); await new Promise<void>(resolve => server.close(() => resolve()));
        rmSync(directory, { recursive: true, force: true });
    });
    await project.call('search/memory', { user_id: 'memos-cli', conversation_id: 'project-session', query: 'project', space_ids: ['S'], include_memory_view: ['project'] });
    assert.equal((await personal.execute('search', { query: 'personal', conversation_id: 'personal-session' })).ok, true);
    assert.equal((await personal.execute('space list', {})).ok, true);
    assert.deepEqual(calls.map(call => call.path), ['/api/openmem/v1/search/memory', '/api/openmem/v1/search/memory', '/api/openmem/v1/list/space']);
    assert.ok(calls.every(call => call.authorization === 'Token fixture-shared-key'));
    assert.deepEqual(calls[0].body.space_ids, ['S']);
    assert.equal(Object.hasOwn(calls[1].body, 'space_ids'), false);
});
