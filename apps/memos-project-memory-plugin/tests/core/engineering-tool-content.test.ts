import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { cloudMessages } from '../../src/cloud/message-ids.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import { uploadTokens } from '../../src/cloud/upload-capacity.ts';
import { requestBodyBytes } from '../../src/cloud/protocol.ts';
import { CloudClient } from '../../src/cloud/client.ts';
import { PersonalCloud } from '../../src/cloud/personal.ts';
import type { Configuration } from '../../src/config/config.ts';
import type { Message } from '../../src/adapters/types.ts';

const call = { id: 'fixture-call', type: 'function', function: { name: 'bash', arguments: '{"command":"pwd"}' } };
const time = '2026-12-09T03:46:41.627Z';
// Sanitized shape of the deduplicated a00013a9 failed batch, without user data.
function failedBatch(): Message[] {
    return [
        { id: 'question', role: 'user', content: 'KEEP_QUESTION', chat_time: time },
        { id: 'reasoning', role: 'assistant', content: 'KEEP_REASONING', chat_time: time },
        { id: 'call', role: 'assistant', content: '', tool_calls: [structuredClone(call)], chat_time: time },
        { id: 'result', role: 'tool', content: 'KEEP_RESULT', tool_call_id: call.id, chat_time: time },
        { id: 'answer', role: 'assistant', content: 'KEEP_FINAL_REASONING\n\nKEEP_ANSWER', chat_time: time },
    ];
}

test('failed batch gets array content for the single tool call while all source evidence stays intact', () => {
    const messages = failedBatch(), before = structuredClone(messages);
    const request = messageRequest('user', { id: 'session', agentType: 'deepseek-harness' }, 'space', messages);
    assert.deepEqual(request.messages, before.map((message, index) => index === 2 ? { ...message, content: [] } : message));
    assert.equal(request.messages.flatMap(message => message.tool_calls ?? [])
        .filter(value => value !== null && typeof value === 'object' && 'id' in value && value.id === call.id).length, 1);
    assert.equal(request.messages.filter(message => message.tool_call_id === call.id).length, 1);
    assert.deepEqual(messages, before);
    assert.equal(requestBodyBytes(request), Buffer.byteLength(JSON.stringify(request)));
    assert.deepEqual(cloudMessages(request.messages), request.messages, 'reprojection is idempotent');
});

test('tool-call prose is wrapped losslessly and existing content arrays and other messages stay intact', () => {
    const prose = '  KEEP_REASONING\n\nKEEP_BODY\n';
    const messages = [
        { role: 'assistant', content: prose, tool_calls: [call], reasoning_content: 'KEEP_SEPARATE_REASONING' },
        { role: 'assistant', content: [{ type: 'text', text: prose }], tool_calls: [call] },
        { role: 'assistant', content: [], tool_calls: [call] },
        { role: 'assistant', content: 'plain', tool_calls: [] },
        { role: 'tool', content: 'KEEP_RESULT', tool_call_id: call.id },
        { role: 'user', content: 'KEEP_QUESTION' },
    ];
    const before = structuredClone(messages), wire = cloudMessages(messages);
    assert.deepEqual(wire[0], { ...before[0], content: [{ type: 'text', text: prose }] });
    assert.deepEqual(wire.slice(1), before.slice(1));
    assert.deepEqual(messages, before);
});

test('tool-call-only inputs without content also use the engineering content array', () => {
    const messages = [{ role: 'assistant', tool_calls: [call] },
        { role: 'assistant', content: null, tool_calls: [call] }];
    const before = structuredClone(messages);
    assert.deepEqual(cloudMessages(messages), before.map(message => ({ ...message, content: [] })));
    assert.deepEqual(messages, before);
});

test('project and personal HTTP uploads both deliver tool calls with array content', async t => {
    const received: Record<string, any>[] = [];
    const server = createServer(async (req, res) => {
        let raw = ''; for await (const part of req) raw += part;
        received.push(JSON.parse(raw));
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ code: 0, data: { success: true, task_id: 'receipt', status: 'running' } }));
    });
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    t.after(() => new Promise<void>(resolve => server.close(() => resolve())));
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    const config = { value: { baseUrl: `http://127.0.0.1:${address.port}/api/openmem/v1`,
        apiKey: 'fixture-key', authMode: 'token' } } as Configuration;
    const project = new CloudClient(config), personal = new PersonalCloud(config);
    t.after(() => { project.close(); personal.close(); });
    const messages = failedBatch();
    messages[3]!.content = '';
    const before = structuredClone(messages);
    await project.call('add/message', messageRequest('user', { id: 'session', agentType: 'deepseek-harness' }, 'space', messages));
    assert.equal((await personal.execute('add', { messages, conversation_id: 'session', async_mode: true })).ok, true);
    assert.equal(received.length, 2);
    for (const body of received) {
        assert.deepEqual(body.messages, before.map((message, index) => {
            if (index === 2) return { ...message, content: [] };
            if (index === 3) return { ...message, content: [{ type: 'text', text: '**' }] };
            return message;
        }));
        assert.equal(body.async_mode, true);
    }
    assert.deepEqual(messages, before);
});


test('empty native tool returns use a temporary placeholder only in the upload body', () => {
    const emptyBodies = ['', ' \n', [], [{ type: 'text', text: '' }], [{ type: 'text', text: '  ' }]];
    for (const content of emptyBodies) {
        const messages: Message[] = [
            { id: 'call', role: 'assistant', content: '', tool_calls: [call], chat_time: time },
            { id: 'empty-result', role: 'tool', content, tool_call_id: call.id, chat_time: time },
        ];
        const original = structuredClone(messages);
        const request = messageRequest('user', { id: 'session', agentType: 'codex-cli' }, 'space', messages);
        assert.deepEqual(request.messages[1], { ...original[1], content: [{ type: 'text', text: '**' }] });
        assert.deepEqual(request.messages[0]!.tool_calls, original[0]!.tool_calls);
        assert.deepEqual(messages, original);
        assert.deepEqual(cloudMessages(request.messages), request.messages);
        assert.equal(uploadTokens(messages), uploadTokens(request.messages));
        assert.equal(uploadTokens([messages[1]!]), 1, 'the placeholder is included in the packing budget');
    }
});
