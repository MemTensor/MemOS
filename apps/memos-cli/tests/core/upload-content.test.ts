import test from 'node:test';
import assert from 'node:assert/strict';
import { type Message, type TraceInput } from '../../src/adapters/types.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { installAdapter } from '../../src/adapters/installer.ts';
import { PluginService } from '../../src/server/service.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';
import { mkdtempSync, rmSync } from 'node:fs';
import { Store, seedLegacyBatch } from '../helpers/configured-service.ts';
import { Configuration } from '../../src/config/config.ts';
import { filterBindRecords } from '../../src/adapters/_shared/bind-records.ts';
import { Store as ProductionStore } from '../../src/storage/store.ts';
import { projectSearchContent } from '../../src/recall/format.ts';

// upload-skill-projection
{
  const skillPath = '/fixture/.agents/skills/memos-project-memory/SKILL.md';
  type Row = { sourceId: string; sessionId: string; conversationId: string; raw: unknown; message: Message };
  function call(id: string, command: string) {
    return { id, type: 'function', function: { name: 'exec_command', arguments: JSON.stringify({ cmd: command }) } };
  }
  function row(sourceId: string, message: Message, sessionId = 'session', conversationId = 'turn', raw: unknown = {}): Row {
    return { sourceId, sessionId, conversationId, raw, message };
  }
  function pair(id: string, command: string, output: string, sessionId = 'session', conversationId = 'turn'): Row[] {
    return [row(`${id}-call`, { role: 'assistant', content: '', tool_calls: [call(id, command)] }, sessionId, conversationId),
      row(`${id}-result`, { role: 'tool', content: output, tool_call_id: id }, sessionId, conversationId)];
  }

  test('upload preserves Skill pairs, sibling tools and independent search without changing source rows', () => {
    const search = pair('search', 'memos search --query "SKILL.md"', 'SEARCH_RESULT');
    const rows = [
      row('calls', { role: 'assistant', content: 'Checking the task.', tool_calls: [call('skill', `cat ${skillPath}`), call('business', 'pwd')] }),
      row('skill-result', { role: 'tool', tool_call_id: 'skill', content: 'FULL_SKILL_BODY' }),
      row('business-result', { role: 'tool', tool_call_id: 'business', content: '/project' }),
      ...search,
    ];
    const original = structuredClone(rows);
    const projected = filterUploadTraces(rows, 'codex-cli');
    assert.deepEqual(rows, original, 'upload projection never redacts the stored/viewer input');
    assert.equal(projected.length, 5);
    assert.equal(projected[0]!.message.content, 'Checking the task.');
    assert.deepEqual(projected[0]!.message.tool_calls, rows[0]!.message.tool_calls);
    assert.equal(projected[1]!.message.tool_call_id, 'skill');
    assert.equal(projected[1]!.message.content, 'FULL_SKILL_BODY');
    assert.equal(projected[2]!.message.content, '/project');
    assert.deepEqual(projected[3]!.message.tool_calls, search[0]!.message.tool_calls);
    assert.equal(projected[4]!.message.content, 'SEARCH_RESULT');
  });

  test('reused call IDs remain isolated by local session and turn even without native metadata', () => {
    const rows = [...pair('same', `cat ${skillPath}`, 'FULL_SKILL_BODY', 'one'),
      ...pair('same', 'pwd', '/other-session', 'two'),
      ...pair('same', 'git status', 'clean', 'one', 'next-turn')];
    const projected = filterUploadTraces(rows, 'codex-cli');
    assert.equal(projected.length, 6);
    assert.deepEqual(projected.filter(item => item.message.role === 'tool').map(item => item.message.content), ['FULL_SKILL_BODY', '/other-session', 'clean']);
  });

  test('a proven duplicate wrapper never removes the independent search execution it contains', () => {
    const read = `cat ${skillPath}`, search = 'memos search --query backup';
    const rows = [row('wrapper-call', { role: 'assistant', content: '', tool_calls: [{ id: 'wrapper', type: 'function', function: {
      name: 'exec', arguments: `await Promise.all([tools.exec_command(${JSON.stringify({ cmd: read })}),tools.exec_command(${JSON.stringify({ cmd: search })})]);`,
    } }] }), ...pair('read', read, 'FULL_SKILL_BODY'), ...pair('search', search, 'SEARCH_RESULT')];
    for (const item of rows.slice(1)) item.raw = JSON.stringify({ type: 'event_msg', payload: { type: 'item_completed', item: { type: 'CommandExecution' } } });
    rows.push(row('wrapper-result', { role: 'tool', tool_call_id: 'wrapper', content: ['FULL_SKILL_BODY', 'SEARCH_RESULT'].map(output => ({
      type: 'text', text: JSON.stringify({ wall_time_seconds: 0.01, exit_code: 0, output }),
    })) }));
    const original = structuredClone(rows), projected = filterUploadTraces(rows, 'codex-cli');
    assert.deepEqual(rows, original);
    assert.deepEqual(projected.map(item => item.sourceId), ['read-call', 'read-result', 'search-call', 'search-result']);
    assert.equal(projected[1]!.message.content, 'FULL_SKILL_BODY');
    assert.deepEqual(projected[2]!.message.tool_calls, [call('search', search)]);
    assert.equal(projected[3]!.message.content, 'SEARCH_RESULT');
  });

  test('Codex matches plain exec output once per command within the native execution only', () => {
    const wrap = (output: string, ...extra: string[]) => {
      const inner = pair('inner', 'printf hello', 'hello\n');
      for (const item of inner) item.raw = { type: 'event_msg', payload: { type: 'item_completed', item: { type: 'CommandExecution' } } };
      return [row('outer-call', { role: 'assistant', content: '', tool_calls: [{ id: 'outer', type: 'function', function: {
        name: 'exec', arguments: 'text((await tools.exec_command({cmd:"printf hello"})).output)',
      } }] }), ...inner, row('outer-result', { role: 'tool', tool_call_id: 'outer', content: JSON.stringify(
        ['Script completed\nWall time 0.1 seconds\nOutput:\n', output, ...extra].map(text => ({type:'input_text',text}))) })];
    };
    const rows = wrap('hello'), original = structuredClone(rows);
    const ids = (input: Row[]) => filterUploadTraces(input, 'codex-cli').map(r => r.sourceId);
    assert.deepEqual(ids(rows), ['inner-call', 'inner-result']);
    assert.deepEqual(rows, original);
    for (const args of ['await eval(load("run"))("printf hello")', 'await tools.exec_command({cmd})', 'await tools.exec_command({cmd:`printf hello`})']) {
      const dynamic = wrap('hello');
      dynamic[0]!.message.tool_calls = [{ id:'outer', type:'function', function:{name:'exec',arguments:args} }];
      assert.deepEqual(ids(dynamic), ['inner-call', 'inner-result']);
    }
    const partial = wrap('hello', 'hello', 'summary');
    const second = pair('second', 'printf other', 'other');
    for (const item of second) item.raw = rows[1]!.raw;
    partial.splice(3, 0, ...second);
    const mixed = filterUploadTraces(partial, 'codex-cli');
    assert.deepEqual(mixed.map(r=>r.sourceId), partial.map(r=>r.sourceId));
    assert.deepEqual(JSON.parse(String(mixed.at(-1)!.message.content)).map((b: any)=>b.text), ['hello', 'summary']);
    const overlap = wrap('hello');
    overlap.splice(1, 0, row('another-call',{role:'assistant',content:'',tool_calls:[{id:'another',type:'function',function:{name:'exec',arguments:'run()'}}]}));
    overlap.push(row('another-result',{role:'tool',tool_call_id:'another',content:rows.at(-1)!.message.content}));
    assert.deepEqual(ids(overlap), overlap.map(r=>r.sourceId));
    assert.equal(ids(wrap('hello ')).length, 4);
    assert.equal(ids(wrap('different')).length, 4);
    assert.equal(ids(rows.slice(0, 3)).length, 3);
    assert.equal(filterUploadTraces(rows, 'claude-code').length, 4);
    const extra = filterUploadTraces(wrap('hello', 'summary'), 'codex-cli');
    assert.equal(extra.length, 4);
    assert.match(String(extra.at(-1)!.message.content), /summary/);
    assert.doesNotMatch(String(extra.at(-1)!.message.content), /hello/);
    for (const scope of [{originSessionId:'child'}, {nativeTurnId:'later'}]) {
      const isolated = rows.map((r, i) => ({...r, originSessionId:'main', nativeTurnId:'turn', ...([1,2].includes(i) && scope)}));
      assert.equal(ids(isolated).length, 4);
    }
    const siblings = ['main','child'].flatMap(originSessionId => rows.map(r => ({...r, originSessionId})));
    assert.deepEqual(ids(siblings), ['inner-call','inner-result','inner-call','inner-result']);
    const wire = filterUploadTraces(siblings,'codex-cli').map(r=>r.message);
    const idsOnWire = wire.flatMap(m=>m.tool_calls ?? []).map(c=>(c as {id:string}).id);
    assert.equal(new Set(idsOnWire).size,2);
    assert.deepEqual(wire.filter(m=>m.role==='tool').map(m=>m.tool_call_id),idsOnWire);
  });

  test('DSH stored raw strings retain native Skill correlation during upload projection', () => {
    const rows = [
      row('native-call', { role: 'assistant', content: '', tool_calls: [{ id: 'native', type: 'function', function: { name: 'skill', arguments: '{"name":"memos-project-memory"}' } }] }),
      row('native-result', { role: 'tool', tool_call_id: 'native', content: 'FULL_SKILL_BODY' }),
    ];
    for (const item of rows) item.raw = JSON.stringify({ type: 'message', message: item.message });
    const original = structuredClone(rows);
    const projected = filterUploadTraces(rows, 'deepseek-harness');
    assert.equal(projected.length, 2);
    assert.deepEqual(projected[0]!.message.tool_calls, rows[0]!.message.tool_calls);
    assert.equal(projected[1]!.message.tool_call_id, 'native');
    assert.equal(projected[1]!.message.content, 'FULL_SKILL_BODY');
    assert.deepEqual(rows, original);
  });
}

