import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { hookEvents, hookOutput, processHook } from '../../src/adapters/_shared/hooks.ts';
import { Bridge, type Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';
import { apply } from '../../src/adapters/deepseek-harness/extension/index.ts';
import type { AgentEvent, EventResult } from '../../src/adapters/types.ts';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import { createPlugin as openCodeV2 } from '../../src/adapters/opencode-v2/extension/index.ts';
import { createPlugin as clinePlugin } from '../../src/adapters/cline-cli/extension/index.ts';
import piExtension from '../../src/adapters/pi/extension/index.ts';

const recall = '个人记忆\nPERSONAL_RECALL\n\n项目记忆\nPROJECT_RECALL';
const token = 'private-create-token';
const legacyIdentifiers = '项目记忆查询调用标识（覆盖此前标识）：\nsession-id: private-session\nconversation-id: private-turn';
const legacyCreation = `MemOS 本轮空间操作身份\ncreate-context: ${token}\nMEMOS_PM_BIND_CONTEXT=${token}`;
const forbidden = /private-(?:session|turn|create-token)|session-id:|conversation-id:|create-context:|MEMOS_PM_(?:BIND_CONTEXT|SESSION_ID|CONVERSATION_ID)|项目记忆查询调用标识|本轮空间操作身份/;
const visible = (value: unknown) => assert.doesNotMatch(JSON.stringify(value) ?? '', forbidden);

function transport() {
    const send: Send = Object.assign(async (event: AgentEvent): Promise<EventResult> => ({
        sessionId: 'private-session', conversationId: event.turnKey ?? event.nativeTurnId ?? 'private-turn',
        overview: 'STARTUP_OVERVIEW', identifiers: legacyIdentifiers, context: recall,
        retrieval: { status: 'FOUND', content: recall },
    } as EventResult), {
        activation: async () => true,
        // Older services may still return this removed text field. Adapters must ignore it.
        createContext: async () => ({ createContext: token, createIdentifiers: legacyCreation }),
    });
    return send;
}

for (const agent of Object.keys(hookEvents)) test(`${agent}: memory hooks respect the host delivery policy and never expose routing identities`, async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-no-model-identities-'));
    t.after(() => rm(home, { recursive: true, force: true }));
    const transcript = join(home, 'source.jsonl');
    await writeFile(transcript, JSON.stringify({ type: 'user', sessionId: 'native', uuid: 'user', promptId: 'user',
        message: { role: 'user', content: 'business question' } }));
    const send = transport();
    const input = { session_id: 'native', sessionId: 'native', conversation_id: 'native', cwd: home,
        turn_id: 'user', timestamp: 1796875200000, prompt: 'business question', transcript_path: transcript };
    const start = agent === 'cursor-cli' || agent === 'copilot-cli' ? 'sessionStart' : 'SessionStart';
    const submit = agent === 'cursor-cli' ? 'beforeSubmitPrompt' : agent === 'copilot-cli' ? 'userPromptTransformed'
        : agent!.startsWith('antigravity-') ? 'PreInvocation' : 'UserPromptSubmit';
    for (const hook_event_name of [start, submit, 'PostToolUse']) {
        const output = await processHook(agent, { ...input, hook_event_name }, { request: send, env: { HOME: home } });
        visible(output);
        if (agent === 'grok-build') assert.equal(output, '');
        else if (hook_event_name === submit) assert.match(JSON.stringify(output), /PERSONAL_RECALL[\s\S]*PROJECT_RECALL/);
    }
    send.activation = async () => false;
    visible(await processHook(agent, { ...input, hook_event_name: submit }, { request: send, env: { HOME: home } }));
});

for (const agent of ['cursor-cli', 'grok-build']) test(`${agent}: tool callbacks never rewrite shell commands with identities`, () => {
    const result: EventResult & { identifiers: string } = { sessionId: 'private-session', conversationId: 'private-turn', overview: '', identifiers: legacyIdentifiers, context: recall };
    for (const command of ['memos search question', 'memos space create', 'memos add --text material']) {
        const output = hookOutput(agent, 'PreToolUse', result, { tool_name: 'Shell', tool_input: { command } });
        visible(output);
        assert.doesNotMatch(JSON.stringify(output), /updated[_I]nput|export /);
    }
});

