import assert from 'node:assert/strict';
import test, { type TestContext } from 'node:test';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';
import { LOCAL_API_VERSION } from '../../src/runtime/revision.ts';
import { currentBudget } from '../../src/adapters/_shared/deadline.ts';
import type { Request } from '../../src/cli/run.ts';
import { codexShellHook, codexShellCommand } from '../../src/adapters/codex-cli/shell.ts';

const args = ['search', 'shared query', '--format', 'json'];
const hook = { hook_event_name: 'PreToolUse', session_id: 'thread-a', turn_id: 'turn-a',
  tool_name: 'Bash', tool_use_id: 'exec-one', cwd: '/shared', tool_input: { command: "memos search 'shared query' --format json" } };
const claude = { MEMOS_PM_BIND_SESSION: JSON.stringify({agentType:'claude-code',nativeSessionId:'outer'}),
  CLAUDE_CODE_SESSION_ID:'outer' };
const host = { CODEX_THREAD_ID: 'thread-a', CODEX_SESSION_ID: 'thread-a', MEMOS_PM_CODEX_CALL_ID: 'exec-one' };

test('Codex Shell hook sends exact native ownership and argv privately, with only a public call reference in the command', async () => {
  const requests: unknown[] = [];
  const register: Request = async <T>(path: string, body: unknown) => {
    requests.push({path, body});
    return {registered: true} as T;
  };
  const reply = await codexShellHook('PreToolUse', hook, register);
  assert.deepEqual(requests, [{path:'/api/codex-shell-call', body:{sessionId:'thread-a', turnId:'turn-a', callId:'exec-one', args}}]);
  const serialized = JSON.stringify(reply);
  assert.match(serialized, /updatedInput/);
  assert.match(serialized, /exec-one/);
  assert.doesNotMatch(serialized, /thread-a|turn-a|MEMOS_PM_BIND_CONTEXT/);

  requests.length = 0;
  for (const command of ['ls', 'memos search "$QUERY"', 'memos search query | head', 'memos search foo && pwd']) {
    await codexShellHook('PreToolUse', {...hook, tool_input:{command}}, register);
  }
  assert.deepEqual(requests, []);
});

test('Codex CLI uses the same search entry on versions with and without a native shell call ID', async () => {
  for (const native of [{}, {CODEX_TOOL_CALL_ID: 'exec-one'}, claude, {...claude, CODEX_TOOL_CALL_ID:'exec-one'}]) {
    const requests: string[] = [];
    const route: Request = async <T>(path: string, body: any) => {
      requests.push(path);
      if (path === '/api/codex-shell-context') {
        assert.deepEqual(body, {sessionId: 'thread-a', callId: 'exec-one', args});
        return {context: 'fixture-private'} as T;
      }
      if (path === '/api/bind-context') return {context: body.context} as T;
      assert.equal(path, '/api/search');
      assert.deepEqual(body, {context:'fixture-private',query:'shared query'});
      return {ok:true,status:'FOUND',data:{content:'match'},error:null} as T;
    };
    const result = await codexShellCommand(args, {...host, ...native}, route);
    assert.equal(result?.status, 'FOUND');
    assert.deepEqual(requests, ['/api/codex-shell-context','/api/bind-context','/api/search']);
    assert.doesNotMatch(JSON.stringify(result), /fixture-private/);
  }
});

test('Codex CLI rejects conflicting shell identities without requesting someone else’s ticket', async () => {
  const never: Request = async () => { throw new Error('unexpected network request'); };
  for (const env of [{...host,CODEX_TOOL_CALL_ID:'different'}, {...host,CODEX_SESSION_ID:'thread-b'},
    {...host,...claude,CODEX_TOOL_CALL_ID:'different'}, {...host,...claude,CLAUDE_CODE_SESSION_ID:'other'}, {...host,...claude,MEMOS_PM_BIND_CONTEXT:'foreign'},
    {...host,MEMOS_PM_BIND_SESSION:claude.MEMOS_PM_BIND_SESSION.replace('claude-code','cursor-cli')},
    {...host,...claude,MEMOS_PM_CODEX_CALL_ID:undefined,CODEX_TOOL_CALL_ID:'exec-one'},
    {...host,CLAUDE_CODE_SESSION_ID:'inner',MEMOS_PM_CODEX_CALL_ID:undefined,CODEX_TOOL_CALL_ID:'exec-one'}]) {
    const result = await codexShellCommand(args, env, never);
    assert.equal(result?.status,'CONTEXT_MISSING');
  }
});

