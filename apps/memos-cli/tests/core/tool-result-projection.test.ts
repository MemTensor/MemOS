import test from 'node:test';
import assert from 'node:assert/strict';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import { serializeRequest } from '../../src/cloud/protocol.ts';
import { parseCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';

const time = '2026-12-21T06:34:51.833Z';
const text = JSON.stringify({path:'C:\\docs\\a', regex:'\\d+', inner:JSON.stringify({name:'"x"'})});
const block = {type:'text',text};
const envelope = {content:[block],isError:false};
const hook = {hook_event_name:'PostToolUse', toolOutputKind:'object'};
const copilot = {type:'tool.execution_complete'};
const workbuddy = {type:'function_call_result', toolOutputKind:'object'};
function project(agent: string, raw: object, name: string, content: unknown, extra = {}) {
    const rows = [{sourceId:'r',raw,message:{role:'tool',name,tool_call_id:'c',content:JSON.stringify(content),chat_time:time,...extra}}];
    const before = structuredClone(rows);
    const projected = filterUploadTraces(rows,agent);
    assert.deepEqual(rows,before);
    const body = messageRequest('fixture',{id:'s',agentType:agent},'space',projected.map(row=>row.message));
    const wire = JSON.parse(serializeRequest('add/message',body)).messages[0];
    assert.equal(wire.chat_time,time);
    assert.equal(wire.tool_call_id,'c');
    assert.ok(!JSON.stringify(body).includes('previousToolMessage'));
    return wire.content;
}

test('Codex MCP removes only the host envelope even if the native text is truncated', () => {
    const native = text + '…123 chars truncated…"}';
    const rows = [
        {type:'session_meta',payload:{id:'s',source:'cli',cwd:'/project'}},
        {type:'event_msg',payload:{type:'task_started',turn_id:'t'}},
        {type:'event_msg',payload:{type:'item_completed',turn_id:'t',completed_at_ms:Date.parse(time),
            item:{type:'McpToolCall',id:'c',server:'docs',tool:'list',status:'completed',arguments:{},
                result:{content:[{type:'text',text:native}],isError:false}}}},
    ].map((row,ordinal)=>JSON.stringify({...row,ordinal,timestamp:time})).join('\n')+'\n';
    const records = parseCodexRollout(rows).turns[0]!.records;
    const source = structuredClone(records);
    const result = filterUploadTraces(records,'codex-cli').at(-1)!.message;
    assert.equal(result.content,native);
    assert.equal(result.chat_time,time);
    assert.deepEqual(records,source);
});

test('known MCP, native tools and shell wrappers keep exact text', () => {
    const data = JSON.parse(text);
    assert.equal(project('workbuddy',workbuddy,'mcp__memos_project_memory__list',{type:'text',text:JSON.stringify([block])}),text);
    assert.equal(project('workbuddy',workbuddy,'Bash',block),text);
    assert.equal(project('copilot-cli',copilot,'memos',{content:text}),text);
    assert.equal(project('copilot-cli',copilot,'memos-list',{content:text,structuredContent:data}),text);
    assert.equal(project('grok-build',hook,'memos__list',{success:{content:[{text:{text}}],structuredContent:data}}),text);
    for (const agent of ['cursor-cli','qwen-code','factory-droid','trae','antigravity-cli','codebuddy-cli','devin-cli','deepagents-dcode','zcode'])
        assert.equal(project(agent,hook,'mcp__docs__list',envelope),text,agent);
    for (const [agent,type] of [['kimi-code','tool.result'],['copilot-cli','tool.execution_complete'],['qwenwork-cn','tool_result']] as const)
        assert.equal(project(agent,{type},'shell',text),text);
});

test('lossless CLI projection keeps exit status, exact JSON number literals and execution metadata', () => {
    const stdout = '{ "large":9007199254740993, "s":"a\\"b" }\n';
    const frame = {output:stdout,exitCode:0};
    const cursor = project('cursor-cli',hook,'Shell',frame);
    assert.ok(cursor.includes(stdout));
    assert.equal(JSON.parse(cursor).exitCode,0);
    const bash = {type:'Bash',output:[...Buffer.from(stdout)],output_for_prompt:JSON.stringify(frame),
        exit_code:0,command:'demo',current_dir:'/project',total_bytes:Buffer.byteLength(stdout),truncated:false};
    const grok = project('grok-build',hook,'run_terminal_command',bash);
    assert.ok(grok.includes(stdout));
    const parsed = JSON.parse(grok);
    assert.equal(parsed.command,'demo');
    assert.equal(parsed.exit_code,0);
    assert.equal(parsed.output_for_prompt,undefined);
    for (const changed of [{...bash,output:[255]}, {...bash,truncated:true}, {...bash,exit_code:1}])
        assert.equal(project('grok-build',hook,'run_terminal_command',changed),JSON.stringify(changed));
});

test('preserve ambiguous JSON, errors, non-equivalent structured data, annotations and literal stdout', () => {
    for (const body of [
        {...envelope,isError:true}, {...envelope,_meta:{id:'extra'}}, {...envelope,structuredContent:{other:true}},
        {content:[block,block]}, {content:[{...block,annotations:{audience:['user']}}]}, {content:[{type:'text',text:' '}]},
        {content:text,detailedContent:'more'}, {content:'{"id":9007199254740993}',structuredContent:{id:9007199254740992}}
    ]) assert.equal(project('copilot-cli',copilot,'memos',body),JSON.stringify(body));
    for (const body of [envelope,block,[block],{content:text},{output:text,exitCode:0}])
        assert.equal(project('codex-cli',{payload:{item:{type:'CommandExecution'}}},'exec_command',body),JSON.stringify(body));
    for (const body of [{output:text,exitCode:1},{output:text,exitCode:0,stderr:'warning'}])
        assert.equal(project('cursor-cli',hook,'Shell',body),JSON.stringify(body));
    assert.deepEqual(JSON.parse(project('workbuddy',workbuddy,'Bash',block,{isError:true})),
        {is_error:true,content:JSON.stringify(block)});
    assert.equal(project('workbuddy',workbuddy,'Bash',{type:'text',text:JSON.stringify([block])}),JSON.stringify([block]));
});

test('an already extracted text block can contain a literal example of an MCP response', () => {
    const content = JSON.stringify(envelope);
    const message = {role:'tool',name:'mcp__memos__list',tool_call_id:'c',content:[{type:'text',text:content}]};
    const [row] = filterUploadTraces([{sourceId:'r',raw:{type:'message',message},message}],'deepseek-harness');
    assert.equal(row!.message.content,content);
});

test('a result has the same projection when a later manifest omits the call', () => {
    const content = JSON.stringify(envelope);
    const call = { sourceId: 'c', raw: {}, message: { role: 'assistant', content: '',
        tool_calls: [{ id: 'c', function: { name: 'mcp__docs__list', arguments: '{}' } }] } };
    const result = { sourceId: 'r', raw: hook, message: { role: 'tool', content, tool_call_id: 'c' } };
    const full = filterUploadTraces([call, result], 'opencode-v2').at(-1);
    assert.deepEqual(full, filterUploadTraces([result], 'opencode-v2')[0]);
    assert.equal(full!.message.content, content);
});

test('literal stdout that resembles a host frame survives capture and repeated normalization', () => {
    const frame = { output: text, exitCode: 0 };
    for (const [agent, raw, name, value] of [
        ['workbuddy', { type: 'function_call_result', callId: 'c', name: 'Bash', output: JSON.stringify(block) }, 'Bash', block],
        ['cursor-cli', { hook_event_name:'PostToolUse', tool_response: JSON.stringify(frame) }, 'Shell', frame]
    ] as const) {
        const content = JSON.stringify(value);
        const source = { sourceId: 'r', raw, message: { role: 'tool', content, tool_call_id: 'c', name } };
        const stored = normalizeTaskTrace(agent, source)!;
        const replay = normalizeTaskTrace(agent, stored)!;
        for (const row of [source, stored, replay]) assert.equal(filterUploadTraces([row], agent)[0]!.message!.content, content);
    }
});

test('formatted business JSON can prove equivalence without rewriting the original text', () => {
    const data = { title: 'a  b', path: 'C:\\folder', nested: { note: '"quoted"' } };
    for (const formatted of [JSON.stringify(data, null, 2), JSON.stringify(data).replaceAll('":', '": ')]) {
        const result = { content: [{ type: 'text', text: formatted }], isError: false, structuredContent: data };
        assert.equal(project('codex-cli', {payload:{item:{type:'McpToolCall'}}}, '', result), formatted);
        assert.equal(project('copilot-cli', copilot, '', {content: formatted, structuredContent: data}), formatted);
    }
    for (const formatted of ['{ "n": 9007199254740993 }', '{ "n": 1, "n": 2 }', '{ "n": "a  b" }']) {
        const structuredContent = formatted.includes('a  b') ? { n: 'ab' } : JSON.parse(formatted);
        const body = { content: formatted, structuredContent };
        assert.equal(project('copilot-cli', copilot, '', body), JSON.stringify(body));
    }
});

test('Codex and Pi preserve literal MCP examples through the native parser and normalized replay', () => {
    const literal = JSON.stringify(envelope);
    const events = [
        {type:'session_meta',payload:{id:'s',source:'cli',cwd:'/project'}},
        {type:'event_msg',payload:{type:'task_started',turn_id:'t'}},
        {type:'event_msg',payload:{type:'item_completed',turn_id:'t',completed_at_ms:Date.parse(time),
            item:{type:'McpToolCall',id:'c',server:'docs',tool:'list',status:'completed',arguments:{},result:literal}}},
    ].map((row,ordinal)=>JSON.stringify({...row,ordinal,timestamp:time})).join('\n')+'\n';
    const result = parseCodexRollout(events).turns[0]!.records.at(-1)!;
    const pi = {sourceId:'pi',raw:{type:'tool_execution_end',toolCallId:'c',toolName:'mcp__docs__list',result:{content:literal}}};
    for (const [agent, source] of [['codex-cli', result], ['pi', pi], ['prime-agent', pi]] as const) {
        const record = normalizeTaskTrace(agent, source)!;
        assert.equal(filterUploadTraces([record], agent)[0]!.message!.content, literal, agent);
    }
});

test('an old WorkBuddy trace without original output type cannot prove a JSON wrapper', () => {
    assert.equal(project('workbuddy', { type: 'function_call_result' }, 'Bash', block), JSON.stringify(block));
    assert.equal(project('cursor-cli', { hook_event_name: 'PostToolUse' }, 'Shell', { output: text, exitCode: 0 }),
        JSON.stringify({ output: text, exitCode: 0 }));
});

test('structured WorkBuddy and shell objects remain distinguishable from literal output after capture', () => {
    const frame = { output: text, exitCode: 0 };
    const wb = normalizeTaskTrace('workbuddy', { sourceId: 'w',
        raw: { type: 'function_call_result', callId: 'c', name: 'Bash', output: block } })!;
    const cursor = normalizeTaskTrace('cursor-cli', { sourceId: 's',
        raw: { hook_event_name: 'PostToolUse', tool_response: frame },
        message: { role: 'tool', name: 'Shell', content: JSON.stringify(frame), tool_call_id: 'c' } })!;
    assert.equal(filterUploadTraces([wb], 'workbuddy')[0]!.message!.content, text);
    const body = filterUploadTraces([cursor], 'cursor-cli')[0]!.message!.content;
    assert.deepEqual(JSON.parse(String(body)), { exitCode: 0, output: JSON.parse(text) });
});
