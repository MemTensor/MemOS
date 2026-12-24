import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { processHook, hookOutput } from '../../src/adapters/_shared/hooks.ts';
import { type AgentEvent, type EventResult } from '../../src/adapters/types.ts';
import { setTimeout as delay } from 'node:timers/promises';
import { CloudClient } from '../../src/cloud/client.ts';
import { Configuration } from '../../src/config/config.ts';
import { PluginService, configureAgent } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

// hook-retrieval
{
  const ordinary = ['claude-code', 'codex-cli', 'qwen-code', 'factory-droid', 'zcode', 'trae', 'devin-cli', 'deepagents-dcode', 'workbuddy', 'codebuddy-cli', 'kimi-code'];
  function fixture() {
    const events: AgentEvent[] = [];
    const request = Object.assign(async (event: AgentEvent): Promise<EventResult> => {
      events.push(event);
      return { sessionId: 's', conversationId: 't', overview: 'OLD OVERVIEW', overviewDelivered: true,
        context: event.event === 'session-start' ? 'OLD OVERVIEW' : 'MATCHED MEMORY',
        retrieval: { status: 'FOUND', content: 'MATCHED MEMORY' } } as EventResult;
    }, { activation: async () => true });
    return { events, request };
  }

  test('generic JSON and plain-text submit hooks preserve original input and inject retrieval', async () => {
    for (const agent of ordinary) {
      const f = fixture();
      const output: any = await processHook(agent, { session_id: 'native', cwd: '/project', hook_event_name: 'UserPromptSubmit',
        prompt_id: 'turn', submitted_prompt: '  original input\nsecond line  ', prompt: 'EXPANDED INPUT' },
      { request: f.request, env: { HOME: '/nonexistent' }, emit: () => {} });
      assert.equal((f.events[0] as any).userInput, '  original input\nsecond line  ', agent);
      assert.match(typeof output === 'string' ? output : output.hookSpecificOutput.additionalContext, /MATCHED MEMORY/, agent);
      assert.match(JSON.stringify(output), /standalone shell command without chaining/, agent);
      assert.doesNotMatch(JSON.stringify(output), /retry once|retry hint/i, agent);
    }
  });

  test('Copilot searches raw prompt while preserving the transformed prompt for the model', async () => {
    const f = fixture();
    const result: any = await processHook('copilot-cli', { sessionId: 'native', cwd: '/project', timestamp: 1000,
      hook_event_name: 'userPromptTransformed', turn_id:'native-turn', prompt: 'original', transformedPrompt: 'TRANSFORMED', submitted_prompt: 'wrong' }, { request: f.request });
    assert.equal((f.events[0] as any).userInput, 'original');
    assert.ok(result.modifiedTransformedPrompt.startsWith('TRANSFORMED\n\n'));
    assert.match(result.modifiedTransformedPrompt,/MemOS usage guidance/);
    assert.ok(result.modifiedTransformedPrompt.endsWith('\n\nMATCHED MEMORY'));
  });

  test('Grok submit emits recalled context through the shared retrieval path without repeating a same-turn search', async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-grok-submit-retrieval-'));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-key' });
    const cwd = join(home, 'project');
    service.store.bindProject('Project', cwd, 'space', service.config.value.baseUrl, 'grok-build');
    const queries: string[] = [];
    const recall = '个人记忆\nPERSONAL_RECALL\n\n项目记忆\nPROJECT_RECALL';
    service.cloud.call = async (endpoint, body, identity) => {
      assert.equal(endpoint, 'search/memory');
      assert.equal(identity?.agentType, 'grok-build');
      assert.deepEqual((body as any).space_ids, ['space']);
      queries.push((body as any).query);
      return { content: recall } as any;
    };
    const request = Object.assign((event: AgentEvent) => service.event(event), {
      activation: () => service.activation({ agentType: 'grok-build', nativeSessionId: 'native', cwd }),
    });
    const input = { sessionId: 'native', cwd, hookEventName: 'UserPromptSubmit', promptId: 'turn-one', prompt: '  Grok original question  ' };
    for (let i = 0; i < 2; i++) {
      const output: any = await processHook('grok-build', input, { request });
      assert.equal(output.hookSpecificOutput.hookEventName, 'UserPromptSubmit');
      assert.ok(output.hookSpecificOutput.additionalContext.endsWith(recall));
      assert.match(output.hookSpecificOutput.additionalContext, /MemOS usage guidance/);
    }
    assert.deepEqual(queries, [input.prompt]);
    const tool: any = await processHook('grok-build', { sessionId: 'native', cwd, promptId: input.promptId,
      hookEventName: 'PostToolUse', toolName: 'read_file', toolCallId: 'call', toolResult: 'source' }, { request });
    assert.ok(tool.hookSpecificOutput.additionalContext.endsWith(recall));
    assert.equal(queries.length, 1, 'tool events reuse the shared current-turn retrieval cache');
    await processHook('grok-build', { ...input, promptId: 'turn-two', prompt: 'next question' }, { request });
    assert.deepEqual(queries, [input.prompt, 'next question']);
    await processHook('grok-build', { ...input, promptId: 'turn-three', prompt: '   ' }, { request });
    assert.equal(queries.length, 2, 'empty user input does not query the cloud');
    await processHook('grok-build', { ...input, promptId: 'turn-four', isMeta: true }, { request });
    assert.equal(queries.length, 2, 'injected messages do not query the cloud');
    service.cloud.call = async () => { throw new Error('fixture cloud unavailable'); };
    const failed: any = await processHook('grok-build', { ...input, promptId: 'turn-five' }, { request });
    assert.doesNotMatch(JSON.stringify(failed), /PERSONAL_RECALL|PROJECT_RECALL/, 'a failed new turn never reuses earlier recall');
  });

  test('empty or synthetic submissions do not carry a search query', async () => {
    for (const input of [{ submitted_prompt: ' \n ', prompt: 'expanded' }, { prompt: 'synthetic', isMeta: true }, {}]) {
      const f = fixture();
      await processHook('qwen-code', { session_id: 'native', cwd: '/project', hook_event_name: 'UserPromptSubmit', ...input }, { request: f.request });
      assert.equal((f.events[0] as any).userInput, undefined);
    }
  });

  test('WorkBuddy 5.13.1 can deliver the startup overview with only CODEBUDDY_PROJECT_DIR', async () => {
    const input = { session_id: 'native', hook_event_name: 'SessionStart', source: 'startup', client: 'WorkBuddy', version: '5.13.1' };
    const env = { CODEBUDDY_PROJECT_DIR: '/project' };
    const calls: string[] = [];
    const request = Object.assign(async (event: AgentEvent) => {
      calls.push(event.event, event.cwd);
      return { sessionId: '', conversationId: null, overview: 'STARTUP OVERVIEW', context: '' };
    }, {
      activation: async (_agent: string, cwd: string) => cwd === env.CODEBUDDY_PROJECT_DIR,
      delivered: async () => { calls.push('delivered'); },
    });
    await processHook('workbuddy', input, { env, request, emit: output => {
      assert.match(JSON.stringify(output), /STARTUP OVERVIEW/);
      calls.push('emitted');
    } });
    assert.deepEqual(calls, ['session-start', '/project', 'emitted', 'delivered']);
  });

  test('WorkBuddy project directory fallback is limited to unambiguous startup events', async () => {
    const f = fixture();
    const input = { session_id: 'native', hook_event_name: 'SessionStart' };
    const options = { request: f.request, env: { CODEBUDDY_PROJECT_DIR: '/fallback' } };
    for (const fields of [{ cwd: '/explicit' }, { workspaceRoot: '/explicit' }, { workspace_roots: ['/explicit'] }]) {
      await processHook('workbuddy', { ...input, ...fields }, options);
      assert.equal(f.events.at(-1)?.cwd, '/explicit');
    }
    const missing = /unambiguous workspace path required/;
    for (const env of [{}, { CODEBUDDY_PROJECT_DIR: 'relative' }, { CLAUDE_PROJECT_DIR: '/other' }])
      await assert.rejects(processHook('workbuddy', input, { ...options, env }), missing);
    await assert.rejects(processHook('workbuddy', { ...input, workspacePaths: ['/one', '/two'] }, options), missing);
    await assert.rejects(processHook('workbuddy', { ...input, hook_event_name: 'UserPromptSubmit' }, options), missing);
    await assert.rejects(processHook('codebuddy-cli', input, options), missing);
    assert.equal(f.events.length, 3);
  });

  test('WorkBuddy search input excludes its native user envelope', async () => {
    const f = fixture();
    const prompt = '<system-reminder data-role="user-context">HOST</system-reminder>\n<user_query>  question\nbody  </user_query>';
    await processHook('workbuddy', { session_id: 'native', cwd: '/project', generation_id: 'turn', hook_event_name: 'UserPromptSubmit', prompt }, { request: f.request });
    assert.equal((f.events[0] as any).userInput, '  question\nbody  ');
  });

  test('QwenWork and Antigravity derive query only from the verified current source user', async t => {
    const home = await mkdtemp(join(tmpdir(), 'hook-retrieval-')); t.after(() => rm(home, { recursive: true, force: true }));
    for (const agent of ['qwenwork-cn', 'antigravity-cli']) {
      const f = fixture(), path = join(home, agent + '.jsonl');
      await writeFile(path, [
        { type: 'user', sessionId: 'native', uuid: 'old', promptId: 'old', message: { role: 'user', content: 'OLD' } },
        { type: 'user', sessionId: 'native', uuid: 'new', promptId: 'new', message: { role: 'user', content: [{ type: 'text', text: '  current  ' }, { type: 'text', text: 'INJECTED', isMeta: true }] } },
        { type: 'user', sessionId: 'native', uuid: 'system', isMeta: true, message: { role: 'user', content: 'HOST' } },
      ].map(row => JSON.stringify(row)).join('\n'));
      await processHook(agent, { session_id: 'native', cwd: home, hook_event_name: agent === 'qwenwork-cn' ? 'UserPromptSubmit' : 'PreInvocation', transcript_path: path }, { request: f.request });
      assert.equal((f.events[0] as any).userInput, '  current  ', agent);
      const request = Object.assign(async (): Promise<EventResult> => ({
        sessionId: 's', conversationId: 't', overview: '', context: '', retrieval: { status: 'UNAVAILABLE', content: '' },
      }), { activation: async () => true });
      const failed = await processHook(agent, { session_id: 'native', cwd: home,
        hook_event_name: agent === 'qwenwork-cn' ? 'UserPromptSubmit' : 'PreInvocation', transcript_path: path }, { request });
      assert.match(JSON.stringify(failed), /Memory retrieval is temporarily unavailable/, agent);
    }
  });

  test('Cursor submit searches the raw prompt and injects combined recall before the model', async () => {
    const f = fixture();
    const output: any = await processHook('cursor-cli', { conversation_id: 'native', cwd: '/project', hook_event_name: 'beforeSubmitPrompt',
      generation_id: 'turn', prompt: ' original cursor input ', submitted_prompt: 'wrong' }, { request: f.request, env: { HOME: '/nonexistent' } });
    assert.equal((f.events[0] as any).userInput, ' original cursor input ');
    assert.equal(output.continue, true);
    assert.match(output.additional_context, /MATCHED MEMORY/);
  });

  test('Cursor carrier preserves recall within its 10000-character limit without identity text', async () => {
    const events: AgentEvent[] = [];
    const request = Object.assign(async (event: AgentEvent): Promise<EventResult> => {
      events.push(event);
      return { sessionId: 's', conversationId: 't', overview: '',
        context: '个人检索结果\n项目检索结果\n' + '中'.repeat(11000) };
    }, { activation: async () => true, createContext: async () => ({ createContext: 'create' }) });
    const output: any = await processHook('cursor-cli', { conversation_id: 'native', cwd: '/project', generation_id: 'turn',
      hook_event_name: 'beforeSubmitPrompt', prompt: 'query' }, { request, env: { HOME: '/nonexistent' } });
    assert.equal(output.continue, true);
    assert.ok(output.additional_context.length <= 10000);
    assert.match(output.additional_context, /个人检索结果\n项目检索结果/);
    assert.match(output.additional_context, /Retrieved content truncated/);
    assert.doesNotMatch(output.additional_context, /session-id:|conversation-id:|create-context:/);
  });

  test('Antigravity does not use an older transcript user for a different native turn', async t => {
    const home = await mkdtemp(join(tmpdir(), 'hook-retrieval-')); t.after(() => rm(home, { recursive: true, force: true }));
    const f = fixture(), path = join(home, 'source.jsonl');
    await writeFile(path, JSON.stringify({ id: 'old', role: 'user', content: 'OLDER USER' }));
    await processHook('antigravity-cli', { session_id: 'native', cwd: home, turn_id: 'new-turn',
      hook_event_name: 'PreInvocation', transcript_path: path }, { request: f.request });
    assert.equal((f.events[0] as any).userInput, undefined);
  });
}

