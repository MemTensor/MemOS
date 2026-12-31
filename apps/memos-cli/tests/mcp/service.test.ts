import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { resolveMcpContext } from '../../src/mcp/context.ts';
import { run } from '../../src/cli/run.ts';
import { nativeMemos } from '../../src/adapters/_shared/native-memos-tool.ts';
import { personalMemory } from '../../src/server/personal.ts';
async function fixture(t: test.TestContext) {
    const home = await mkdtemp('/tmp/memos-eight-tools-');
    const calls: Array<{
        path: string;
        body: any;
    }> = [];
    let write = 0;
    let afterRead: (() => void) | undefined;
    let mode = '';
    const cloud = createServer(async (req, res) => {
        let content = '';
        for await (const chunk of req)
            content += chunk;
        const body = content ? JSON.parse(content) : {};
        calls.push({ path: req.url!, body });
        if (mode.startsWith('reject-')) {
            const status = Number(mode.slice(7));
            res.writeHead(status);
            res.end(JSON.stringify({code: status === 400 || status === 200 ? 40085 : 123, message: 'Memory ID does not exist fixture',data:{content:'hidden body'}}));
            return;
        }
        if ((mode === 'denied-source' && req.url!.endsWith('/get/message'))
            || (mode === 'deny-first-write' && req.url!.endsWith('/add/message') && calls.length === 1)) {
            res.writeHead(403);
            res.end('{}');
            return;
        }
        if (mode === 'disconnect-write' && req.url!.endsWith('/add/message')) {
            req.socket.destroy();
            return;
        }
        if (mode === 'fail-status' && req.url!.endsWith('/get/status')) {
            res.writeHead(503);
            res.end('{}');
            return;
        }
        let data: any;
        if (req.url!.includes('/v1/get/memory/')) {
            const id = decodeURIComponent(req.url!.split('/').at(-1)!);
            data = { id, space_id: id.startsWith('b-') ? 'B' : 'A', content: id.startsWith('b-') ? 'PRIVATE B' : 'project detail', sources: [{ conversation_id: 'external-source' }] };
        }
        else if (req.url!.endsWith('/search/memory'))
            data = { memory_detail_list: [{ memory: 'PERSONAL SECRET' }], project_detail_list: { topics: [{ id: 'a-topic', space_id: 'A', content: 'project answer' }, { id: 'b-topic', space_id: 'B', content: 'PRIVATE B' }], decisions: [], experiences: [], timelines: [], episodes: [], messages: [] } };
        else if (req.url!.endsWith('/get/memory'))
            data = body.topic_id ? { total: 1, entry_detail_list: [{ id: 'a-memory', space_id: 'A', content: 'entry' }] } : { total: 1, topic_detail_list: [{ id: 'a-topic', space_id: body.space_id, content: 'topic' }] };
        else if (req.url!.endsWith('/get/message'))
            data = { messages: [{ id: 'a-source', space_id: 'A', role: 'user', content: 'original', chat_time: '2026-12-10T10:00:00.123Z' }, { id: 'b-source', space_id: 'B', content: 'PRIVATE B' }] };
        else if (req.url!.endsWith('/add/message'))
            data = { success: true, task_id: 'task-' + (++write) };
        else if (req.url!.endsWith('/get/status'))
            data = { task_id: body.task_id, status: 'completed' };
        else {
            res.writeHead(404);
            res.end('{}');
            return;
        }
        if (mode === 'unscoped-source' && req.url!.endsWith('/get/message'))
            data = { message_detail_list: [{ role: 'user', content: 'cloud-authorized original', chat_time: '2026-12-10T10:00:00.123Z' }] };
        if (mode.startsWith('duplicates-') && req.url!.endsWith('/get/message'))
            data = { [mode.slice('duplicates-'.length)]: [
                { message_id:'a', chat_time:'2026-12-10T10:00:00.123Z', content:'[]' },
                { message_id:'a', chat_time:'2026-12-10T10:00:00.123Z', content:'first', space_id:'A' },
                { message_id:'a', chat_time:'2026-12-10T10:00:00.123Z', content:'copy', space_id:'B' },
                { message_id:'a', chat_time:'2026-12-10T10:00:00.124Z', content:'later' },
                { message_id:'b', chat_time:'2026-12-10T10:00:00.123Z', content:'another fragment' },
                { message_id:'a', chat_time:'2026-12-10T10:00:00.123+00:00', content:'different spelling' },
                { id:1, chat_time:123, content:[] }, { id:1, chat_time:123, content:'' },
                { id:'1', chat_time:123, content:'string ID' }, { messageId:'1', chat_time:123, content:'copy' },
                { id:1, chat_time:'123', content:'string time' },
                { chat_time:123, content:'no ID' }, { chat_time:123, content:'no ID' },
                { message_id:'', chat_time:123 }, { message_id:'', chat_time:123 },
                { message_id:'a', content:'no time' }, { message_id:'a', content:'no time' },
                { message_id:'a', chat_time:'' }, { message_id:'a', chat_time:'' },
            ] };
        if (mode.startsWith('no-id-') && req.url!.endsWith('/get/message')) {
            const base = { role: 'assistant', chat_time: 123, content: 'same' };
            const call = (id: string, args: string) => ({ id, type: 'function', function: { name: 'run', arguments: args } });
            const tool = { ...base, role: 'tool', tool_call_id: 'a', content: [{ type: 'text', text: 'out' }] };
            const assistant = { ...base, tool_calls: [call('a', '{}')] };
            const empty = { ...base, content: '[]' };
            data = { [mode.slice('no-id-'.length)]: [
                { ...base, space_id:'A' }, { ...base, space_id:'B' },
                { ...base, role:'user' }, { ...base, chat_time:'123' }, { ...base, content:'same ' },
                { ...base, message_id:'real' }, { ...base, conversation_id:'other' },
                assistant, assistant, { ...base, tool_calls:[call('b','{}')] },
                { ...base, tool_calls:[call('a','{"x":1}')] }, { ...assistant, content:'' }, { ...assistant, content:'' },
                tool, { ...tool, space_id:'B' }, { ...tool, tool_call_id:'b' }, { ...tool, content:'other' },
                empty, empty, { ...base, chat_time:null }, { ...base, chat_time:null },
                { ...base, reasoning_content:'different reasoning' }, { ...base, message_id:'', id:'another' },
                { ...base, role:undefined }, { ...base, role:undefined }, { ...base, content:'same ' },
                { ...assistant, tool_calls:[call('a','{"x":1}')] }, { ...base, role_id:'other-agent' },
            ].map((row, index) => ({ ...row, create_time:index })) };
        }
        if (mode === 'nested-source' && req.url!.endsWith('/get/message')) {
            const wrap = (text:string) => JSON.stringify([{type:'text',text,file:null,image_url:null}]);
            const nested = JSON.stringify({ok:true,status:'OK',data:{conversation_id:'inner',messages:[{content:'ORIGINAL_RESULT'}]},error:null});
            const cli = JSON.stringify({ok:true,status:'SUCCESS',data:{code:0,data:{message_detail_list:[{content:'CLI_RESULT'}]}},error:null});
            data = { message_detail_list: [
                {role:'assistant',message_id:'one-a',content:wrap(nested),chat_time:'one'},
                {role:'assistant',content:wrap(wrap(nested).slice(0,-15)),chat_time:'two'},
                {role:'assistant',content:wrap(cli),chat_time:'three'},
                {role:'assistant',content:wrap('{"messages":[1]}'),chat_time:'four'},
                {role:'user',content:nested,chat_time:'five'},
                {role:'assistant',message_id:'one-b',content:wrap(nested),chat_time:'one'}
            ] };
        }
        if (mode === 'empty-source' && req.url!.endsWith('/get/message'))
            data = { message_detail_list: [] };
        if (mode === 'missing-source' && req.url!.endsWith('/get/message'))
            data = {};
        if (req.url!.endsWith('/get/status')) {
            if (mode.startsWith('task-')) data.status = mode.slice(5);
            if (mode === 'wrong-task') data.task_id = 'unrelated';
            if (mode === 'wrong-space') data.space_id = 'unrelated';
            if (mode === 'bad-topics') data.memory_views = { project: { memory_ids: [null] } };
            if (mode === 'status-metadata') {
                delete data.task_id;
                data.memory_views = { project: { memory_ids: ['topic-1'] } };
                res.end(JSON.stringify({ code: 0, message: 'cloud response', request_id: 'req-1', data }));
                return;
            }
        }
        if (mode === 'nested-search') data.project_detail_list.decisions = [{
            id:'visible', space_id:'A', content:'kept', sources:[{space_id:'B',conversation_id:'foreign-source'}],
            conflicts:[{space_id:'B',content:'foreign-conflict'},{content:'local-conflict'}],
        }];
        if (mode === 'personal-detail') data = {memory_id:'personal::record', memory:'personal fact'};
        if (mode === 'wrong-id') data.id = 'unexpected';
        if (mode === 'no-owner') delete data.space_id;
        if (mode === 'foreign-page' && data.entry_detail_list) data.entry_detail_list[0].space_id = 'B';
        afterRead?.();
        afterRead = undefined;
        res.setHeader('content-type', 'application/json');
        res.end(JSON.stringify({ code: 0, data }));
    });
    cloud.listen(0, '127.0.0.1');
    await once(cloud, 'listening');
    const ca = cloud.address();
    assert.ok(ca && typeof ca !== 'string');
    let service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    service.configure({ apiKey: 'fixture', baseUrl: `http://127.0.0.1:${ca.port}/api/openmem/v1` });
    const { scopeId } = service.store.bindProject('project', home, 'A', service.config.value.baseUrl, 'qwen-code');
    const identity = { agentType: 'qwen-code', nativeSessionId: 'native', nativeTurnId: 'turn', cwd: home, event: 'turn-start' as const };
    const { createContext: token, mcpContext } = await service.createContext(identity);
    const session = service.store.registerSession(identity);
    service.store.startTurn(session.id, 'turn');
    let local = createLocalServer(service);
    local.listen(0, '127.0.0.1');
    await once(local, 'listening');
    const request = async <T>(path:string,body:unknown,headers?: Record<string,string>) => {
        const a = local.address();
        assert.ok(a && typeof a !== 'string');
        const res = await fetch(`http://127.0.0.1:${a.port}${path}`, { method:'POST',headers:{'content-type':'application/json',...headers},body:JSON.stringify(body) });
        return await res.json() as T;
    };
    const call = (name:string,args:unknown = {},context=mcpContext) => request<any>('/api/mcp',{name,arguments:args,context});
    const cli = (...args:string[]) => run(args,request,{MEMOS_PM_BIND_CONTEXT:token});
    t.after(async () => { await new Promise<void>(done => local.close(() => done())); await service.stop(); await new Promise<void>(done => cloud.close(() => done())); await rm(home, { recursive: true, force: true }); });
    const address = local.address();
    assert.ok(address && typeof address !== 'string');
    return { request, localUrl: 'http://127.0.0.1:' + address.port, mode(value: string) { mode = value; }, get service() { return service; }, calls, call, cli, token, mcpContext, identity, home, scopeId, session,
        afterRead(fn: () => void) { afterRead = fn; },
        async restart() { await new Promise<void>(done => local.close(() => done())); await service.stop(); service = new PluginService(join(home, 'data'), { home, codexRoots: [] }); local = createLocalServer(service); local.listen(0, '127.0.0.1'); await once(local, 'listening'); },
    };
}
test('legacy Cursor hooks and stdio authenticate all eight tools without exposing private identity', async t => {
    const f = await fixture(t);
    const agent = 'cursor-cli', session = 'cursor-session', turn = 'cursor-turn';
    f.service.store.bindProject('project', f.home, 'A', f.service.config.value.baseUrl, agent);
    const env = { ...process.env, HOME: f.home, MEMOS_PM_URL: f.localUrl };
    const invoke = async (entry: string, args: string[], input: unknown) => {
        const child = spawn(process.execPath, [fileURLToPath(new URL('../../src/' + entry, import.meta.url)), ...args], { env, cwd: f.home });
        const done = once(child, 'close');
        let output = '', error = '';
        child.stdout.on('data', b => output += b);
        child.stderr.on('data', b => error += b);
        child.stdin.end(JSON.stringify(input) + '\n');
        assert.equal((await done)[0], 0, error);
        return output ? JSON.parse(output) : {};
    };
    const transcript = join(f.home, 'cursor.jsonl');
    await writeFile(transcript, '');
    const hook = (event: string, extra: Record<string, unknown>) => invoke('adapters/cursor-cli/index.ts', [event], {
        conversation_id: session, generation_id: turn, workspace_roots: [f.home], transcript_path: transcript, hook_event_name: event, ...extra,
    });
    const wire = (name: string, args: unknown, meta?: unknown) => invoke('mcp/server.ts', ['--agent', agent],
        { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name, arguments: args, _meta: meta } });
    const timestamp = new Date().toISOString();
    await hook('beforeSubmitPrompt', { prompt: 'test tools', timestamp });
    const denied = await wire('list_topics', {});
    assert.equal(denied.result.structuredContent.status, 'CONTEXT_MISSING');
    let seq = 0;
    const call = async (name: string, args: Record<string, unknown>) => {
        const id = 'hook-' + ++seq;
        const raw = { tool_name: 'MCP:' + name, tool_input: args, tool_use_id: id };
        const pre = await hook('preToolUse', raw);
        assert.equal(pre.permission, 'allow');
        assert.ok(pre.updated_input, 'missing Cursor identity for ' + name);
        assert.doesNotMatch(JSON.stringify(pre.updated_input), /cursor-session|cursor-turn|mcp\./);
        const forwarded = { ...args, ...pre.updated_input };
        await hook('beforeMCPExecution', { tool_name: name, tool_input: JSON.stringify(forwarded), tool_use_id: id, mcp_server_name: 'memos' });
        if (seq === 1) {
            const foreign = await invoke('mcp/server.ts', ['--agent', 'grok-build'], {
                jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name, arguments: forwarded },
            });
            assert.equal(foreign.result.structuredContent.status, 'INVALID_INPUT');
        }
        const reply = (await wire(name, forwarded, seq % 2 ? { progressToken: seq } : undefined)).result;
        const result = reply.structuredContent;
        if (name === 'get_task_status') assert.deepEqual(JSON.parse(reply.content[0].text), result);
        assert.equal(result.ok, true, name + ': ' + JSON.stringify(result));
        if (name === 'add_materials') assert.equal((await wire(name, forwarded)).result.structuredContent.status, 'CONTEXT_MISSING');
        await hook('postToolUse', { ...raw, tool_input: forwarded, tool_output: JSON.stringify(result), timestamp: new Date().toISOString() });
        return result;
    };
    assert.match((await call('search_project_memory', { query: 'project' })).data.content, /project answer/);
    assert.equal((await call('list_topics', {})).data.topic_detail_list[0].id, 'a-topic');
    assert.equal((await call('list_memories', { topic_id: 'a-topic', type: 'decision' })).data.entry_detail_list[0].id, 'a-memory');
    assert.equal((await call('get_memory', { memory_id: 'a-memory' })).data.content, 'project detail');
    assert.equal((await call('get_source_messages', { conversation_id: 'external-source' })).data.messages[0].chat_time, '2026-12-10T10:00:00.123Z');
    const material = await call('add_materials', { messages: [{ role: 'user', content: 'test', chat_time: timestamp }] });
    assert.equal(material.status, 'ACCEPTED');
    assert.equal((await call('add_conclusions', { conclusions: ['decision'] })).status, 'ACCEPTED');
    assert.equal((await call('get_task_status', { task_id: material.data.deliveries[0].taskId })).data.data.status, 'completed');
    assert.equal(f.calls.filter(c => c.path.endsWith('/add/message')).length, 2);
    assert.doesNotMatch(JSON.stringify(f.calls), /__memos_cursor_call/);
    const answerTime = new Date().toISOString();
    await writeFile(transcript, [{ role: 'user', timestamp, message: { content: 'test tools' } },
        { role: 'assistant', timestamp: answerTime, message: { content: 'done' } }, { type: 'turn_ended', status: 'success' }].map(row => JSON.stringify(row) + '\n').join(''));
    await hook('stop', { status: 'completed' });
    await f.service.sync();
    const traces = f.service.store.rows('SELECT message, raw FROM traces WHERE sessionId IN (SELECT id FROM sessions WHERE nativeSessionId=?)', session);
    assert.doesNotMatch(JSON.stringify(traces), /__memos_cursor_call/);
    const messages = traces.map(row => JSON.parse(String(row.message)));
    assert.equal(messages.find(m => m.role === 'user')?.chat_time, timestamp);
    assert.equal(messages.find(m => m.role === 'assistant' && !m.tool_calls)?.chat_time, answerTime);
});

