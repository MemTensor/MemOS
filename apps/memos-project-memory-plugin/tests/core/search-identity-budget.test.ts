import test from 'node:test';
import assert from 'node:assert/strict';
import { SearchIdentity } from '../../src/server/search-identity.ts';
import { ShellCalls } from '../../src/server/shell-calls.ts';
import { setTimeout as delay } from 'node:timers/promises';

const input = { sessionId: 'session', turnId: 'turn', callId: 'call', args: ['--format', 'json', 'search', 'find'] };

test('only Codex search carries unused registration time across approval and redemption', async t => {
    t.mock.timers.enable({apis: ['Date'], now: 10000});
    const calls = new ShellCalls(async () => {
        t.mock.timers.tick(600);
        return { context: 'token' };
    });
    t.after(() => calls.clear());
    assert.ok((await calls.register(input)).registered);
    t.mock.timers.tick(5000);
    const redeemed = await calls.redeem(input, {deadlineAt: Date.now() + 3000});
    assert.equal(redeemed.context, 'token');
    assert.equal(redeemed.identityDeadlineAt! - Date.now(), 1800);
    assert.equal((await calls.redeem(input)).context, '');
    for (const other of [{...input, callId:'add',args:['add','text']}, {...input,agentType:'claude-code'}]) {
        assert.ok((await calls.register(other)).registered);
        assert.deepEqual(await calls.redeem(other),{context:'token'});
    }
});

test('expired or cancelled registration cannot put a late token back in the shell queue', async t => {
    const calls = new ShellCalls(async () => { await delay(50); return { context:'late' }; });
    t.after(() => calls.clear());
    await assert.rejects(calls.register(input, { deadlineAt:Date.now()+15 }), {code:'IO_BUSY'});
    const ac=new AbortController();
    const second={...input,callId:'aborted'};
    const pending=calls.register(second,{signal:ac.signal});
    ac.abort();
    await assert.rejects(pending,{code:'IO_BUSY'});
    await delay(60);
    assert.equal((await calls.redeem(input)).context,'');
    assert.equal((await calls.redeem(second)).context,'');
});

test('cloud waits do not consume verification time, but each pre-send check does', async t => {
    t.mock.timers.enable({ apis: ['Date'], now: 10000 });
    const identity = new SearchIdentity();
    t.mock.timers.tick(600);
    identity.pause();
    t.mock.timers.tick(7000);
    await identity.recheck(async () => { t.mock.timers.tick(1100); });
    t.mock.timers.tick(7000);
    await assert.rejects(identity.recheck(async () => { t.mock.timers.tick(1301); }), { code: 'IO_BUSY' });
});

test('service discovery consumes the remaining identity time before redemption, including legacy CLI calls', async t => {
    t.mock.timers.enable({ apis: ['Date'], now: 10000 });
    const calls = new ShellCalls(async identity => {
        t.mock.timers.tick(identity.context ? 100 : 2300);
        return { context: 'token' };
    });
    t.after(() => calls.clear());
    for (const discovery of [400, 1200]) {
        const call = { ...input, callId: 'ticket-' + discovery };
        assert.ok((await calls.register(call)).registered);
        t.mock.timers.tick(7000);
        const deadlineAt = Date.now() + 3000;
        t.mock.timers.tick(discovery);
        if (discovery === 400) {
            const result = await calls.redeem(call, { deadlineAt });
            assert.equal(result.identityDeadlineAt! - Date.now(), 200);
        } else {
            await assert.rejects(calls.redeem(call, { deadlineAt }), { code: 'IO_BUSY' });
            assert.equal((await calls.redeem(call)).context, '');
        }
    }
});

test('Codex help flags do not select the search reader at either ticket stage', async t => {
    const calls = new ShellCalls(async (_identity, search) => {
        assert.equal(search, undefined);
        return { context: 'token' };
    });
    t.after(() => calls.clear());
    for (const flag of ['-h','--help']) {
        const call = { ...input, callId: flag, args: ['search', flag] };
        assert.ok((await calls.register(call)).registered);
        assert.equal((await calls.redeem(call)).context, 'token');
    }
});
