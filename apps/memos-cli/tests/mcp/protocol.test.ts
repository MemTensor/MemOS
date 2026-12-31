import test from 'node:test';
import assert from 'node:assert/strict';
import { handleMcp } from '../../src/mcp/server.ts';
test('MCP write and status descriptions distinguish partial acceptance from processing failure', async () => {
    const list = await handleMcp({ jsonrpc: '2.0', id: 1, method: 'tools/list' });
    const descriptions = new Map<string, string>(list!.result.tools.map((tool: {name: string; description: string}) => [tool.name, tool.description]));
    for (const name of ['add_materials', 'add_conclusions']) {
        const description = descriptions.get(name)!;
        assert.match(description, /data\.deliveries.*PARTIAL/);
        assert.match(description, /Do not resubmit accepted or uncertain writes/i);
    }
    const status = descriptions.get('get_task_status')!;
    assert.match(status, /TASK_FAILED/);
    assert.match(status, /query error does not establish that the original submission failed/i);
});
test('MCP exposes exactly the eight project tools and rejects the former CLI dispatcher', async () => {
    const list = await handleMcp({ jsonrpc: '2.0', id: 1, method: 'tools/list' });
    assert.deepEqual(list!.result.tools.map((tool: {
        name: string;
    }) => tool.name), ['search_project_memory', 'list_topics', 'list_memories', 'get_memory', 'get_source_messages', 'add_materials', 'add_conclusions', 'get_task_status']);
    let calls = 0;
    const dependencies = { context: async () => 'private', run: async () => { calls++; return { ok: true, status: 'OK', data: {}, error: null }; } };
    for (const name of ['memos', 'delete', 'config', 'init', 'space_bind']) {
        const result = await handleMcp({ jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name, arguments: { args: ['delete', '--all'] } } }, dependencies);
        assert.equal(result!.result.isError, true);
    }
    assert.equal(calls, 0);
});
test('list_topics supports omitted arguments, but other required fields and invalid selectors still fail', async () => {
    const seen: unknown[] = [];
    const deps = {context:async ()=>'host',run:async (_name:string,args:unknown)=>{seen.push(args);return {ok:true};}};
    for (const params of [{name:'list_topics'},{name:'list_topics',arguments:{space_id:'bound'}},
        {name:'list_topics',arguments:{space_id:''}},{name:'list_memories'},{name:'get_task_status'}])
        await handleMcp({jsonrpc:'2.0',id:1,method:'tools/call',params},deps);
    assert.deepEqual(seen,[{},{space_id:'bound'}]);
});
test('protocol validates business arguments and keeps host metadata outside tool arguments/results', async () => {
    let seen: unknown;
    const dependencies = { context: async (meta: unknown) => { seen = meta; return 'private'; }, run: async (name: string, args: unknown, context: string) => { assert.equal(name, 'search_project_memory'); assert.deepEqual(args, { query: 'question' }); assert.equal(context, 'private'); return { ok: true, status: 'FOUND', data: { content: 'answer' }, error: null }; } };
    const params = { name: 'search_project_memory', arguments: { query: 'question' }, _meta: { threadId: 'host-thread' } };
    const result = await handleMcp({ jsonrpc: '2.0', id: 3, method: 'tools/call', params }, dependencies);
    assert.deepEqual(seen, params._meta);
    assert.match(result!.result.content[0].text, /answer/);
    assert.doesNotMatch(JSON.stringify(result), /private|host-thread/);
    for (const args of [{ query: 'q', context: 'forged' }, { query: '' }, { query: 'q', space_ids: [] }, { query: 7 }]) {
        const response = await handleMcp({ jsonrpc: '2.0', id: 4, method: 'tools/call', params: { ...params, arguments: args } }, dependencies);
        assert.equal(response!.result.isError, true);
    }
});
test('CLI stdio and the retained installation entry expose the same eight tools without loading legacy dispatch', async () => {
    const { spawnSync } = await import('node:child_process');
    const cases = [['../../src/cli/index.ts', ['mcp']], ['../../src/adapters/codex-cli/mcp.ts', []]] as const;
    for (const [file, args] of cases) {
        const response = spawnSync(process.execPath, [new URL(file, import.meta.url).pathname, ...args], { encoding: 'utf8', input: [
                JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list' }),
                JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'memos', arguments: { args: ['delete', '--all'] } } }),
                JSON.stringify({ jsonrpc: '2.0', id: 3, method: 'ping' }),
            ].join('\n') + '\n' });
        assert.equal(response.status, 0, response.stderr);
        const replies = response.stdout.trim().split('\n').map(line => JSON.parse(line));
        assert.equal(replies[0].result.tools.length, 8);
        assert.equal(replies[1].result.isError, true);
        assert.deepEqual(replies[2].result, {});
    }
});

test('only Codex search binds with a short identity deadline and passes it outside the cloud request body', async t => {
    const {currentBudget}=await import('../../src/adapters/_shared/deadline.ts');
    const start=Date.now();
    t.mock.timers.enable({apis:['Date'],now:start});
    for(const [agentType,name] of [['codex-cli','search_project_memory'],['claude-code','search_project_memory'],['codex-cli','list_topics']]) {
        const query=name==='list_topics'?{}:{query:'test'};
        const expected=agentType==='codex-cli' && name==='search_project_memory'?Date.now()+3000:undefined;
        let bound:number|undefined, sent:number|undefined;
        const result=await handleMcp({jsonrpc:'2.0',id:1,method:'tools/call',params:{name,arguments:query}},{
            agentType, context:async()=>{bound=currentBudget().deadlineAt;t.mock.timers.tick(900);return 'private';},
            run:async (_name,args,_context,deadlineAt?:number)=>{
                assert.equal(currentBudget().deadlineAt,undefined);
                assert.deepEqual(args,query);
                sent=deadlineAt;
                t.mock.timers.tick(7000);
                return {ok:true,status:'FOUND'};
            }
        });
        assert.equal(result!.result.structuredContent.status,'FOUND');
        assert.equal(bound,expected);
        assert.equal(sent,expected);
    }
});

test('Codex MCP search returns a retryable I/O code for late or stalled verification without running the tool', async t => {
    t.mock.timers.enable({apis:['Date'],now:Date.now()});
    for (const code of ['IO_BUSY','IO_STALLED']) {
        let calls=0;
        const result=await handleMcp({jsonrpc:'2.0',id:1,method:'tools/call',params:{name:'search_project_memory',arguments:{query:'q'}}},{
            agentType:'codex-cli',
            context:async()=>{if(code==='IO_STALLED')throw Object.assign(new Error('private'),{code});t.mock.timers.tick(3001);return 'private';},
            run:async()=>{calls++;return {ok:true};}
        });
        assert.equal(calls,0);
        assert.equal(result!.result.isError,true);
        assert.equal(result!.result.structuredContent.status,'UNAVAILABLE');
        assert.equal(result!.result.structuredContent.error.code,code);
        assert.doesNotMatch(JSON.stringify(result),/private|receipts/);
    }
});