test('all eight tools reach existing cloud clients with scoped structured results and original source time', async (t) => {
    const f = await fixture(t);
    const search = await f.call('search_project_memory', { query: 'same question' });
    assert.equal(search.ok, true, JSON.stringify(search));
    assert.match(search.data.content, /project answer/);
    assert.doesNotMatch(JSON.stringify(search), /PRIVATE B|PERSONAL SECRET/);
    assert.deepEqual(f.calls.at(-1)!.body.space_ids, ['A']);
    assert.deepEqual(f.calls.at(-1)!.body.include_memory_view, ['project']);
    assert.equal((await f.call('list_topics', { space_id: 'A' })).data.topic_detail_list[0].id, 'a-topic');
    assert.equal((await f.call('list_memories', { topic_id: 'a-topic', type: 'decision' })).data.entry_detail_list[0].id, 'a-memory');
    assert.equal((await f.call('get_memory', { memory_id: 'a-memory' })).data.content, 'project detail');
    const source = await f.call('get_source_messages', { conversation_id: 'external-source' });
    assert.equal(source.data.messages.length, 2);
    assert.equal(source.data.messages[0].chat_time, '2026-12-10T10:00:00.123Z');
    const material = await f.call('add_materials', { messages: [{ role: 'user', content: 'raw evidence', chat_time: '2026-12-10T10:00:00.123Z' }] });
    assert.equal(material.status, 'ACCEPTED', JSON.stringify(material));
    assert.deepEqual(f.calls.at(-1)!.body.space_ids, ['A']);
    assert.equal(f.calls.at(-1)!.body.messages[0].chat_time, '2026-12-10T10:00:00.123Z');
    const conclusion = await f.call('add_conclusions', { conclusions: ['decision'], messages: [{ role: 'user', content: 'basis' }] });
    assert.equal(conclusion.status, 'ACCEPTED');
    assert.equal(conclusion.data.kind, 'conclusions');
    assert.match(f.calls.at(-1)!.body.messages.at(-1).content, /Conclusion\ndecision/);
    const task = material.data.deliveries[0].taskId;
    await f.restart();
    const status = await f.call('get_task_status', { task_id: task });
    assert.equal(status.data.data.status, 'completed', JSON.stringify(status));
    assert.equal(status.data.data.task_id, task);
});
test('project search filters explicit foreign hits without dropping personal results or adding CLI requests', async t => {
    const f = await fixture(t);
    const cli = await f.cli('search', 'question');
    assert.equal(cli.status, 'FOUND');
    assert.match(JSON.stringify(cli.data), /project answer/);
    assert.match(JSON.stringify(cli.data), /PERSONAL SECRET/);
    assert.doesNotMatch(JSON.stringify(cli.data), /PRIVATE B/);
    assert.equal(f.calls.length, 1);
    f.mode('nested-search');
    const filtered = await f.cli('search','question');
    assert.match(JSON.stringify(filtered.data), /local-conflict/);
    assert.doesNotMatch(JSON.stringify(filtered.data), /foreign-source|foreign-conflict/);
    f.service.store.bindProject('project', f.home, 'B', f.service.config.value.baseUrl, 'qwen-code');
    const mcp = await f.call('search_project_memory', { query: 'question', space_ids: ['A'] });
    assert.doesNotMatch(JSON.stringify(mcp.data), /PRIVATE B|PERSONAL SECRET|foreign-source|foreign-conflict/);
    assert.match(JSON.stringify(mcp.data), /local-conflict/);
    assert.equal(f.calls.length, 3);
});
test('MCP topics use independent per-Space pages and preserve the single-Space response', async t => {
    const f = await fixture(t);
    const single = await f.call('list_topics');
    assert.equal(single.data.topic_detail_list[0].space_id, 'A');
    f.service.store.bindProject('project', f.home, 'B', f.service.config.value.baseUrl, 'qwen-code');
    const pages = await f.call('list_topics', {page:2,size:3});
    assert.deepEqual(pages.data.spaces.map((s:any) => [s.space_id,s.current,s.size,s.total,s.topic_detail_list[0].space_id]), [['A',2,3,1,'A'],['B',2,3,1,'B']]);
    assert.equal(pages.data.total, undefined);
    assert.deepEqual(f.calls.slice(1).map(c => c.body), [{space_id:'A',page:2,size:3},{space_id:'B',page:2,size:3}]);
    assert.equal((await f.call('list_topics',{space_id:'B'})).data.topic_detail_list[0].space_id,'B');
    assert.equal((await f.call('list_topics',{space_id:'C'})).status,'OUT_OF_SCOPE');
    assert.equal(f.calls.length,4);
});
test('ordinary cloud reads keep their payload when task queries expose the cloud envelope', async t => {
    const f = await fixture(t);
    const task_id = (await f.call('add_conclusions',{conclusions:['decision']})).data.deliveries[0].taskId;
    const expected = {task_id, status:'completed'};
    assert.deepEqual(await f.service.cloud.call('get/status',{task_id}),expected);
    assert.deepEqual(await f.service.cloud.callRaw('get/status',{task_id}),expected);
    assert.deepEqual(await f.service.cloud.taskStatus(task_id),{code:0, data:expected});
});
test('CLI and MCP use the latest username for project writes, searches and source reads', async t => {
    const f = await fixture(t);
    f.service.configure({ uploadUserId: 'alice' });
    assert.equal((await f.cli('add', 'from CLI')).status, 'ACCEPTED');
    assert.equal((await f.call('add_materials', { messages: [{ role: 'user', content: 'from MCP' }] })).status, 'ACCEPTED');
    assert.equal((await f.call('add_conclusions', { conclusions: ['decision'] })).status, 'ACCEPTED');
    assert.equal((await f.cli('search', 'question')).status, 'FOUND');
    assert.equal((await f.call('search_project_memory', { query: 'question' })).status, 'FOUND');
    assert.equal((await f.cli('messages', '--conversation-id', 'external-source')).status, 'SUCCESS');
    assert.equal((await f.call('get_source_messages', { conversation_id: 'external-source' })).status, 'OK');
    assert.equal(f.calls.length, 7);
    for (const { path, body } of f.calls) {
        const write = path.endsWith('/add/message');
        assert.equal(body.user_id, 'alice', path);
        if (write) assert.deepEqual(body.space_ids, ['A']);
    }
});
test('CLI and Viewer share the cloud username without changing bindings or host identity', async t => {
    const f = await fixture(t);
    const key = 'defaults.user_id';
    const binding = f.service.store.binding(f.scopeId);
    f.service.configure({ uploadUserId: 'Alice' });
    assert.equal(((await f.cli('config', 'show')).data as any).defaults.user_id, 'Alice');
    assert.equal(((await f.cli('config', 'get', key)).data as any).value, 'Alice');
    assert.equal((await f.cli('config', 'set', key, 'bad name')).status, 'INVALID_INPUT');
    assert.equal(f.service.config.public().uploadUserId, 'Alice');
    assert.equal(((await f.cli('config', 'set', key, 'Bob_02')).data as any).value, 'Bob_02');
    assert.equal(f.service.config.public().uploadUserId, 'Bob_02');
    assert.deepEqual(f.service.store.binding(f.scopeId), binding);
    assert.equal((await f.cli('search', 'question')).status, 'FOUND');
    assert.equal((await f.call('search_project_memory', { query: 'question' })).status, 'FOUND');
    assert.deepEqual(f.calls.map(c => c.body.user_id), ['Bob_02', 'Bob_02']);
    await f.restart();
    assert.equal(f.service.config.public().uploadUserId, 'Bob_02');
    assert.deepEqual(f.service.store.binding(f.scopeId), binding);
});
test('CLI and MCP project tasks share durable receipts and classified errors', async t => {
    const f = await fixture(t);
    f.service.store.bindProject('project', f.home, 'B', f.service.config.value.baseUrl, 'qwen-code');
    const cliUpload = await f.cli('add','from CLI');
    const mcpUpload = await f.call('add_materials',{messages:[{role:'user',content:'from MCP'}]});
    await f.restart();
    const receipts = [...(cliUpload.data as any).deliveries,...mcpUpload.data.deliveries];
    assert.equal(receipts.length,4);
    for (const {spaceId,taskId} of receipts) {
        const cli = await f.cli('status',taskId);
        const mcp = await f.call('get_task_status',{task_id:taskId});
        assert.deepEqual(mcp, {ok:true, status:'SUCCESS', error:null, data:{code:0,
            data:{task_id:taskId, space_id:spaceId, accepted:true, status:'completed'}}});
        assert.deepEqual(cli,mcp);
    }
    const task_id = receipts[0].taskId;
    f.mode('status-metadata');
    const withMetadata = await f.cli('status',task_id);
    assert.deepEqual(withMetadata, {ok:true, status:'SUCCESS', error:null,
        data:{code:0, message:'cloud response', request_id:'req-1', data:{task_id, space_id:receipts[0].spaceId,
            accepted:true, status:'completed', memory_views:{project:{memory_ids:['topic-1']}}}}});
    assert.deepEqual(await f.call('get_task_status',{task_id}),withMetadata);
    for (const [mode,status] of [['task-running','SUCCESS'],['task-failed','TASK_FAILED'],['task-bogus','INVALID_RESPONSE'],
        ['wrong-task','INVALID_RESPONSE'],['wrong-space','INVALID_RESPONSE'],['bad-topics','INVALID_RESPONSE'],
        ['reject-404','NOT_FOUND'],['reject-401','UNAUTHENTICATED'],['reject-403','FORBIDDEN'],['reject-429','RATE_LIMITED'],['fail-status','UNAVAILABLE']]) {
        f.mode(mode);
        const mcp = await f.call('get_task_status',{task_id});
        assert.deepEqual(await f.cli('status',task_id),mcp);
        assert.equal(mcp.status,status);
        const hasResult = mode === 'task-running' || mode === 'task-failed';
        assert.equal(mcp.ok,hasResult);
        assert.equal(mcp.data.code,hasResult ? 0 : undefined);
        assert.deepEqual(mcp.data.data,{task_id, space_id:receipts[0].spaceId, accepted:true,
            status:mode==='task-failed'?'failed':mode==='task-running'?'running':'unknown'});
    }
    const count = f.calls.length;
    assert.equal((await f.cli('status','unknown')).status,'OUT_OF_SCOPE');
    f.service.store.unbind(f.scopeId,receipts[0].spaceId);
    assert.equal((await f.cli('status',task_id)).status,'OUT_OF_SCOPE');
    assert.equal((await f.call('get_task_status',{task_id})).status,'OUT_OF_SCOPE');
    assert.equal(f.calls.length,count);
});
test('both routes accept legacy MCP and automatic receipts only for the owning project and connection', async t => {
    const f = await fixture(t);
    const db = f.service.store.db, connection = f.service.store.connectionId();
    const insert = db.prepare("INSERT INTO mcp_submissions(scopeId,connectionId,spaceId,taskId,status,createdAt) VALUES(?,?, 'A',?,'accepted',?)");
    insert.run(f.scopeId,connection,'legacy',new Date().toISOString());
    insert.run('other-project',connection,'foreign',new Date().toISOString());
    insert.run(f.scopeId,'other-connection','old',new Date().toISOString());
    db.prepare("INSERT INTO batches(id,sessionId,objectId,spaceIds,messages,status,createdAt,connectionId) VALUES('auto',?,?,?,'[]','accepted',?,?)")
        .run(f.session.id,f.scopeId,JSON.stringify(['A']),new Date().toISOString(),connection);
    db.prepare("INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,taskId) VALUES('auto',?,?,'A','live','accepted','automatic')")
        .run(f.service.config.value.baseUrl,connection);
    for (const task_id of ['legacy','automatic','foreign','old']) {
        const expected = ['legacy','automatic'].includes(task_id) ? 'SUCCESS' : 'OUT_OF_SCOPE';
        assert.equal((await f.cli('status',task_id)).status,expected);
        assert.equal((await f.call('get_task_status',{task_id})).status,expected);
    }
    assert.equal(f.calls.length,4);
    f.afterRead(()=>f.service.store.unbind(f.scopeId,'A'));
    const result=await f.cli('status','legacy');
    assert.equal(result.status,'NOT_BOUND');
    assert.equal(result.data,null);
    assert.equal((await f.cli('status','legacy')).status,'NOT_BOUND');
    assert.equal(f.calls.length,5);
});
test('MCP list snapshots the authorized turn while still rejecting revoked bindings',async t=>{
    const f=await fixture(t);
    const args={topic_id:'a-topic',type:'decision'};
    f.afterRead(()=>f.service.store.unbind(f.scopeId,'A'));
    assert.equal((await f.call('list_memories',args)).status,'NOT_BOUND');
    assert.equal(f.calls.length,1);
    f.service.store.bindProject('project',f.home,'A',f.service.config.value.baseUrl,'qwen-code');
    f.afterRead(()=>{ f.service.store.db.prepare('UPDATE create_contexts SET current=0').run(); });
    assert.equal((await f.call('list_memories',args)).status,'OK');
    assert.equal((await f.call('list_memories',args)).status,'CONTEXT_MISSING');
    assert.equal(f.calls.length,3);
});
test('Agents sharing directory Spaces keep their MCP contexts and task receipts independent',async t=>{
 const f=await fixture(t);
 f.service.store.bindProject('project',f.home,'B',f.service.config.value.baseUrl,'claude-code');
 const other=(await f.service.createContext({...f.identity,agentType:'claude-code'})).mcpContext;
 assert.ok(other&&other!==f.mcpContext);
 const request=async(_path:string,body:any)=>f.service.bindMcpContext(body);
 assert.equal(await resolveMcpContext({context:other},'qwen-code',{},request),'');
 assert.equal(await resolveMcpContext({context:f.mcpContext},'claude-code',{},request),'');
 const a=await f.call('add_materials',{messages:[{role:'user',content:'Qwen material'}]},f.mcpContext);
 assert.equal(a.status,'ACCEPTED');
 assert.deepEqual(f.calls.slice(-2).map(call=>call.body.space_ids).sort(),[['A'],['B']]);
 const b=await f.call('add_materials',{messages:[{role:'user',content:'Claude material'}]},other);
 assert.equal(b.status,'ACCEPTED');
 assert.deepEqual(f.calls.slice(-2).map(call=>call.body.space_ids).sort(),[['A'],['B']]);
 const count=f.calls.length;
 assert.equal(count,4);
 for (const delivery of a.data.deliveries)
   assert.equal((await f.call('get_task_status',{task_id:delivery.taskId},other)).status,'OUT_OF_SCOPE');
 for (const delivery of b.data.deliveries)
   assert.equal((await f.call('get_task_status',{task_id:delivery.taskId},f.mcpContext)).status,'OUT_OF_SCOPE');
 assert.equal(f.calls.length,count);
});
test('both MCP writes submit once per binding and retain each task across restart', async t => {
    const f = await fixture(t);
    f.service.store.bindProject('project', f.home, 'B', f.service.config.value.baseUrl, 'qwen-code');
    const receipts = [];
    for (const [name, args] of [
        ['add_materials', { messages: [{ role: 'user', content: 'text' }] }],
        ['add_conclusions', { conclusions: ['decision'] }],
    ] as const) {
        const result = await f.call(name, args);
        assert.equal(result.status, 'ACCEPTED', JSON.stringify(result));
        assert.deepEqual(f.calls.slice(-2).map(call => call.body.space_ids).sort(), [['A'], ['B']]);
        assert.deepEqual(result.data.deliveries.map((row: any) => row.spaceId).sort(), ['A', 'B']);
        receipts.push(...result.data.deliveries);
    }
    assert.equal(f.calls.length, 4);
    assert.equal(new Set(receipts.map(row => row.taskId)).size, 4);
    await f.restart();
    for (const { taskId, spaceId } of receipts) {
        const result = await f.call('get_task_status', { task_id: taskId });
        assert.equal(result.data.data.status, 'completed');
        assert.equal(result.data.data.space_id, spaceId);
    }
});
test('partial MCP writes keep successful receipts and never retry uncertain targets', async t => {
    const f = await fixture(t);
    f.service.store.bindProject('project', f.home, 'B', f.service.config.value.baseUrl, 'qwen-code');
    f.afterRead(() => f.mode('disconnect-write'));
    const result = await f.call('add_conclusions', { conclusions: ['decision'] });
    assert.equal(result.status, 'PARTIAL');
    const [first, second] = result.data.deliveries;
    assert.equal(first.status, 'accepted');
    assert.equal(second.status, 'uncertain');
    assert.notEqual(first.spaceId, second.spaceId);
    assert.equal(second.taskId, undefined);
    await f.restart();
    assert.equal(f.calls.length, 2);
    assert.equal(f.service.store.row('SELECT status FROM mcp_submissions WHERE spaceId=?', second.spaceId)?.status, 'uncertain');
    assert.equal((await f.call('get_task_status', { task_id: first.taskId })).data.data.space_id, first.spaceId);
});
test('a failed first target does not hide the next accepted MCP task', async t => {
    const f = await fixture(t);
    f.service.store.bindProject('project', f.home, 'B', f.service.config.value.baseUrl, 'qwen-code');
    f.mode('deny-first-write');
    const result = await f.call('add_materials', { messages: [{ role: 'user', content: 'text' }] });
    assert.equal(result.status, 'PARTIAL');
    const [failed, accepted] = result.data.deliveries;
    assert.equal(failed.status, 'failed');
    assert.equal(accepted.status, 'accepted');
    assert.equal(f.calls.length, 2);
    assert.equal(f.service.store.row('SELECT status FROM mcp_submissions WHERE spaceId=?', failed.spaceId)?.status, 'failed');
    assert.equal((await f.call('get_task_status', { task_id: accepted.taskId })).data.data.space_id, accepted.spaceId);
});
test('a binding changed during upload is skipped without losing the first task', async t => {
    const f = await fixture(t);
    f.service.store.bindProject('project', f.home, 'B', f.service.config.value.baseUrl, 'qwen-code');
    f.afterRead(() => {
        f.service.store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=? AND spaceId<>?')
            .run('2099-01-01T00:00:00Z', f.scopeId, f.calls[0]!.body.space_ids[0]);
    });
    const result = await f.call('add_conclusions', { conclusions: ['decision'] });
    assert.equal(result.status, 'PARTIAL');
    const [first, second] = result.data.deliveries;
    assert.equal(first.status, 'accepted');
    assert.equal(second.status, 'skipped');
    assert.equal(f.calls.length, 1);
    assert.equal(f.service.store.row('SELECT status FROM mcp_submissions WHERE spaceId=?', second.spaceId)?.status, 'skipped');
    assert.equal((await f.call('get_task_status', { task_id: first.taskId })).data.data.space_id, first.spaceId);
});
test('losing every binding during validation never redirects an MCP write to personal memory', async t => {
    const f = await fixture(t);
    const resolve = f.service.projectContext.bind(f.service);
    let calls = 0;
    t.mock.method(f.service, 'projectContext', async (token: unknown) => {
        const identity = await resolve(token);
        if (++calls === 4) f.service.store.db.prepare('DELETE FROM bindings WHERE objectId=?').run(f.scopeId);
        return identity;
    });
    assert.equal((await f.call('add_conclusions', { conclusions: ['project only'] })).status, 'NOT_BOUND');
    assert.equal(f.calls.length, 0);
});
test('only explicit bound targets are submitted and stale identities produce zero writes', async (t) => {
    const f = await fixture(t);
    f.service.store.bindProject('project', f.home, 'B', f.service.config.value.baseUrl, 'qwen-code');
    const before = f.calls.length;
    assert.equal((await f.call('add_conclusions', { conclusions: ['text'], space_id: 'C' })).status, 'OUT_OF_SCOPE');
    assert.equal((await f.call('add_materials', { messages: [{ role: 'user', content: 'text' }], space_id: 'C' })).status, 'OUT_OF_SCOPE');
    assert.equal(f.calls.length, before);
    const selected = await f.call('add_materials', { messages: [{ role: 'user', content: 'text' }], space_id: 'A' });
    assert.equal(selected.status, 'ACCEPTED');
    assert.deepEqual(f.calls.at(-1)!.body.space_ids, ['A']);
    const conclusion = await f.call('add_conclusions', { conclusions: ['text'], space_id: 'B' });
    assert.equal(conclusion.status, 'ACCEPTED');
    assert.deepEqual(f.calls.at(-1)!.body.space_ids, ['B']);
    assert.equal(f.calls.length, before + 2);
    await f.service.createContext({ ...f.identity, nativeTurnId: 'next' });
    const count = f.calls.length;
    assert.equal((await f.call('get_memory', { memory_id: 'a-memory' })).status, 'CONTEXT_MISSING');
    assert.equal(f.calls.length, count);
});
test('foreign IDs and receipt IDs are refused and binding changes during reads suppress results', async (t) => {
    const f = await fixture(t);
    const bad = await f.call('get_memory', { memory_id: 'b-memory' });
    assert.equal(bad.ok, false);
    assert.doesNotMatch(JSON.stringify(bad), /PRIVATE B/);
    assert.equal((await f.call('list_memories', { topic_id: 'b-topic', type: 'decision' })).ok, false);
    const before = f.calls.length;
    assert.equal((await f.call('get_task_status', { task_id: 'someone-else-task' })).status, 'OUT_OF_SCOPE');
    assert.equal(f.calls.length, before);
    f.afterRead(() => { f.service.store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2099-01-01T00:00:00Z', f.scopeId); });
    const stale = await f.call('list_topics', { space_id: 'A' });
    assert.equal(stale.ok, false);
    assert.doesNotMatch(JSON.stringify(stale), /a-topic/);
});
test('Server rejects CLI passthrough arguments and unbound project tools without cloud fallback', async (t) => {
    const f = await fixture(t);
    const before = f.calls.length;
    assert.equal((await f.call('memos', { args: ['delete', '--all'] })).status, 'INVALID_INPUT');
    assert.equal((await f.call('list_topics', { space_id: 'A', size: 51 })).status, 'INVALID_INPUT');
    f.service.store.db.prepare('DELETE FROM bindings WHERE objectId=?').run(f.scopeId);
    assert.equal((await f.call('search_project_memory', { query: 'q' })).status, 'NOT_BOUND');
    assert.equal((await f.call('list_topics')).status, 'NOT_BOUND');
    assert.equal((await f.call('add_materials', { messages: [{ role: 'user', content: 'text' }] })).status, 'NOT_BOUND');
    assert.equal((await f.call('add_conclusions', { conclusions: ['text'] })).status, 'NOT_BOUND');
    assert.equal(f.calls.length, before);
});
test('an interrupted write is uncertain, persisted and sent only once', async (t) => {
    const f = await fixture(t);
    f.mode('disconnect-write');
    const result = await f.call('add_materials', { messages: [{ role: 'user', content: 'material' }] });
    assert.equal(result.status, 'UNCERTAIN', JSON.stringify(result));
    assert.equal(f.calls.filter(row => row.path.endsWith('/add/message')).length, 1);
    assert.equal(f.service.store.row('SELECT status FROM mcp_submissions')?.status, 'uncertain');
    await f.restart();
    assert.equal(f.calls.filter(row => row.path.endsWith('/add/message')).length, 1);
});
test('source messages use cloud authorization and accept message_detail_list without Space fields', async (t) => {
    const f = await fixture(t);
    f.mode('unscoped-source');
    const result = await f.call('get_source_messages', { conversation_id: f.session.id });
    assert.equal(result.status, 'OK', JSON.stringify(result));
    const cli = await personalMemory(f.service, { command: 'messages', input: { conversation_id: f.session.id, message_limit_number: 20 }, context: f.token });
    assert.equal(cli.ok, true);
    assert.deepEqual(result.data.messages, (cli.data as any).data.message_detail_list);
    assert.equal(result.data.messages[0].chat_time, '2026-12-10T10:00:00.123Z');
    assert.deepEqual(f.calls.at(-1)!.body, { conversation_id: f.session.id, message_limit_number: 20, user_id: 'memos-cli' });
});
test('CLI and MCP read only the latest upload username, even when no messages match', async t => {
    const f = await fixture(t);
    const conversation_id = f.session.id;
    for (const [uploadUserId, mode] of [['Alice', 'unscoped-source'], ['Bob', 'empty-source']] as const) {
        f.service.configure({ uploadUserId });
        f.mode(mode);
        const cli = await f.cli('messages', '--conversation-id', conversation_id);
        const mcp = await f.call('get_source_messages', { conversation_id });
        assert.equal(cli.status, 'SUCCESS');
        assert.equal(mcp.status, 'OK');
        assert.deepEqual((cli.data as any).data.message_detail_list, mcp.data.messages);
        assert.equal(mcp.data.messages.length, mode === 'empty-source' ? 0 : 1);
    }
    const reads = f.calls.filter(call => call.path.endsWith('/get/message'));
    assert.deepEqual(reads.map(call => call.body.user_id), ['Alice', 'Alice', 'Bob', 'Bob']);
});
test('CLI and MCP match explicit IDs only at the exact chat_time and keep incomplete records', async t => {
    const f = await fixture(t);
    for (const field of ['message_detail_list', 'messages', 'message_list']) {
        f.mode('duplicates-' + field);
        const result = await f.call('get_source_messages', { conversation_id: f.session.id });
        const cli = await personalMemory(f.service, { command: 'messages', input: { conversation_id: f.session.id }, context: f.token });
        assert.deepEqual(result.data.messages, (cli.data as any).data[field]);
        assert.deepEqual(result.data.messages.map((row: any) => row.content),
            ['first', 'later', 'another fragment', 'different spelling', [], 'string ID', 'string time',
             'no ID', 'no ID', undefined, undefined, 'no time', 'no time', undefined, undefined]);
        assert.equal(result.data.messages[0].space_id, 'A');
    }
});
test('CLI and MCP deduplicate ID-less message copies while preserving distinct calls, results and incomplete rows', async t => {
    const f = await fixture(t);
    const input = { conversation_id: f.session.id, message_limit_number: 50 };
    for (const field of ['message_detail_list', 'messages', 'message_list']) {
        f.mode('no-id-' + field);
        const result = await f.call('get_source_messages', { conversation_id: input.conversation_id, limit: 50 });
        const cli = await personalMemory(f.service, { command: 'messages', input, context: f.token });
        assert.equal(result.status, 'OK', JSON.stringify(result.error));
        assert.deepEqual(result.data.messages, (cli.data as any).data[field]);
        assert.deepEqual(result.data.messages.map((row: any) => row.create_time),
            [0,2,3,4,5,6,7,9,10,11,13,15,16,17,18,19,20,21,22,23,24,27]);
        assert.equal(result.data.messages[0].space_id, 'A');
        assert.equal(Object.hasOwn(result.data.messages[0], 'message_id'), false);
    }
});
test('only MemOS source results become references and expansion requires a fresh authorized match', async t => {
    const f = await fixture(t);
    f.mode('nested-source');
    const conversation_id = f.session.id;
    const result = await f.call('get_source_messages', {conversation_id});
    const rows = result.data.messages;
    for (const row of rows.slice(0,3)) {
        assert.equal(row.content.type,'memos_history_result');
        assert.match(row.content.result_ref,/^sha256:[a-f0-9]{64}$/);
        assert.ok(row.content.original_bytes>0);
    }
    assert.equal(typeof rows[3].content,'string');
    assert.equal(typeof rows[4].content,'string');
    const result_ref = rows[0].content.result_ref;
    assert.notEqual(rows[5].content.result_ref,result_ref);
    const second = await f.call('get_source_messages',{conversation_id,result_ref:rows[5].content.result_ref});
    assert.deepEqual(second.data.messages.map((row:any)=>row.message_id),['one-b']);
    const cli = (input:Record<string,unknown>) => personalMemory(f.service,{command:'messages',input,context:f.token});
    const viaCli = await cli({conversation_id});
    assert.deepEqual((viaCli.data as any).data.message_detail_list,rows);
    const expanded = await f.call('get_source_messages',{conversation_id,result_ref});
    assert.equal(expanded.data.messages.length,1);
    assert.match(expanded.data.messages[0].content,/ORIGINAL_RESULT/);
    assert.equal(Object.hasOwn(f.calls.at(-1)!.body,'result_ref'),false);
    assert.deepEqual((await cli({conversation_id,result_ref})).data as any,{code:0,data:{message_detail_list:expanded.data.messages}});
    const fromCommand = await run(['messages','--conversation-id',conversation_id,'--limit','20','--result-ref',result_ref,'--format','json'],
        async <T>(path:string,body:unknown) => {
            assert.equal(path,'/api/personal-memory');
            return await personalMemory(f.service,{...body as any,context:f.token}) as T;
        },{});
    assert.deepEqual((fromCommand.data as any).data.message_detail_list,expanded.data.messages);
    assert.equal((await cli({conversation_id:'different',result_ref})).status,'NOT_FOUND');
    assert.equal((await cli({conversation_id,result_ref:'bogus'})).status,'INVALID_INPUT');
    f.mode('denied-source');
    assert.equal((await f.call('get_source_messages',{conversation_id,result_ref})).ok,false);
});
test('explicit source IDs from another local project reach the cloud without local ownership checks', async t => {
    const f = await fixture(t);
    const cwd = join(f.home, 'other');
    f.service.store.bindProject('other', cwd, 'B', f.service.config.value.baseUrl, 'qwen-code');
    const source = f.service.store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'other-native', cwd });
    const turn = f.service.store.startTurn(source.id, 'other-turn');
    for (const conversation_id of [source.id, turn.id, 'qwen-code:other-native']) {
        const result = await f.call('get_source_messages', { conversation_id, limit: 1 });
        assert.equal(result.status, 'OK', JSON.stringify(result));
        assert.equal(result.data.messages.length, 1);
        assert.deepEqual(f.calls.at(-1)!.body, { conversation_id, message_limit_number: 1, user_id: 'memos-cli' });
    }
});
test('source retrieval does not require local bindings and returns cloud-authorized rows from other Spaces', async t => {
    const f = await fixture(t);
    f.service.store.db.prepare('DELETE FROM bindings WHERE objectId=?').run(f.scopeId);
    const result = await f.call('get_source_messages', { conversation_id: 'external-source' });
    assert.equal(result.status, 'OK', JSON.stringify(result));
    assert.deepEqual(result.data.messages.map((row: any) => row.space_id), ['A', 'B']);
});
test('empty source lists succeed while malformed responses and cloud denial remain failures', async t => {
    const f = await fixture(t);
    f.mode('empty-source');
    const empty = await f.call('get_source_messages', { conversation_id: 'empty-source' });
    assert.equal(empty.status, 'OK', JSON.stringify(empty));
    assert.deepEqual(empty.data.messages, []);
    for (const mode of ['missing-source', 'denied-source']) {
        f.mode(mode);
        const result = await f.call('get_source_messages', { conversation_id: 'external-source' });
        const cli = await f.cli('messages','--conversation-id','external-source');
        assert.deepEqual(cli.error,result.error);
        assert.equal(cli.status,result.status);
        assert.equal(result.status, mode === 'denied-source' ? 'FORBIDDEN' : 'INVALID_RESPONSE', JSON.stringify(result));
        assert.equal(result.data, null);
    }
});
test('source reads retain current-turn and connection validation without depending on bindings', async t => {
    const f = await fixture(t);
    f.afterRead(() => { f.service.store.db.prepare('DELETE FROM bindings WHERE objectId=?').run(f.scopeId); });
    assert.equal((await f.call('get_source_messages', { conversation_id: 'external-source' })).status, 'OK');
    f.afterRead(() => { f.service.configure({ apiKey: 'changed-fixture' }); });
    const changed = await f.call('get_source_messages', { conversation_id: 'external-source' });
    assert.equal(changed.ok, false);
    assert.equal(changed.data, null);
    await f.service.createContext({ ...f.identity, nativeTurnId: 'next' });
    const before = f.calls.length;
    assert.equal((await f.call('get_source_messages', { conversation_id: 'external-source' })).status, 'CONTEXT_MISSING');
    assert.equal(f.calls.length, before);
});
test('source reads default to 20 and suppress a changed connection on both routes', async t => {
    const f=await fixture(t);
    for(const read of [()=>f.cli('messages','--conversation-id','s'),()=>f.call('get_source_messages',{conversation_id:'s'})]) {
        f.afterRead(()=>{f.service.configure({apiKey:'changed-'+f.calls.length});});
        assert.equal((await read()).status,'UNAVAILABLE');
        assert.equal(f.calls.at(-1)!.body.message_limit_number,20);
    }
});
test('a turn change allows only the original authorized source read to finish', async t => {
    const f = await fixture(t);
    const execute = f.service.personal.execute.bind(f.service.personal);
    t.mock.method(f.service.personal, 'execute', async (...args: Parameters<typeof execute>) => {
        const result = await execute(...args);
        await f.service.createContext({ ...f.identity, nativeTurnId: 'next' });
        return result;
    });
    const result = await f.call('get_source_messages', { conversation_id: 'external-source' });
    assert.equal(result.status, 'OK');
    assert.equal((await f.call('get_source_messages', { conversation_id: 'external-source' })).status, 'CONTEXT_MISSING');
    assert.equal(f.calls.filter(row => row.path.endsWith('/get/message')).length, 1);
});
test('accepted task remains accepted when its processing state is unknown', async (t) => {
    const f = await fixture(t);
    const upload = await f.call('add_conclusions', { conclusions: ['decision'] });
    f.mode('fail-status');
    const result = await f.call('get_task_status', { task_id: upload.data.deliveries[0].taskId });
    assert.equal(result.status, 'UNAVAILABLE');
    assert.equal(result.data.data.accepted, true);
    assert.equal(result.data.data.status, 'unknown');
    assert.equal(f.calls.filter(row => row.path.endsWith('/add/message')).length, 1);
});