// skill-capture-upgrade
{
  async function fixture(t: test.TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-skill-upgrade-'));
    const installed = await installAdapter('claude-code', { home, cwd: home });
    const skill = installed.files.find(path => path.endsWith('/memos-memory/SKILL.md'))!;
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { service.close(); await rm(home, { recursive: true, force: true }); });
    service.configure({ baseUrl: 'https://fixture.invalid/api/openmem/v1', authMode: 'none' });
    const { uploads, call } = captureUploads(); service.cloud.call = call;
    const project = service.store.bindProject('Fixture', home, 'A', service.config.value.baseUrl, 'claude-code');
    service.store.db.exec("UPDATE agent_capture_periods SET startedAt='2020-01-01T00:00:00.000Z'; UPDATE capture_windows SET startedAt='2020-01-01T00:00:00.000Z'; UPDATE bindings SET boundAt='2020-01-01T00:00:00.000Z'");
    const identity = { agentType: 'claude-code', nativeSessionId: 'fixture', cwd: home, nativeTurnId: 'turn' };
    const records: TraceInput[] = [
      { sourceId: 'calls', nativeTurnId: 'turn', raw: { timestamp: '2026-01-01T00:00:00.000Z' }, message: { role: 'assistant', content: [
        { type: 'tool_use', id: 'skill', name: 'Read', input: { file_path: skill } },
        { type: 'tool_use', id: 'business', name: 'Bash', input: { command: 'pwd' } },
      ] } },
      { sourceId: 'results', nativeTurnId: 'turn', raw: { timestamp: '2026-01-01T00:00:01.000Z' }, message: { role: 'user', content: [
        { type: 'tool_result', tool_use_id: 'skill', content: 'PRIVATE_SKILL_BODY' },
        { type: 'tool_result', tool_use_id: 'business', content: '/project' },
      ] } },
    ];
    const context = await service.event({ ...identity, event: 'turn-start', records });
    seedLegacyBatch(service.store,context.sessionId,'turn');
    const source = service.store.rows('SELECT id,sourceId,raw,message FROM traces ORDER BY id').map(row => ({
      id: Number(row.id), sourceId: String(row.sourceId), nativeTurnId: 'turn', raw: JSON.parse(String(row.raw)), message: JSON.parse(String(row.message)),
    }));
    return { home, service, project, identity, context, source, uploads };
  }

  test('native replay restores legacy nested Skill receipts without changing accepted requests', async t => {
    const { service, context, source, uploads } = await fixture(t);
    await service.sync();
    const frozen = service.store.rows('SELECT * FROM batches');
    const receipts = service.store.rows('SELECT * FROM batch_deliveries');
    // Fixed historical payload: the current filter must never recreate old summaries.
    const legacy = structuredClone(source);
    for (const row of legacy) {
      row.message.content = row.message.content.map((block: Record<string, unknown>) => {
        if (block.type === 'tool_use' && block.id === 'skill') return {
          type: 'tool_use', id: 'skill', name: 'skill', input: { skill_name: 'memos-project-memory' }, status: 'started',
        };
        if (block.type === 'tool_result' && block.tool_use_id === 'skill') return {
          type: 'tool_result', tool_use_id: 'skill', name: 'skill',
          content: JSON.stringify({ skill_name: 'memos-project-memory', call_id: 'skill', status: 'unknown' }),
        };
        return block;
      });
      row.raw = { message: row.message };
    }
    assert.doesNotMatch(JSON.stringify(legacy), /PRIVATE_SKILL_BODY/);
    for (const row of legacy) service.store.db.prepare('UPDATE traces SET raw=?,message=? WHERE id=?').run(JSON.stringify(row.raw), JSON.stringify(row.message), Number(row.id));
    service.store.capture(context.sessionId, source);
    const restored = service.store.rows('SELECT id,sourceId,raw,message FROM traces ORDER BY id');
    assert.deepEqual(restored.map(row => JSON.parse(String(row.message))), source.map(row => row.message));
    assert.deepEqual(service.store.rows('SELECT * FROM batches'), frozen);
    assert.deepEqual(service.store.rows('SELECT * FROM batch_deliveries'), receipts);
    await service.sync(); assert.equal(uploads.length, 1);
  });
}

