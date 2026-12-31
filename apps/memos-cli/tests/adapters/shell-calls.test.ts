import test from 'node:test';
import assert from 'node:assert/strict';
import { ShellCalls } from '../../src/server/shell-calls.ts';

const call = { agentType: 'claude-code', sessionId: 's', turnId: 'p', callId: 'c', args: ['space', 'list'] };
const fixture = () => new ShellCalls(async () => ({ context: 'current' }));

test('spent and cancelled calls release capacity immediately without rearming their IDs', async () => {
  const calls = fixture();
  for (let i = 0; i < 1100; i++) {
    const item = { ...call, callId: String(i) };
    assert.ok((await calls.register(item)).registered);
    if (i % 2) calls.end(item);
    else assert.equal((await calls.redeem(item)).context, 'current');
  }
  for (const callId of ['0', '1']) {
    assert.equal((await calls.register({ ...call, callId, turnId: 'next' })).registered, false);
    assert.equal((await calls.redeem({ ...call, callId })).context, '');
  }
});

test('pending limits are per Agent and a completed call frees a slot in its own pool', async () => {
  const calls = fixture();
  for (let i = 0; i < 1024; i++) assert.ok((await calls.register({ ...call, callId: String(i) })).registered);
  assert.equal((await calls.register(call)).registered, false);
  for (const agentType of ['codex-cli', 'grok-build', 'cursor-cli', 'antigravity-cli'])
    assert.ok((await calls.register({ ...call, agentType })).registered);
  calls.end({ ...call, callId: '0' });
  assert.ok((await calls.register(call)).registered);
});

test('failed registration releases capacity but does not let a duplicate hook rearm the same ID', async () => {
  const calls = new ShellCalls(async ({nativeTurnId}) => {
    if (nativeTurnId === 'throw') throw Error('unavailable');
    return {context: nativeTurnId === 'ok' ? 'current' : ''};
  });
  for (let i = 0; i < 1024; i++) {
    const registration = calls.register({...call, turnId: i % 2 ? 'throw' : 'missing', callId: String(i)});
    if (i % 2) await assert.rejects(registration);
    else assert.equal((await registration).registered, false);
  }
  assert.equal((await calls.register({...call, turnId:'ok', callId:'1'})).registered, false);
  assert.ok((await calls.register({...call, turnId:'ok'})).registered);
});

test('end, clear and concurrent redemption invalidate an in-flight authorization', async () => {
  for (const operation of ['end', 'clear', 'duplicate']) {
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    const calls = new ShellCalls(async ({context}) => {
      if (context) await gate;
      return {context:'current'};
    });
    await calls.register(call);
    const first = calls.redeem(call);
    if (operation === 'end') calls.end(call);
    if (operation === 'clear') calls.clear();
    assert.equal((await calls.redeem(call)).context, '');
    release();
    assert.equal((await first).context, operation === 'duplicate' ? 'current' : '');
  }
});

test('only Claude has a ten minute approval window and replay protection expires on schedule', async t => {
  let now = Date.now();
  t.mock.method(Date, 'now', () => now);
  const calls = fixture();
  const cursor = {...call, agentType:'cursor-cli'};
  await calls.register(call);
  await calls.register(cursor);
  now += 60000;
  assert.equal((await calls.redeem(cursor)).context, '');
  assert.ok((await calls.register(cursor)).registered);
  assert.equal((await calls.redeem(call)).context, 'current');
  assert.equal((await calls.register(call)).registered, false);
  now += 540000;
  assert.ok((await calls.register(call)).registered);
});