test('rebinding during shared add validation cannot grant an in-flight MCP write a new binding generation',async t=>{
 const f=await fixture(t);
 const resolve=f.service.projectContext.bind(f.service);let calls=0;
 t.mock.method(f.service,'projectContext',async(token:unknown)=>{
  const identity=await resolve(token);
  if(++calls===4)f.service.store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2099-01-01T00:00:00Z',f.scopeId);
  return identity;
 });
 const result=await f.call('add_materials',{messages:[{role:'user',content:'material'}]});
 assert.equal(result.ok,false);assert.equal(f.calls.filter(call=>call.path.endsWith('/add/message')).length,0);
});

test('history downloads are removed only from the matching tool output, including mixed pipelines after restart', async t => {
    const f = await fixture(t);
    f.mode('unscoped-source');
    const conversation_id = 'previous-conversation';
    const mcp = await f.call('get_source_messages', { conversation_id });
    const cli = await personalMemory(f.service, { command: 'messages', input: { conversation_id }, context: f.token });
    assert.ok(mcp.ok && cli.ok);
    const before = 'PRE C:\\new\\test\n', after = '\nPOST count=1\nstderr: failure';
    const middle = '\nnew output {"messages":[{"content":"do not remove"}]}\n';
    const original = JSON.stringify(mcp);
    const mixed = before + original + middle + JSON.stringify(cli) + after;
    const chat_time = '2026-12-15T09:19:42.701Z';
    const call = { id:'pipeline', type:'function', function:{ name:'shell', arguments:JSON.stringify({cmd:'pre && memos messages | jq . && post'}) } };
    const project = (content:string, sessionId = f.session.id) => {
        const records = [
            {role:'assistant', content:'', tool_calls:[call], chat_time},
            {role:'tool', tool_call_id:call.id, content:[{type:'text',text:content}], chat_time},
            {role:'assistant',content:original,chat_time},
        ].map((message,i) => ({sourceId:'s'+i,raw:{},message}));
        const snapshot = structuredClone(records);
        const rows = f.service.store.uploadTraces(sessionId, records);
        assert.deepEqual(records,snapshot);
        assert.deepEqual(rows[0]!.message.tool_calls,[call]);
        assert.equal(rows[2]!.message.content,original);
        assert.equal(rows[1]!.message.tool_call_id,call.id);
        assert.equal(rows[1]!.message.chat_time,chat_time);
        return String(rows[1]!.message.content);
    };
    await f.restart();
    const out = project(mixed);
    assert.doesNotMatch(out,/cloud-authorized original/);
    assert.ok(out.startsWith(before) && out.includes(middle) && out.endsWith(after));
    assert.equal(project(out),out);
    for (const text of [JSON.stringify(cli.data,null,2), JSON.stringify({data:mcp.data,ok:true,status:'OK',error:null},null,2)]) {
        assert.doesNotMatch(project(text),/cloud-authorized original/);
    }
    const other = f.service.store.registerSession({...f.identity,nativeSessionId:'other'});
    assert.equal(project(mixed,other.id),mixed);
    for (const text of [original.slice(0,-2), 'count=1', original.replace('cloud-authorized original','new text')])
        assert.equal(project(text),text);
});