// skill-read-batches
{
  for (const attempts of [0, 1]) test(`DSH delayed Skill result ${attempts ? 'does not rewrite an attempted snapshot' : 'refreshes its unsent snapshot'}`, t => {
    const home = mkdtempSync(join(tmpdir(), 'pm-skill-late-'));
    const config = new Configuration(join(home, 'config'));
    config.update({ baseUrl: 'http://127.0.0.1:1', authMode: 'none' });
    const store = new Store(':memory:', config, home);
    t.after(() => { store.close(); rmSync(home, { recursive: true, force: true }); });
    store.bindProject('Fixture', home, 'space', config.value.baseUrl, 'deepseek-harness');
    store.db.exec("UPDATE agent_capture_periods SET startedAt='2020-01-01T00:00:00.000Z'; UPDATE capture_windows SET startedAt='2020-01-01T00:00:00.000Z'");
    const session = store.registerSession({ agentType: 'deepseek-harness', nativeSessionId: 'fixture', cwd: home });
    store.startTurn(session.id, 'turn');
    const toolCall = { id: 'skill', type: 'function', function: { name: 'skill', arguments: '{"name":"memos-project-memory"}' } };
    store.capture(session.id, [
      { sourceId: 'user', nativeTurnId: 'turn', raw: { timestamp: '2026-01-01T00:00:00.000Z' }, message: { role: 'user', source: { kind: 'user' }, content: 'Inspect the project.' } },
      { sourceId: 'call', nativeTurnId: 'turn', raw: { timestamp: '2026-01-01T00:00:00.000Z' }, message: { role: 'assistant', content: '', tool_calls: [toolCall] } },
    ].map(row => ({ ...row, raw: { ...row.raw, message: row.message } })));
    seedLegacyBatch(store, session.id, 'turn');
    const batch = store.batches()[0]!;
    assert.equal(batch.status, 'pending');
    assert.deepEqual(batch.messages[1]!.tool_calls, [toolCall]);
    store.updateBatch(batch.id, { attempts });
    const frozen = store.rows('SELECT * FROM batches');
    const output = JSON.stringify({ output: 'SKILL_BODY\nBUSINESS_OUTPUT', exit_code: 1 });
    store.capture(session.id, [{ sourceId: 'result', nativeTurnId: 'turn', raw: { timestamp: '2026-01-01T00:00:00.000Z' }, message: { role: 'tool', tool_call_id: 'skill', content: output } }].map(row => ({ ...row, raw: { ...row.raw, message: row.message } })));
    assert.equal(store.rows('SELECT message FROM traces').map(row => JSON.parse(String(row.message))).find(message => message.tool_call_id === 'skill').content, output);
    if (attempts) {
      assert.deepEqual(store.rows('SELECT * FROM batches'), frozen);
    } else {
      const refreshed = store.batches()[0]!;
      assert.equal(refreshed.status, 'pending');
      assert.equal(refreshed.messages.length, 3);
      assert.deepEqual(refreshed.messages[1]!.tool_calls, [toolCall]);
      assert.equal(refreshed.messages[2]!.tool_call_id, 'skill');
      assert.equal(refreshed.messages[2]!.content, output);
    }
  });
}

