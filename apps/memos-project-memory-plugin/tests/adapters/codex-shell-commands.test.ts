import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { codexShellCommand, codexShellHook } from '../../src/adapters/codex-cli/shell.ts';
import { commandName, help } from '../../src/cli/personal.ts';
import type { Request } from '../../src/cli/run.ts';
import { ShellCalls } from '../../src/server/shell-calls.ts';

function fixture() {
  const active = new Map<string, string>();
  const calls = new ShellCalls(async ({nativeSessionId, nativeTurnId, context}) => {
    const turn = active.get(String(nativeSessionId));
    const token = `private-${nativeSessionId}-${turn}`;
    return {context: turn && turn === nativeTurnId && (context === undefined || context === token) ? token : ''};
  });
  const business: {path: string; body: Record<string,unknown>; context: unknown}[] = [];
  const request: Request = async <T>(path: string, raw: unknown, headers?: Record<string, string>) => {
    const body = raw as Record<string,unknown>;
    switch (path) {
      case '/api/codex-shell-call': return await calls.register(body) as T;
      case '/api/codex-shell-context': return await calls.redeem(body) as T;
      case '/api/codex-shell-call/end': return calls.end(body) as T;
      case '/api/bind-context': return {context: [...active].some(([s,t]) => body.context === `private-${s}-${t}`) ? body.context : ''} as T;
      default:
        business.push({path, body, context: headers?.['x-memos-context'] ?? body.context});
        return {ok:true, status:'OK', data:{}, error:null} as T;
    }
  };
  const admit = async (session: string, turn: string, id: string, args: string[]) => {
    // Keep the command word literal and quote business strings (including embedded JSON).
    const escape = (s: string) => /^[a-zA-Z0-9_./:-]+$/.test(s) ? s : "'" + s.replaceAll("'", "'\\''") + "'";
    const event = {tool_name:'Bash', tool_use_id:id, session_id:session, turn_id:turn,
      tool_input:{command:'memos ' + args.map(escape).join(' ')}};
    const out = await codexShellHook('PreToolUse', event, request);
    assert.doesNotMatch(JSON.stringify(out ?? {}), /private-/);
    const env = {CODEX_THREAD_ID:session, CODEX_TOOL_CALL_ID:id, CODEX_SESSION_ID:session};
    return (actual = args) => codexShellCommand(actual, env, request);
  };
  return {active, admit, business};
}

test('every documented command and legacy alias carries the originating Codex token to its business endpoint', async t => {
  const root = await mkdtemp(join(tmpdir(),'memos-codex-correct-'));
  t.after(() => rm(root, {recursive:true, force:true}));
  const file = join(root,'fixture correction.json');
  await writeFile(file,JSON.stringify({content:'updated',reason:'fixture'}));
  const personal = '/api/personal-memory', admin = '/api/admin';
  const rows: [string[], string][] = [
    [['search','same query'],'/api/search'],
    [['add',"fixture user's text"],'/api/add'],
    [['correct','--memory-id','M','--input',file],'/api/add'],
    [['list'],personal], [['show','M'],personal], [['messages','--conversation-id','source-id'],personal],
    [['status','task-id'],personal], [['extract','--message','fixture text'],personal], [['feedback','fixture'],personal],
    [['delete','M'],personal], [['rerank','q','document'],personal], [['chat','question'],personal],
    [['kb','create','--name','kb'],personal], [['kb','remove','K'],personal],
    [['kb','add-file','--kb-id','K','--files','["fixture content"]'],personal],
    [['kb','get-file','--file-ids','["F"]'],personal], [['kb','list-file','--kb-id','K'],personal],
    [['kb','delete-file','--kb-id','K','--file-ids','["F"]'],personal],
    [['init','--agent','codex-cli'],admin], [['uninstall','--agent','codex-cli'],admin],
    [['config','show'],admin], [['config','get','defaults.app_id'],admin], [['config','set','defaults.app_id','fixture'],admin],
    [['space','list','--scope','project'],'/api/spaces/list'], [['space','create','--name','test'],'/api/create'],
    [['space','show','S'],'/api/spaces/show'], [['space','bind','--space-id','S'],'/api/bind-project'], [['space','unbind','--space-id','S'],'/api/unbind-project'],
  ];
  const documented = help().split('\n').filter(s => s.startsWith('memos ')).map(s => commandName(s.split(' ').slice(1)));
  assert.equal(documented.length,28);
  assert.deepEqual(rows.map(([args]) => commandName(args)).sort(), documented.sort());
  const aliases: [string[],string][] = [[['space','bind','--switch'],'/api/spaces/switch'],[['get'],personal],[['origin','M'],personal],[['message','--conversation-id','source-id'],personal]];
  const host = fixture(); host.active.set('A','one');
  for (const [i,[args,path]] of [...rows,...aliases].entries()) {
    await t.test(args.slice(0, ['kb','config','space'].includes(args[0]!) ? 2 : 1).join(' '), async () => {
      const before = host.business.length;
      const execute = await host.admit('A','one','call-'+i, [...args,'--format','json']);
      const result = await execute();
      assert.equal(result?.status,'OK',JSON.stringify(result));
      assert.equal(host.business.length,before+1, 'exactly one business operation');
      const receipt = host.business[before]!;
      assert.equal(receipt.path,path);
      assert.equal(receipt.context,'private-A-one');
      if ([admin,personal].includes(path)) assert.equal(receipt.body.command,commandName(args));
      assert.doesNotMatch(JSON.stringify(result),/private-/);
    });
  }
});

test('simultaneous same-argv writes and subsequent calls stay with their original session and user turn', async () => {
  const h = fixture(); h.active.set('A','one'); h.active.set('B','one');
  const args = ['add','same content'];
  const [a,b,delayed] = await Promise.all([h.admit('A','one','call-a',args),h.admit('B','one','call-b',args),h.admit('A','one','delayed',args)]);
  assert.deepEqual((await Promise.all([a(),b()])).map(r => r?.status), ['OK','OK']);
  assert.deepEqual(h.business.map(r => r.context).sort(),['private-A-one','private-B-one']);
  assert.equal((await (await h.admit('A','one','again',args))())?.status,'OK');
  assert.equal(h.business.at(-1)?.context,'private-A-one');
  h.active.set('A','two');
  assert.equal((await (await h.admit('A','two','current',args))())?.status,'OK');
  assert.equal(h.business.at(-1)?.context,'private-A-two');
  const count = h.business.length;
  assert.equal((await delayed())?.status,'CONTEXT_MISSING');
  assert.equal((await b())?.status,'CONTEXT_MISSING');
  assert.equal(h.business.length,count,'neither a delayed nor a replayed write may reach the write endpoint');
});


test('a receipt for a read cannot authorize a write, and a write receipt cannot select another target', async () => {
  const h = fixture(); h.active.set('A','one');
  const read = await h.admit('A','one','read',['kb','list-file','--kb-id','K']);
  const write = await h.admit('A','one','write',['add','fixture text','--space-id','S']);
  assert.equal((await read(['kb','remove','K']))?.status,'CONTEXT_MISSING');
  assert.equal((await write(['add','fixture text','--space-id','other']))?.status,'CONTEXT_MISSING');
  assert.deepEqual(h.business,[]);
});