test('MCP and bound CLI agree on ownership, HTTP and business failures without leaking response bodies', async t => {
    const f = await fixture(t);
    const entries = (id:string) => f.cli('list','--topic-id',id,'--type','decision');
    for (const [mode,id,status] of [
        ['reject-400','a-topic','NOT_FOUND'],['reject-200','a-topic','NOT_FOUND'],
        ['reject-401','a-topic','UNAUTHENTICATED'],['reject-403','a-topic','FORBIDDEN'],
        ['reject-429','a-topic','RATE_LIMITED'],['reject-503','a-topic','UNAVAILABLE'],
        ['wrong-id','a-topic','INVALID_RESPONSE'],['no-owner','a-topic','OWNERSHIP_UNVERIFIED'],
        ['normal','b-topic','OUT_OF_SCOPE'],
    ] as const) {
        f.mode(mode);
        const first = f.calls.length;
        const query = {topic_id:id,type:'decision'};
        const detail = {memory_id:id};
        const results = [await f.call('get_memory',detail),await f.cli('show',id),
            await f.call('list_memories',query),await entries(query.topic_id)];
        assert.equal(f.calls.length-first,4,mode);
        for (const result of results) {
            assert.equal(result.status,status,mode);
            assert.equal(result.data,null);
            assert.deepEqual(result.error,results[0].error);
            assert.doesNotMatch(JSON.stringify(result),/PRIVATE B|fixture|hidden body/);
            if (mode.startsWith('reject-')) {
                assert.equal(result.error.httpStatus,Number(mode.slice(7)));
                assert.equal(result.error.businessCode,status==='NOT_FOUND'?40085:123);
                assert.doesNotMatch(result.error.message, /Memory ID does not exist/);
                assert.match(result.error.message, /HTTP \d{3}$|business error 40085$/);
            }
        }
    }
    const diagnostics = f.service.store.cloudDiagnostics.list({endpoint:'get/memory'});
    assert.ok(diagnostics.items.some(row=>row.method==='GET' && row.businessCode===40085 && row.httpStatus===400));
    assert.doesNotMatch(JSON.stringify(f.service.store.cloudDiagnostics.export()),/fixture|hidden body/);
    f.mode('foreign-page');
    const query = {topic_id:'a-topic',type:'decision'};
    for (const result of [await f.call('list_memories',query),await entries(query.topic_id)]) {
        assert.equal(result.status,'INVALID_RESPONSE');
        assert.equal(result.data,null);
    }
});