// tool-records
{
  const record = (sourceId: string, message: Message, session = 'session', turn = 'turn'): TraceInput & { originSessionId: string } => ({
    sourceId, nativeTurnId: turn, originSessionId: session, raw: { timestamp: '2026-01-01T00:00:00Z', privateBody: 'RAW_PRIVATE', message }, message,
  });

  test('bind blocks are removed individually without deleting text or Skill results', () => {
    const rows = [
      record('calls', { role: 'assistant', content: [{ type: 'text', text: 'KEEP' }, { type: 'tool_use', id: 'bind', name: 'Bash', input: { command: 'memos space bind --space-id private' } }, { type: 'tool_use', id: 'skill', name: 'Read', input: { path: '/fixture/skills/memos-project-memory/SKILL.md' } }] }),
      record('results', { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'bind', content: 'BIND_BODY' }, { type: 'tool_result', tool_use_id: 'skill', content: 'SKILL_BODY' }] }),
    ];
    const filtered = filterBindRecords(rows);
    assert.equal((filtered[0]!.message!.content as unknown[]).length, 2);
    assert.equal((filtered[1]!.message!.content as unknown[]).length, 1);
    assert.match(JSON.stringify(filtered), /SKILL_BODY/);
    assert.doesNotMatch(JSON.stringify(filtered), /BIND_BODY|RAW_PRIVATE/);
  });
}