test('Shell accepts quoted multi-line writes and never rewrites permission requests, shell syntax or unknown commands', async () => {
  const seen: unknown[] = [];
  const register: Request = async <T>(_path: string, body: unknown) => {
    seen.push(body); return {registered: true} as T;
  };
  const direct = "memos add 'line one\nline two'";
  const event = {...hook, tool_input:{command:direct}};
  assert.ok(await codexShellHook('PreToolUse',event,register));
  assert.deepEqual(seen, [{sessionId:'thread-a',turnId:'turn-a',callId:'exec-one',args:['add','line one\nline two']}]);
  seen.length = 0;
  for (const command of ['memos add abc\nmemos delete M','memos kb unknown', 'memos add "$(pwd)"', 'memos uninstall --agent foo && pwd']) {
    assert.equal(await codexShellHook('PreToolUse',{...hook,tool_input:{command}},register),undefined);
  }
  assert.equal(await codexShellHook('PermissionRequest',event,register),undefined);
  assert.equal(await codexShellHook('PreToolUse',{...hook,tool_input:{command:direct,sandbox_permissions:'require_escalated'}},register),undefined);
  assert.equal(seen.length,0);
});

test('missing Codex shell receipts report confirmed PreToolUse hook problems with actionable codes', async () => {
  for (const [reason, code, message] of [
    ['untrusted', 'CODEX_HOOK_APPROVAL_REQUIRED', /Review hooks/],
    ['disabled', 'CODEX_HOOK_DISABLED', /enable/i],
    ['missing', 'CODEX_HOOK_MISSING', /update.*integration/i],
  ] as const) {
    const paths: string[] = [];
    const route: Request = async <T>(path: string, body: unknown) => {
      paths.push(path);
      if (path === '/api/codex-shell-context') return {context: ''} as T;
      assert.equal(path, '/api/adapters/codex-cli/authorization');
      assert.equal(body, undefined, 'reuse the read-only GET endpoint');
      return {status: 'pending', issues: [{eventName: 'PreToolUse', reason}]} as T;
    };
    const result = await codexShellCommand(args, host, route);
    assert.equal(result?.status, 'CONTEXT_MISSING');
    assert.deepEqual(result?.error, {code, message: result?.error?.message});
    assert.match(result?.error?.message ?? '', message);
    assert.doesNotMatch(result?.error?.message ?? '', /retry/i);
    assert.deepEqual(paths, ['/api/codex-shell-context', '/api/adapters/codex-cli/authorization']);
    paths.length = 0;
    const withoutCallId = await codexShellCommand(args, {CODEX_THREAD_ID: 'thread-a'}, route);
    assert.equal(withoutCallId?.error?.code, code);
    assert.deepEqual(paths, ['/api/adapters/codex-cli/authorization']);
  }
});

test('missing receipts do not blame Hook authorization without a confirmed PreToolUse issue', async () => {
  for (const authorization of [
    {status: 'active'}, {status: 'unknown'}, {status: 'pending'},
    {status: 'pending', issues: [{eventName: 'Stop', reason: 'untrusted'}]},
    new Error('inventory unavailable'),
  ]) {
    const route: Request = async <T>(path: string) => {
      if (path === '/api/codex-shell-context') return {context: ''} as T;
      assert.equal(path, '/api/adapters/codex-cli/authorization');
      if (authorization instanceof Error) throw authorization;
      return authorization as T;
    };
    const result = await codexShellCommand(args, host, route);
    assert.equal(result?.status, 'CONTEXT_MISSING');
    assert.equal(result?.error?.code, 'CODEX_SHELL_CONTEXT_MISSING');
    assert.doesNotMatch(result?.error?.message ?? '', /must.*trust|approval.*required|retry/i);
  }
});