test('CLI and MCP retry the search only and preserve the last cloud error', async t => {
    const f = await fixture(t);
    f.mode('reject-503');
    for (const result of [await f.cli('search', 'question'), await f.call('search_project_memory', { query: 'question' })]) {
        assert.equal(result.error.httpStatus, 503);
        assert.equal(result.error.businessCode, 123);
        assert.match(result.error.message, /HTTP 503$/);
        assert.doesNotMatch(result.error.message, /Memory ID does not exist/);
    }
    assert.equal(f.calls.filter(c => c.path.endsWith('/search/memory')).length, 6);
});

test('bound CLI personal reads remain separate and project failures retain metadata on both clients', async t => {
    const f = await fixture(t);
    f.mode('personal-detail');
    assert.equal((await f.cli('show','personal::record')).ok,true);
    assert.equal((await f.call('get_memory',{memory_id:'personal::record'})).ok,false);
    f.mode('reject-403');
    for (const result of [await f.cli('list'), await f.call('list_topics',{space_id:'A'}),
        await f.cli('search','question'),await f.call('search_project_memory',{query:'question'}),
        await f.cli('add','fixture text'),await f.call('add_materials',{messages:[{role:'user',content:'fixture text'}]})]) {
        assert.equal(result.status,'FORBIDDEN',JSON.stringify(result));
        assert.equal(result.error.httpStatus,403);
        assert.equal(result.error.businessCode,123);
        assert.doesNotMatch(JSON.stringify(result),/fixture|hidden body/);
    }
    assert.equal(f.calls.filter(c=>c.path.endsWith('/add/message')).length,2);
});

