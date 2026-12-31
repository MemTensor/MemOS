import test from 'node:test';
import assert from 'node:assert/strict';
import { Bridge, type Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';
import piExtension from '../../src/adapters/pi/extension/index.ts';

function deferred() {
    let resolve!: () => void;
    const promise = new Promise<void>(done => { resolve = done; });
    return { promise, resolve };
}

for (const changed of [false, true]) test(`overview acknowledgement racing an observation preserves ${changed ? 'changed content pending' : 'successful delivery'}`, async () => {
    const pending = deferred(), entered = deferred();
    let content = 'STARTUP_OVERVIEW', acknowledgements = 0;
    const send: Send = async () => ({ sessionId: 'local', conversationId: null, overview: content, context: '' });
    send.activation = async () => true;
    send.delivered = async () => { acknowledgements++; entered.resolve(); await pending.promise; };
    const bridge = new Bridge('pi', '/fixture', send);
    await bridge.start('native');
    const delivery = bridge.delivered('native');
    await entered.promise;
    if (changed) content = 'REPLACEMENT_OVERVIEW';
    await bridge.dispatch('native', 'trace-available');
    pending.resolve();
    await delivery;
    assert.equal(bridge.pendingOverview('native'), changed ? 'REPLACEMENT_OVERVIEW' : '');
    await bridge.delivered('native');
    assert.equal(acknowledgements, changed ? 2 : 1);
});

test('an old acknowledgement cannot mark a newly started lifecycle as delivered', async () => {
    const pending = deferred(), entered = deferred();
    const send: Send = async () => ({ sessionId: 'local', conversationId: null, overview: 'SAME_OVERVIEW', context: '' });
    send.activation = async () => true;
    send.delivered = async () => { entered.resolve(); await pending.promise; };
    const bridge = new Bridge('pi', '/fixture', send);
    await bridge.start('native');
    const delivery = bridge.delivered('native');
    await entered.promise;
    await bridge.start('native');
    pending.resolve();
    await delivery;
    assert.equal(bridge.pendingOverview('native'), 'SAME_OVERVIEW');
});

test('Pi returns prepared context during an acknowledgement outage and retries confirmation later', async () => {
    const handlers = new Map<string, (...args: any[]) => Promise<any>>();
    let attempts = 0;
    const send: Send = async event => ({ sessionId: 'local', conversationId: event.turnKey ?? null,
        overview: 'STARTUP_OVERVIEW', context: '', ...(event.event === 'turn-start' ? { retrieval: { status: 'FOUND', content: 'CURRENT_RECALL' } } : {}),
    });
    send.activation = async () => true;
    send.delivered = async () => { if (++attempts === 1) throw new Error('temporary ACK outage'); };
    piExtension({ on(name, handler) { handlers.set(name, handler); } }, send);
    const ctx = { cwd: '/fixture', sessionManager: { getSessionId: () => 'native', getEntries: () => [] } };
    await handlers.get('session_start')!({}, ctx);
    await handlers.get('input')!({ source: 'user', text: 'question' }, ctx);
    const first = await handlers.get('before_agent_start')!({}, ctx);
    assert.match(first.message.content, /STARTUP_OVERVIEW/);
    assert.match(first.message.content, /CURRENT_RECALL/);
    assert.equal(attempts, 1);
    await handlers.get('input')!({ source: 'user', text: 'next question' }, ctx);
    const second = await handlers.get('before_agent_start')!({}, ctx);
    assert.doesNotMatch(second.message.content, /STARTUP_OVERVIEW/);
    assert.match(second.message.content, /CURRENT_RECALL/);
    assert.equal(attempts, 2);
});
