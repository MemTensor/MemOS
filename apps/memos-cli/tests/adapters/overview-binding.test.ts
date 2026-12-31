import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { accountSpaces, PluginService } from '../helpers/configured-service.ts';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import { createPlugin } from '../../src/adapters/opencode-v2/extension/index.ts';
import type { Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';

for (const agentType of ['opencode-v1', 'opencode-v2']) test(`${agentType} projects overview through current bindings before each model request`, async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-overview-binding-'));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-key' }); accountSpaces(service, 'A','B','C');
    const project = service.store.bindProject('Project', home, 'A', service.config.value.baseUrl, agentType);
    service.store.bind(project.scopeId, 'B', service.config.value.baseUrl);
    let overviewCalls = 0;
    service.cloud.call = async (endpoint, body: any) => {
        assert.equal(endpoint, 'get/memory', 'binding revalidation must not initiate a cloud search');
        overviewCalls++;
        return { topic_detail_list: [{ id: 'topic', topic_summary: `SPACE_${body.space_id}_CONTENT` }] } as any;
    };
    const send: Send = event => service.event(event);
    send.activation = (agentType, cwd, nativeSessionId) => service.activation({ agentType, cwd, nativeSessionId });
    send.createContext = identity => service.createContext(identity);
    send.delivered = async (sessionId, identity) => { service.markContextDelivered(sessionId ? { sessionId } : identity); };
    let start!: () => Promise<void>, transform!: () => Promise<string>;
    if (agentType === 'opencode-v1') {
        const hooks = await createHooks({ directory: home }, send);
        start = async () => { await hooks.event({ event: { type: 'session.created', properties: { info: { id: 'native' } } } }); };
        transform = async () => {
            const output = { system: [] as string[] };
            await hooks['experimental.chat.system.transform']({ sessionID: 'native' }, output);
            return output.system.join('\n');
        };
    } else {
        const callbacks = new Map<string, (input: any) => Promise<void> | void>();
        let publish!: (value: any) => void;
        const created = new Promise<any>(resolve => { publish = resolve; });
        const cleanup = await createPlugin(send).setup({ location: { directory: home },
            session: { hook: async (name, callback) => { callbacks.set(name, callback); return { dispose: async () => {} }; } },
            event: { subscribe: () => ({ async *[Symbol.asyncIterator]() { yield await created; } }) },
        });
        t.after(cleanup);
        start = async () => {
            publish({ type: 'session.created', data: { sessionID: 'native' } });
            await t.waitFor(() => assert.equal(overviewCalls, 2));
        };
        transform = async () => {
            const input = { sessionID: 'native', system: [] as any[] };
            await callbacks.get('context')!(input);
            return input.system.map(item => item.text).join('\n');
        };
    }
    await start();
    assert.match(await transform(), /SPACE_A_CONTENT[\s\S]*SPACE_B_CONTENT/);
    assert.equal(service.store.rows('SELECT id FROM sessions').length, 0, 'a model context read must not create a business turn');
    await send({ agentType, nativeSessionId: 'native', cwd: home, event: 'turn-start', turnKey: 'user-1' });
    service.store.unbind(project.scopeId, 'A');
    const reduced = await transform();
    assert.doesNotMatch(reduced, /SPACE_A_CONTENT/);
    assert.match(reduced, /SPACE_B_CONTENT/);
    service.store.unbind(project.scopeId, 'B');
    service.store.bind(project.scopeId, 'C', service.config.value.baseUrl);
    const replaced = await transform();
    assert.doesNotMatch(replaced, /SPACE_[AB]_CONTENT/);
    const boundAt = String(service.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND spaceId=?', project.scopeId, 'C')!.boundAt);
    service.store.saveProjectOverview(project.scopeId, service.store.connectionId(), 'C', boundAt, '- SPACE_C_CONTENT');
    const cached = await transform();
    assert.match(cached, /SPACE_C_CONTENT/);
    assert.doesNotMatch(cached, /SPACE_[AB]_CONTENT/);
    assert.equal(overviewCalls, 2, 'ordinary context callbacks only project the SQLite cache');
});