test('an unbound host cannot use CLI show to read project records', async t => {
    const f = await fixture(t);
    f.service.store.db.prepare('DELETE FROM bindings WHERE objectId=?').run(f.scopeId);
    const before = f.calls.length;
    for (const result of [await f.cli('show','decision_previous'),await f.call('get_memory',{memory_id:'decision_previous'}),
        await f.cli('list','--topic-id','topic_previous','--type','decision')]) {
        assert.equal(result.status,'NOT_BOUND');
        assert.equal(result.data,null);
    }
    assert.equal(f.calls.length,before);
    const unknown = await f.cli('show','b-memory');
    assert.equal(unknown.status,'NOT_BOUND');
    assert.doesNotMatch(JSON.stringify(unknown),/PRIVATE B/);
    f.mode('personal-detail');
    assert.equal((await f.cli('show','personal::record')).ok,true);
});

test('multimodal CLI sends all four attachment forms to both personal and bound project endpoints', async t => {
    const f = await fixture(t);
    const png = join(f.home, 'drawing.png'), pdf = join(f.home, '报告.pdf');
    await writeFile(png, Buffer.from([1, 2, 3]));
    await writeFile(pdf, '%PDF');
    const cases = [
        ['image', 'https://example.invalid/image.png', 'https://example.invalid/image.png'],
        ['image', png, 'data:image/png;base64,AQID'],
        ['file', 'https://example.invalid/doc.pdf', 'https://example.invalid/doc.pdf'],
        ['file', pdf, 'data:application/pdf;base64,JVBERg=='],
    ];
    for (const project of [false, true]) {
        for (const [kind, value, expected] of cases) {
            const args = ['add', 'remember', '--attach', value];
            const result = project ? await f.cli(...args, '--space-id', 'A') : await run(args, f.request, {});
            assert.equal(result.status, 'ACCEPTED', JSON.stringify(result));
            const { path, body } = f.calls.at(-1)!;
            assert.ok(path.endsWith('/add/message'));
            assert.deepEqual(body.space_ids, project ? ['A'] : undefined);
            assert.deepEqual(body.messages[0].content, [
                { type: 'text', text: 'remember' },
                kind === 'image' ? { type: 'image_url', image_url: { url: expected } } : { type: 'file', file: { file_data: expected } },
            ]);
        }
    }
    assert.equal(f.calls.length, 8);
});