// bind-records
{
  const call = (id: string, command: string): Message => ({ role: 'assistant', content: '', tool_calls: [{ id, type: 'function', function: { name: 'exec_command', arguments: JSON.stringify({ cmd: command }) } }] });
  const result = (id: string, content = 'BOUND_PRIVATE'): Message => ({ role: 'tool', tool_call_id: id, content });
  const row = (sourceId: string, message: Message, nativeTurnId = 'one'): TraceInput => ({ sourceId, nativeTurnId, raw: { timestamp: '2026-11-23T00:00:00Z', message }, message });

  test('capture keeps operation bodies private and correlates delayed results after restart', () => {
    for (const operation of ['bind', 'unbind']) {
      const directory = mkdtempSync(join(tmpdir(), 'pm-operation-records-')), file = join(directory, 'memory.sqlite');
      let store = new ProductionStore(file);
      try {
        const session = store.registerSession({ agentType: 'test', nativeSessionId: 'dialog', cwd: directory });
        store.startTurn(session.id, 'one');
        store.capture(session.id, [row('user', { role: 'user', content: '保留业务' }),
          row('call', call('operation', `memos space ${operation} --space-id secret-space`)),
          row('call-second', call('operation-second', `memos space ${operation} --space-id secret-space-second`))]);
        assert.doesNotMatch(JSON.stringify(store.rows('SELECT raw,message FROM traces')), /secret-space/);
        assert.deepEqual(store.sessionDetail(session.id).traces.map((trace: any) => trace.message.content), ['保留业务']);
        store.close(); store = new ProductionStore(file);
        store.capture(session.id, [row('result-second', result('operation-second', 'BOUND_PRIVATE_SECOND')),
          row('answer', { role: 'assistant', content: '业务继续' })]);
        store.capture(session.id, [row('result', result('operation'))]);
        assert.doesNotMatch(JSON.stringify(store.rows('SELECT raw,message FROM traces')), /BOUND_PRIVATE/);
        seedLegacyBatch(store, session.id, 'one');
        assert.deepEqual(store.batches()[0]!.messages.map(message => message.content), ['保留业务', '业务继续']);
        store.startTurn(session.id, 'two');
        store.capture(session.id, [row('business', result('operation', 'OTHER_TURN'), 'two')]);
        assert.match(JSON.stringify(store.sessionDetail(session.id)), /OTHER_TURN/);
      } finally { store.close(); rmSync(directory, { recursive: true, force: true }); }
    }
  });
}