// hook-deadline
{
  test('a submit deadline covers preparation and retrieval and never emits a late result', async () => {
    const emitted: unknown[] = [], received: any[] = [];
    const deadlineAt = Date.now() + 160;
    const request = Object.assign(async (event: any) => {
      received.push(event);
      await delay(240);
      return { sessionId: 's', conversationId: 't', overview: '', context: 'LATE_MEMORY' };
    }, { activation: async () => true, createContext: async () => {
      await delay(40);
      return { createContext: 'c' };
    } });
    await assert.rejects(processHook('qwen-code', { session_id: 's', cwd: '/fixture', turn_id: 't',
      hook_event_name: 'UserPromptSubmit', prompt: 'question' },
    { request, deadlineAt, emit: (value: unknown) => emitted.push(value) }), { name: 'TimeoutError' });
    await delay(250);
    assert.equal(received[0]?.deadlineAt, deadlineAt);
    assert.deepEqual(emitted, []);
  });

  test('an expired mutation budget is a known pre-send failure and remains retryable', async t => {
    const home=await mkdtemp(join(tmpdir(),'pm-budget-presend-'));
    t.after(()=>rm(home,{recursive:true,force:true}));
    const config=new Configuration(home);config.update({apiKey:'fixture'});
    const client=new CloudClient(config);t.after(()=>client.close());
    let requests=0;
    t.mock.method(globalThis,'fetch',async()=>{requests++;throw new Error('must not send');});
    await assert.rejects(client.call('create/space',{space_name:'fixture'},{},{deadlineAt:Date.now()-1}),
      (error:any)=>{assert.equal(error.uncertain,false);return true;});
    assert.equal(requests,0);
  });
}