test('conflicting Codex identities are distinguished before any ticket or authorization request', async () => {
  const route: Request = async () => { throw new Error('must not request'); };
  const result = await codexShellCommand(args, {...host, CODEX_SESSION_ID: 'other'}, route);
  assert.equal(result?.error?.code, 'CODEX_IDENTITY_MISMATCH');
  assert.doesNotMatch(result?.error?.message ?? '', /retry/i);
});

test('Codex search keeps its original argv and spends one identity budget across approval, redemption and binding', async t => {
  const start = Date.now();
  t.mock.timers.enable({apis:['Date'],now:start});
  const argv = ['--format','json','search','question'];
  let registered = 0, redeemed = 0, bound = 0, sent = 0;
  const request: Request = async <T>(path:string, raw:unknown, headers?:Record<string,string>) => {
    const body = raw as {args?:string[]};
    if (path === '/api/codex-shell-call') {
      assert.deepEqual(body.args, argv);
      registered = currentBudget().deadlineAt ?? 0;
      t.mock.timers.tick(1700);
      return {registered:true} as T;
    }
    if (path === '/api/codex-shell-context') {
      assert.deepEqual(body.args, argv);
      redeemed = currentBudget().deadlineAt ?? 0;
      assert.equal(Number(headers?.['x-memos-deadline-at']), Date.now() + 3000);
      t.mock.timers.tick(500);
      return {context:'private', identityDeadlineAt:Date.now()+800} as T;
    }
    if (path === '/api/bind-context') {
      bound = currentBudget().deadlineAt ?? 0;
      t.mock.timers.tick(700);
      return {context:'private'} as T;
    }
    assert.equal(path,'/api/search');
    assert.equal(currentBudget().deadlineAt,undefined);
    sent = Number(headers?.['x-memos-deadline-at']);
    assert.deepEqual(raw,{context:'private',query:'question'});
    t.mock.timers.tick(7000);
    return {ok:true,status:'FOUND',data:{content:'result'},error:null} as T;
  };
  const command = 'memos --format json search question';
  const rewrite = await codexShellHook('PreToolUse',{...hook,tool_input:{command}},request);
  assert.ok(rewrite && 'hookSpecificOutput' in rewrite);
  const env = Object.fromEntries(rewrite.hookSpecificOutput.updatedInput.command.slice(0,-command.length).trim().split(' ').map(s=>s.split('=')));
  t.mock.timers.tick(15_000);
  const result = await codexShellCommand(argv,{...host,...env},request);
  assert.equal(result?.status,'FOUND');
  assert.deepEqual([registered,redeemed,bound,sent],[start+3000,start+18000,start+18000,start+18000]);
});

test('failed Codex search registration carries only a fixed failure across the shell boundary and still retires the call', async () => {
  for (const code of ['IO_BUSY','IO_STALLED']) {
    const failure: Request = async () => { throw Object.assign(new Error('private text; $(do-not-run)'),{code}); };
    const response = await codexShellHook('PreToolUse',hook,failure);
    assert.ok(response && 'hookSpecificOutput' in response);
    const command = response.hookSpecificOutput.updatedInput.command;
    assert.ok(command?.endsWith(hook.tool_input.command));
    assert.doesNotMatch(command,/private|do-not-run|thread-a|turn-a|BIND_CONTEXT/);
    const env = Object.fromEntries(command.slice(0,-hook.tool_input.command.length).trim().split(' ').map(s=>s.split('=')));
    const result = spawnSync(process.execPath,[fileURLToPath(new URL('../../src/cli/index.ts', import.meta.url)),...args],{
      env:{...env,CODEX_THREAD_ID:'thread-a',MEMOS_PM_URL:'http://127.0.0.1:1'},encoding:'utf8',timeout:2500
    });
    assert.equal(result.status,1,result.stderr);
    const output = JSON.parse(result.stdout);
    assert.equal(output.status,'UNAVAILABLE');
    assert.equal(output.error.code,code);
    assert.doesNotMatch(result.stdout,/private|do-not-run|thread-a|turn-a/);
    const paths: string[] = [];
    await codexShellHook('PostToolUse',{...hook,tool_input:{command},tool_response:{stdout:result.stdout}},
      async <T>(path:string)=>{ paths.push(path);return {} as T; });
    assert.deepEqual(paths,['/api/codex-shell-call/end']);
  }
});