test('MCP and native writes preserve explicit attachments and reject invalid targets before sending', async t => {
    const f = await fixture(t);
    const path = join(f.home, 'test.png');
    await writeFile(path, 'abc');
    const url = 'https://example.invalid/report.pdf?name=wrong.png';
    const messages = [{ role: 'user', content: '', attachments: ['test.png', url] }];
    const expected = [
        { type: 'image_url', image_url: { url: 'data:image/png;base64,YWJj' } },
        { type: 'file', file: { file_data: url } },
    ];
    for (const name of ['add_materials', 'add_conclusions']) {
        const result = await f.call(name, { messages, space_id: 'A', ...(name === 'add_conclusions' && { conclusions: ['verified'] }) });
        assert.equal(result.status, 'ACCEPTED', JSON.stringify(result));
        assert.deepEqual(f.calls.at(-1)!.body.messages[0], { role: 'user', content: expected });
        assert.ok(result.data.deliveries[0].taskId);
    }
    assert.equal((await nativeMemos(['add', '--attach', path], f.token, f.request)).status, 'ACCEPTED');
    assert.deepEqual(f.calls.at(-1)!.body.messages[0].content, expected.slice(0, 1));
    assert.equal((await nativeMemos(['add', '--attach', 'test.png'], f.token, f.request)).status, 'INVALID_INPUT');
    assert.equal((await f.call('add_materials', { messages, space_id: 'C' })).status, 'OUT_OF_SCOPE');
    assert.equal((await f.call('add_materials', { messages: [{ role: 'user', content: [{ type: 'file', file: {} }] }] })).status, 'INVALID_INPUT');
    assert.equal(f.calls.length, 3);
});