// hook-initialization-deadline
{
  test('first project initialization and slow retrieval share one deadline across real local HTTP', async t => {
    const home=await mkdtemp(join(tmpdir(),'pm-first-prompt-budget-'));
    configureAgent(home,'qwen-code');
    const service=new PluginService(join(home,'data'),{home,codexRoots:[]});
    const cloud='http://127.0.0.1:19326/openmem/v1';
    service.configure({baseUrl:cloud,apiKey:'fixture'});
    const server=createLocalServer(service);
    await new Promise<void>(resolve=>server.listen(0,'127.0.0.1',resolve));
    const address=server.address();assert.ok(address&&typeof address!=='string');
    const previous=process.env.MEMOS_PM_URL;
    process.env.MEMOS_PM_URL=`http://127.0.0.1:${address.port}`;
    t.after(async()=>{
      await new Promise<void>(resolve=>server.close(()=>resolve()));
      await service.stop();
      if(previous===undefined)delete process.env.MEMOS_PM_URL;else process.env.MEMOS_PM_URL=previous;
      await rm(home,{recursive:true,force:true});
    });
    const fetch=globalThis.fetch,requests:string[]=[],emitted:unknown[]=[];
    let searchAborted=false;
    t.mock.method(globalThis,'fetch',async(url: string|URL|Request,init?:RequestInit)=>{
      if(!String(url).startsWith(cloud))return fetch(url,init);
      const endpoint=String(url).slice(cloud.length);requests.push(endpoint);
      assert.equal(endpoint,'/create/space');
      await delay(80,undefined,{signal:init!.signal!});
      return Response.json({code:0,data:{space_id:'new-space'}});
    });
    t.mock.method(service.cloud.searches,'post',async(url: string | URL, _headers: unknown, _body: unknown, signal: AbortSignal)=>{
      assert.equal(String(url),cloud+'/search/memory');
      requests.push('/search/memory');
      try { await delay(600,undefined,{signal}); }
      catch(error){searchAborted=true;throw error;}
      throw new Error('retrieval must be cancelled before completing');
    });
    await assert.rejects(processHook('qwen-code',{session_id:'native',cwd:join(home,'project'),turn_id:'user',
      hook_event_name:'UserPromptSubmit',prompt:'original first input'},
    {env:{HOME:home},deadlineAt:Date.now()+400,emit:value=>emitted.push(value)}),{name:'TimeoutError'});
    await t.waitFor(()=>assert.equal(searchAborted,true));
    assert.deepEqual(requests,['/create/space','/search/memory']);
    assert.deepEqual(emitted,[]);
    assert.equal(service.store.rows("SELECT id FROM recalls WHERE status='returned'").length,0);
    assert.deepEqual(service.store.memory.resolve('qwen-code',join(home,'project'))?.spaceIds,['new-space']);
  });
}

// cli-hooks
{
  for (const agent of ['cursor-cli','grok-build']) test(`${agent}: shell hooks leave commands free of identity exports`, () => {
    const result = {sessionId: 'current-session', conversationId: 'current-turn', context: '', overview: ''};
    for (const command of ['memos search "decision"', 'memos add "new decision"', 'memos add --space-id A --input materials.json', 'memos space create --name X --domain Y', 'memos space list', 'memos space bind --space-id A', 'memos space unbind --space-id A', 'pwd']) {
      const response = hookOutput(agent, 'PreToolUse', result, {
        tool_name: agent === 'cursor-cli' ? 'Shell' : 'run_terminal_command', tool_input: {command},
      });
      assert.deepEqual(response, agent === 'cursor-cli' ? {permission:'allow'} : '');
    }
  });
}