test('Codex search stops before a late bind can query the cloud, and preserves explicit I/O errors', async t => {
  t.mock.timers.enable({apis:['Date'],now:Date.now()});
  for (const stage of ['redeem','bind','late','search']) {
    const paths:string[]=[];
    const result=await codexShellCommand(args,host,async <T>(path:string)=>{
      paths.push(path);
      if (path==='/api/codex-shell-context' && stage!=='redeem') return {context:'private',identityDeadlineAt:Date.now()+50} as T;
      if (path==='/api/bind-context' && stage!=='bind') {
        if(stage==='late') t.mock.timers.tick(51);
        return {context:'private'} as T;
      }
      throw Object.assign(new Error('private'),{code:'IO_STALLED'});
    });
    assert.equal(result?.status,'UNAVAILABLE');
    assert.equal(result?.error?.code,stage==='late'?'IO_BUSY':'IO_STALLED');
    assert.equal(paths.includes('/api/search'),stage==='search');
    assert.ok(!paths.includes('/api/adapters/codex-cli/authorization'));
  }
});

async function hookFixture(t: TestContext, stallPath?: string) {
  const paths: string[] = [];
  const server = createServer((req, res) => {
    const path = req.url!.split('?')[0]!;
    req.resume();
    if (path === stallPath) { paths.push(path); return; }
    if (path === '/api/health') {
      res.end(JSON.stringify({service:'memos-project-memory-plugin',apiVersion:LOCAL_API_VERSION}));
      return;
    }
    paths.push(path);
    res.end(JSON.stringify({active:true, captured:true}));
  });
  server.listen(0, '127.0.0.1');
  t.after(() => {server.close();server.closeAllConnections();});
  await once(server,'listening');
  const address = server.address();
  assert.ok(address && typeof address !== 'string');
  const url = 'http://127.0.0.1:' + address.port;
  return async (input: unknown) => {
    paths.length = 0;
    const child = spawn(process.execPath, [fileURLToPath(new URL('../../src/adapters/codex-cli/index.ts', import.meta.url))], {
      env:{MEMOS_PM_URL:url}, timeout:4500
    });
    let out='',err='';
    child.stdout.on('data', chunk => out += chunk);
    child.stderr.on('data', chunk => err += chunk);
    child.stdin.end(JSON.stringify(input));
    const [code] = await once(child,'close');
    assert.equal(code,0,err || out);
    return {paths,out};
  };
}

test('Codex PostToolUse retires failed search calls without a second wake-up and still captures successful searches and writes', async t => {
  const invoke = await hookFixture(t);
  const failure = {ok:false,status:'UNAVAILABLE',data:null,error:{code:'IO_STALLED'}};
  const search = 'MEMOS_PM_CODEX_CALL_ID=exec-one ' + hook.tool_input.command;
  const samples = [
    {command:search, result:failure, skip:true},
    {command:'MEMOS_PM_CODEX_CALL_ID=exec-one MEMOS_PM_CODEX_SEARCH_MS=1800 '+hook.tool_input.command,
      result:{ok:true,status:'FOUND',data:{content:'ok'}}, skip:false},
    {command:search, result:{ok:true,status:'FOUND',data:{content:JSON.stringify(failure)}}, skip:false},
    {command:'memos add note', result:failure, skip:false},
    {command:search, result:{ok:true,status:'UNAVAILABLE',error:{code:'IO_BUSY'}}, skip:false},
    {command:search, result:{ok:false,status:'UNAVAILABLE',error:{code:'CLOUD_ERROR'}}, skip:false},
  ];
  for (const {command, result, skip} of samples) {
    const {paths,out} = await invoke({...hook,hook_event_name:'PostToolUse',tool_input:{command},
      tool_response:{stdout:JSON.stringify(result)}});
    assert.equal(out,'');
    assert.equal(paths[0],'/api/codex-shell-call/end');
    if (skip) assert.deepEqual(paths,['/api/codex-shell-call/end']);
    else assert.ok(paths.includes('/api/events'),JSON.stringify({command,result,paths}));
  }
});