// recall-format
{
  test('project search projects the allowlisted IDs, conversations and decision conflicts only', () => {
      const hit = {
          content: 'Current decision\ncontinued', id: 'decision-id', space_id: 'space-id', topic_id: 'topic-id', conversation_id: 'direct-conversation',
          message_id: 'hidden-message', episode_id: 'hidden-episode', domain: 'hidden-domain', relativity: 0.9,
          create_time: 'hidden-top-level-time', user_ids: ['hidden-top-level-user'],
          metadata: { secret: 'hidden-metadata' }, history: [{ content: 'hidden-history' }],
          sources: [
              { conversation_id: 'first-conversation', message_id: 'hidden-source-message', id: 'hidden-source-id' },
              { conversation_id: 'second-conversation', space_id: 'hidden-source-space' },
              { conversation_id: '  ', content: 'hidden-source-content' }, null, { conversation_id: 42 },
          ],
          conflicts: [
              { content: 'Conflicting decision', create_time: '2026-12-08T10:00:00+08:00', user_ids: ['member-a'],
                  id: 'hidden-conflict-id', sources: [{ conversation_id: 'hidden-conflict-conversation' }], history: ['hidden-conflict-history'] },
              { content: 'Another conflict', create_time: 3, user_ids: ['member-b', null, 12, ' '], reason: 'hidden-reason' },
              { content: ' ' }, null, { content: { text: 'hidden-invalid-content' } },
          ],
      };
      const input = { topics: [], decisions: [hit], experiences: [], timelines: [], episodes: [], messages: [] };
      const before = structuredClone(input);
      assert.equal(projectSearchContent(input),
          'Decisions (1)\n- [decisions id="decision-id" space_id="space-id" topic_id="topic-id" conversation_id="direct-conversation"] Current decision\n  continued'
          + '\n  来源 conversation_id="first-conversation"\n  来源 conversation_id="second-conversation"'
          + '\n  conflicts=[{"content":"Conflicting decision","create_time":"2026-12-08T10:00:00+08:00","user_ids":["member-a"]},{"content":"Another conflict","user_ids":["member-b"]}]');
      assert.deepEqual(input, before);
  });
}

test('Codex upload filters old auxiliary rows and scopes collaboration summaries to their original execution', () => {
  const hidden = [
    {type:'inter_agent_communication'}, {type:'dynamic_tools_updated'}, {type:'retained_context'}, {type:'realtime_item'},
    {type:'response_item',payload:{type:'function_call_output',id:'same',name:'browser_tabs'}},
    {type:'event_msg',payload:{type:'item_completed',item:{type:'FunctionCallOutput'}}},
  ].map(raw => ({raw,message:{role:'tool',tool_call_id:'same',content:'PRIVATE'}}));
  assert.equal(filterUploadTraces(hidden,'codex-cli').length,0);
  const pair = (originSessionId: string, name: string, content: string) => [
    {originSessionId, nativeTurnId:'t', raw:{},message:{role:'assistant',content:'',tool_calls:[{id:'same',type:'function',
        function:{name,arguments:'{"target":"worker","message":"PRIVATE"}'}}]}},
    {originSessionId, nativeTurnId:'t', raw:{},message:{role:'tool',tool_call_id:'same',content}},
  ];
  for (const action of ['send_message','followup_task','interrupt_agent','list_agents','spawn_agent','wait_agent','send_input','close_agent','resume_agent']) {
    const name = 'multi_agent_v1.' + action;
    const scoped = pair('root',name,'{"status":"completed","agents":["PRIVATE"]}');
    const other = pair('child','read','business');
    const result = filterUploadTraces([...scoped,...other],'codex-cli');
    assert.equal(result.length,4);
    assert.doesNotMatch(JSON.stringify(result.slice(0,2).map(row => row.message)),/PRIVATE/);
    assert.equal(result[3]!.message.content,'business');
    assert.match(JSON.stringify(scoped),/PRIVATE/);
    const partial = {role:'tool',tool_call_id:'same',name,content:'PRIVATE'};
    assert.doesNotMatch(JSON.stringify(filterUploadTraces([{message:partial}],'codex-cli')), /PRIVATE/);
    assert.match(JSON.stringify(filterUploadTraces(scoped,'claude-code')), /PRIVATE/);
  }
});