for (const agent of ['opencode-v1', 'opencode-v2', 'kilo-cli', 'pi', 'cline-cli', 'deepseek-harness']) {
    test(`${agent}: shared model context excludes legacy identity text while retaining the private token`, async () => {
        const send = transport(), bridge = new Bridge(agent, '/fixture', send);
        await bridge.start('native');
        await bridge.turn('native', 'user', [], 'business question');
        for (const context of [bridge.context('native'), bridge.historyContext('native')]) {
            visible(context);
            assert.match(context, /PERSONAL_RECALL[\s\S]*PROJECT_RECALL/);
        }
        assert.equal(bridge.creationContexts.get('native')?.createContext, token);
        send.activation = async () => false;
        const inactive = await bridge.dispatch('native', 'trace-available');
        visible(inactive.context);
    });
}

for (const agent of ['opencode-v1', 'kilo-cli']) test(`${agent}: the native system transform excludes private routing metadata`, async () => {
    const hooks = await createHooks({ directory: '/fixture' }, transport(), agent);
    await hooks['chat.message']({ sessionID: 'native' }, { message: { id: 'user', role: 'user' }, parts: [{ type: 'text', text: 'question' }] });
    const output = { system: [] as string[] };
    await hooks['experimental.chat.system.transform']({ sessionID: 'native' }, output);
    visible(output);
    assert.match(output.system.join('\n'), /PERSONAL_RECALL[\s\S]*PROJECT_RECALL/);
});

test('OpenCode v2 native context callback contains only memory content', async () => {
    const handlers = new Map<string, (...args: any[]) => any>();
    const cleanup = await openCodeV2(transport()).setup({ location: { directory: '/fixture' },
        session: { async hook(name, handler) { handlers.set(name, handler); return { async dispose() {} }; } },
        event: { async *subscribe() {} } });
    try {
        await handlers.get('prompt')!({ sessionID: 'native', messageID: 'user', prompt: [{ type: 'text', text: 'question' }] });
        const output = { sessionID: 'native', system: [] as any[] };
        await handlers.get('context')!(output);
        visible(output.system);
        assert.match(JSON.stringify(output.system), /PERSONAL_RECALL[\s\S]*PROJECT_RECALL/);
    } finally { await cleanup(); }
});

test('Pi native before-agent carrier contains only memory content', async () => {
    const handlers = new Map<string, (...args: any[]) => any>();
    piExtension({ on(name, handler) { handlers.set(name, handler); } }, transport());
    const ctx = { cwd: '/fixture', sessionManager: { getSessionId: () => 'native', getEntries: () => [] } };
    await handlers.get('input')!({ source: 'user', text: 'question' }, ctx);
    const output = await handlers.get('before_agent_start')!({}, ctx);
    visible(output);
    assert.match(output.message.content, /PERSONAL_RECALL[\s\S]*PROJECT_RECALL/);
});

test('Cline native before-run carrier contains only memory content', async () => {
    const plugin = clinePlugin(transport());
    plugin.setup({ registerTool() {} }, { session: { sessionId: 'native' }, cwd: '/fixture' });
    const snapshot = { agentId: 'agent', runId: 'run', messages: [{ id: 'user', role: 'user', content: [{ type: 'text', text: 'question' }] }] };
    const output = await plugin.hooks.beforeRun({ snapshot });
    visible(output);
    assert.match(output.appendContext!, /PERSONAL_RECALL[\s\S]*PROJECT_RECALL/);
});

test('DSH system provider emits retrieval or a generic unavailable message without identity instructions', async () => {
    const send = transport(), handlers = new Map<string, (...args: any[]) => any>();
    let unavailable = false;
    send.activation = async () => { if (unavailable) throw new Error('unavailable'); return true; };
    let provider: any;
    apply({ tools: { register() { return () => {}; } }, on(name, handler) { handlers.set(name, handler); return () => {}; }, effect() {},
        systemPrompt: { context(value) { provider = value; return () => {}; } } }, {}, send);
    const agent = { session: { id: 'native', header: { cwd: '/fixture' } } };
    const payload = { agent, messages: [{ id: 'user', role: 'user', source: { kind: 'user' }, content: 'business question' }] };
    await handlers.get('agent/pre-step')!(payload, async () => ({}));
    visible(provider.text({ agent }));
    assert.match(provider.text({ agent }), /PERSONAL_RECALL[\s\S]*PROJECT_RECALL/);
    unavailable = true;
    await handlers.get('agent/pre-step')!({ ...payload, messages: [{ ...payload.messages[0], id: 'next-user' }] }, async () => ({}));
    visible(provider.text({ agent }));
    assert.match(provider.text({ agent }), /Memory retrieval is temporarily unavailable/);
});