test('a timed-out registration fails only an identified search, never authorizes it or changes ordinary commands', async t => {
  t.mock.timers.enable({apis:['Date'],now:Date.now()});
  const fail: Request = async <T>() => {
    t.mock.timers.tick(3001);
    return {registered:true} as T;
  };
  const response = await codexShellHook('PreToolUse',hook,fail);
  assert.match(JSON.stringify(response),/MEMOS_PM_CODEX_SEARCH_ERROR=IO_BUSY /);
  const conflict = await codexShellCommand(args,{...host,MEMOS_PM_CODEX_SEARCH_ERROR:'IO_BUSY',CODEX_SESSION_ID:'conflict'},fail);
  assert.equal(conflict?.error?.code,'CODEX_IDENTITY_MISMATCH');
  for (const command of ['memos add note','memos space list','memos search --help']) {
    let deadlineAt: number | undefined;
    const ordinary = await codexShellHook('PreToolUse',{...hook,tool_input:{command}},async () => {
      deadlineAt = currentBudget().deadlineAt;
      throw Object.assign(new Error('local failure'),{code:'IO_BUSY'});
    });
    assert.equal(deadlineAt,undefined);
    assert.equal(ordinary,undefined);
  }
});

test('a stalled health probe cannot hold the search Hook open beyond its identity budget', async t => {
  const invoke = await hookFixture(t, '/api/health');
  const {paths,out} = await invoke(hook);
  assert.deepEqual(paths,['/api/health']);
  assert.match(out,/MEMOS_PM_CODEX_SEARCH_ERROR=IO_BUSY /);
});

test('a failed search exits promptly even if its ticket retirement does not respond', async t => {
  const invoke = await hookFixture(t,'/api/codex-shell-call/end');
  const command='MEMOS_PM_CODEX_CALL_ID=exec-one MEMOS_PM_CODEX_SEARCH_ERROR=IO_BUSY '+hook.tool_input.command;
  const { paths, out } = await invoke({...hook, hook_event_name:'PostToolUse', tool_input:{command}});
  assert.deepEqual(paths,['/api/codex-shell-call/end']);
  assert.equal(out,'');
});

test('a held service startup lock cannot keep the search Hook alive after identity timeout', async t => {
  const root=await mkdtemp(join(tmpdir(),'memos-search-lock-'));
  t.after(()=>rm(root,{recursive:true,force:true}));
  const config=join(root,'.memos-project-memory','adapters');
  await mkdir(config,{recursive:true});
  await writeFile(join(config,'codex-cli.json'),JSON.stringify({installed:true,installedAt:new Date().toISOString()}));
  await writeFile(join(root,'service.startup.lock'),JSON.stringify({pid:process.pid}));
  const child=spawn(process.execPath,[fileURLToPath(new URL('../../src/adapters/codex-cli/index.ts',import.meta.url))],{
    env:{HOME:root,MEMOS_PM_DATA_DIR:root},timeout:4500
  });
  let out='';
  child.stdout.on('data',chunk=>out+=chunk);
  child.stdin.end(JSON.stringify(hook));
  const [code]=await once(child,'close');
  assert.equal(code,0,out);
  assert.match(out,/MEMOS_PM_CODEX_SEARCH_ERROR=IO_BUSY /);
});
