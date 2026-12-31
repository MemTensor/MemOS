import test from 'node:test';
import assert from 'node:assert/strict';
import { appendFile, mkdir, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { codexProject, PluginService } from '../helpers/configured-service.ts';

test('slow leading readers leave Prime, Copilot and Codex polling successive native turns exactly once', { timeout: 25000 }, async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-polling-'));
    const cwd = join(home, 'project'), sessions = join(home, '.prime/agent/sessions'), sources = join(home, 'sessions');
    const prime = join(sessions, 'prime.jsonl'), copilot = join(home, 'events.jsonl'), codex = join(sources, 'rollout-codex.jsonl');
    for (const dir of [cwd, sessions, sources]) await mkdir(dir, {recursive:true});
    const service = new PluginService(join(home, 'data'), {home, codexRoots:[sources]});
    t.after(async () => { await service.stop(); await rm(home, {recursive:true, force:true}); });
    const {store} = service;
    const project = codexProject(store, cwd, ['codex']);
    const agents = ['codex-cli', 'copilot-cli', 'prime-agent'];
    for (const agent of agents) {
        store.bindProject('project', cwd, 'space', service.config.value.baseUrl, agent, '', false, agent === 'codex-cli' ? project : undefined);
    }
    service.prime.readStatus = async () => [{sessionId:'prime', sessionFile:prime, cwd, activity:'idle',
        isSessionActive:false, isStreaming:false, isCompacting:false, sessionActions:{queuedCount:0, steering:[], followUps:[]}}];
    // Both readers finish before the next tick but take longer than the interactive queue deadline.
    const claude = t.mock.method(service.claude, 'flush', () => delay(350));
    const cursor = t.mock.method(service.cursor, 'flush', () => delay(350));

    const identity = {agentType:'copilot-cli', nativeSessionId:'copilot', cwd};
    const session = store.registerSession(identity);
    const append = (path:string, ...rows:object[]) => appendFile(path, rows.map(row => JSON.stringify(row)).join('\n') + '\n');
    let seq = 0;
    const event = (type:string, data:object, timestamp:string) => {
        const parentId = seq ? String(seq) : null;
        return {type, data, timestamp, parentId, id:String(++seq)};
    };
    const started = new Date().toISOString();
    await append(prime, {type:'session', id:'prime', cwd, rlmDepth:0});
    await append(copilot, event('session.start', {sessionId:'copilot', context:{cwd}}, started));
    await append(codex, {type:'session_meta', payload:{id:'codex', cwd, source:'cli'}, ordinal:0, timestamp:started});

    const expected: string[][] = [];
    for (const turn of ['first', 'second']) {
        const now = Date.now(), user = new Date(now + 1).toISOString(), answer = new Date(now + 2).toISOString();
        const question = 'question ' + turn, reply = 'answer ' + turn;
        await append(prime,
            {type:'message', id:turn, parentId:turn === 'first' ? null : 'first-a', timestamp:user,
                message:{role:'user', content:[{type:'text', text:question}]}},
            {type:'message', id:turn+'-a', parentId:turn, timestamp:answer,
                message:{role:'assistant', content:[{type:'text', text:reply}], stopReason:'stop'}});
        const submit = {hookType:'userPromptTransformed', hookInvocationId:turn};
        const stop = {hookType:'agentStop', hookInvocationId:turn+'-stop'};
        const input = {sessionId:'copilot', cwd, timestamp:now, prompt:question, turnId:turn};
        await append(copilot,
            event('hook.start', {...submit, input}, user), event('hook.end', {...submit, success:true, output:{}}, user),
            event('user.message', {content:question, messageId:turn}, user),
            event('assistant.turn_start', {turnId:turn}, user),
            event('assistant.message', {content:reply, messageId:turn+'-a', originatingMessageId:turn, turnId:turn, toolRequests:[]}, answer),
            event('assistant.turn_end', {turnId:turn}, answer),
            event('hook.start', {...stop, input:{sessionId:'copilot', timestamp:now+3}}, answer),
            event('hook.end', {...stop, success:true}, answer));
        // Copilot registers a turn at submission and queues its completion for the poller.
        store.startTurn(session.id, turn);
        assert.ok(service.copilot.enqueue({...identity, event:'trace-available', raw:{hook_event_name:'agentStop',
            hookInvocationId:stop.hookInvocationId, timestamp:now+3, createdAt:answer, transcriptPath:copilot}}));
        const base = turn === 'first' ? 0 : 4;
        await append(codex,
            {type:'event_msg', ordinal:base+1, timestamp:user, payload:{type:'task_started', turn_id:turn, root_turn_id:turn}},
            {type:'response_item', ordinal:base+2, timestamp:user, payload:{type:'message', id:turn+'-u', role:'user', content:question}},
            {type:'response_item', ordinal:base+3, timestamp:answer, payload:{type:'message', id:turn+'-a', role:'assistant', phase:'final_answer', content:reply}},
            {type:'event_msg', ordinal:base+4, timestamp:answer, payload:{type:'task_complete', turn_id:turn}});

        if (turn === 'first') service.start();
        expected.push(['user', question, user], ['assistant', reply, answer]);
        await t.waitFor(() => {
            for (const agent of agents) {
                const rows = store.rows('SELECT message FROM traces JOIN sessions ON sessions.id=traces.sessionId WHERE agentType=? ORDER BY traces.id', agent);
                assert.deepEqual(rows.map(row => {
                    const {role, content, chat_time} = JSON.parse(String(row.message));
                    return [role, content, chat_time];
                }), agent === 'prime-agent' ? expected.map(([role, text, time]) => [role, [{type:'text', text}], time]) : expected, agent);
            }
            assert.equal(store.rows('SELECT * FROM copilot_receipts').length, 0);
        }, {timeout:9500, interval:100});
    }
    assert.ok(claude.mock.callCount() >= 2 && cursor.mock.callCount() >= 2);
});