test('message-level attachments have identical CLI and MCP wire output with original roles and timestamps', async t => {
    const f = await fixture(t);
    const doc = join(f.home, 'data.json'), input = join(f.home, 'manifest.json');
    await writeFile(doc, '{}');
    const messages = [
        { role: 'user', content: 'version 1', attachments: ['https://example.invalid/a.JPG'], chat_time: '2026-12-22T19:00:00Z' },
        { role: 'assistant', content: 'reviewed' },
        { role: 'user', content: 'version 2', attachments: [doc] },
    ];
    await writeFile(input, JSON.stringify({ messages }));
    assert.equal((await f.cli('add', '--input', input, '--space-id', 'A')).status, 'ACCEPTED');
    assert.equal((await f.call('add_materials', { messages, space_id: 'A' })).status, 'ACCEPTED');
    assert.deepEqual(f.calls[0].body.messages, f.calls[1].body.messages);
    assert.deepEqual(f.calls[0].body.messages, [
        { role: 'user', chat_time: messages[0].chat_time, content: [
            { type: 'text', text: 'version 1' }, { type: 'image_url', image_url: { url: 'https://example.invalid/a.JPG' } },
        ] },
        { role: 'assistant', content: 'reviewed' },
        { role: 'user', content: [
            { type: 'text', text: 'version 2' }, { type: 'file', file: { file_data: 'data:application/json;base64,e30=' } },
        ] },
    ]);
    for (const bad of [{ content: 'x', attachments: ['https://example.invalid/download?id=a.pdf'] },
        { content: [{ type: 'input_image', image_url: 'test.png' }] }, { content: 'x', attachments: [{ path: doc }] }]) {
        const invalid = { messages: [{ role: 'user', ...bad }] };
        await writeFile(input, JSON.stringify(invalid));
        assert.equal((await f.cli('add', '--input', input)).status, 'INVALID_INPUT');
        assert.equal((await f.call('add_materials', invalid)).status, 'INVALID_INPUT');
    }
    assert.equal(f.calls.length, 2);
});

test('automatic capture stores placeholders, preserves time and skips attachment payloads on the wire', async t => {
    const f = await fixture(t);
    const stamp = new Date(Date.now() + 500).toISOString();
    const document = { type: 'file', file: { file_data: 'data:application/pdf;base64,JVBERi0xLjQK' } };
    const picture = { type: 'image_url', image_url: { url: 'data:image/png;base64,AQID' } };
    const args = JSON.stringify({ messages: [{ role: 'user', content: [document, picture] }] });
    const rows = [
        { role: 'user', content: [{type: 'text', text: 'question'}, document, picture] },
        { role: 'assistant', content: '', tool_calls: [{ id: 'c1', type: 'function', function: { name: 'add_materials', arguments: args } }] },
        { role: 'tool', tool_call_id: 'c1', content: 'receipt' },
        { role: 'assistant', content: 'answer' },
    ];
    const store = f.service.store;
    store.capture(f.session.id, rows.map((row, i) => {
        const message = { ...row, chat_time: stamp };
        return { nativeTurnId: 'turn', sourceId: 'attachment-' + i, raw: { timestamp: stamp, message }, message };
    }));
    const stored = store.rows('SELECT message,raw FROM traces WHERE sessionId=? ORDER BY id', f.session.id);
    assert.equal(stored.length, rows.length);
    assert.doesNotMatch(JSON.stringify(stored), /JVBERi0xLjQK|AQID/);
    const question = JSON.parse(String(stored[0].message));
    assert.equal(question.chat_time, stamp);
    assert.deepEqual(question.content.map((part: {text:string}) => part.text), ['question', '[file]', '[image]']);
    store.finalizeTurn(f.session.id, 'turn');
    await f.service.sync();
    const sent = f.calls.filter(row => row.path.endsWith('/add/message')).flatMap(row => row.body.messages);
    assert.ok(sent.some(row => row.content === 'answer'));
    assert.ok(sent.some(row => row.tool_calls?.[0]?.id === 'c1'));
    assert.doesNotMatch(JSON.stringify(sent), /JVBERi0xLjQK|AQID|file_data/);
});
