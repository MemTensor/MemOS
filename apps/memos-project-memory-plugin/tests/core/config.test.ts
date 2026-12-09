import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { Configuration, connectionError, connectionIdentity } from '../../src/config/config.ts';
import { prepareRequest, requestBody } from '../../src/cloud/protocol.ts';

test('engineering connections reject retired protocol settings and keep the shared address', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-config-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    const config = new Configuration(directory);
    config.update({ apiKey: 'fixture-key' });
    assert.equal(connectionError(config.value), undefined);
    for (const input of [{ apiMode: 'algorithm' }, { apiMode: 'engineering' }, { cloudProjectId: 'project' }])
        assert.throws(() => config.update(input as never), /不再支持/);
    assert.equal(Object.hasOwn(config.value, 'apiMode'), false);
    assert.equal(Object.hasOwn(config.public(), 'cloudProjectId'), false);
    assert.deepEqual(requestBody('add/message', {}), {});
    const custom = 'http://localhost/custom/openmem/v1';
    config.update({ baseUrl: custom });
    assert.equal(prepareRequest(config.value, 'search/memory', {}).url, custom + '/search/memory');
    assert.equal(new Configuration(directory).value.baseUrl, custom);
});

test('loading saved protocol settings removes them without changing current engineering connection identity', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-config-retired-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    const current = new Configuration(directory);
    current.update({ apiKey: 'fixture-key' });
    const identity = connectionIdentity(current.value);
    writeFileSync(current.path, JSON.stringify({ ...current.value, apiMode: 'engineering', cloudProjectId: 'unused' }));
    const loaded = new Configuration(directory);
    assert.equal(connectionIdentity(loaded.value), identity);
    const reloaded = new Configuration(directory);
    for (const value of [loaded.value, reloaded.value, loaded.public()]) {
        assert.equal(Object.hasOwn(value, 'apiMode'), false);
        assert.equal(Object.hasOwn(value, 'cloudProjectId'), false);
    }
});

test('new and legacy configs persist bounded automatic history settings independently of manual confirmation', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-auto-history-config-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    writeFileSync(join(directory, 'config.json'), JSON.stringify({ userId: 'fixture-user', installationId: 'fixture-install', baseUrl: 'http://localhost', apiKey: '', paused: false, historyUploadConfirmCount: 17 }));
    const config = new Configuration(directory);
    assert.deepEqual(config.public().historyLookback, { count: 7, unit: 'days' });
    assert.equal(config.public().historyTurnLimit, 1_000);
    const settings = { historyLookback: { count: 3, unit: 'months' as const }, historyTurnLimit: 50_000 };
    config.update(settings);
    const reload = new Configuration(directory);
    assert.deepEqual(reload.value.historyLookback, settings.historyLookback);
    assert.equal(reload.value.historyTurnLimit, settings.historyTurnLimit);
    assert.equal(reload.public().historyUploadConfirmCount, 17);
    for (const invalid of [
        { historyTurnLimit: 50_001 }, { historyTurnLimit: 0 }, { historyTurnLimit: 1.5 },
        { historyLookback: { count: 4, unit: 'months' } }, { historyLookback: { count: 93, unit: 'days' } },
        { historyLookback: { count: 0, unit: 'days' } }, { historyLookback: { count: '2', unit: 'days' } },
        { historyLookback: { count: 1, unit: 'weeks' } }, { historyLookback: null },
    ]) assert.throws(() => config.update(invalid as Parameters<Configuration['update']>[0]));
    assert.deepEqual(config.public(), reload.public());
});

test('history windows use the binding instant, local calendar time, and a clamped natural-month end', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-auto-history-window-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    const config = new Configuration(directory);
    const instant = (year: number, month: number, day: number) => new Date(year, month - 1, day, 19, 30, 20, 123).toISOString();
    const boundAt = instant(2024, 5, 31);
    assert.deepEqual(config.historyWindow(boundAt), { from: instant(2024, 5, 24), cutoff: boundAt, limit: 1_000 });
    config.update({ historyLookback: { count: 3, unit: 'months' }, historyTurnLimit: 1 });
    assert.deepEqual(config.historyWindow(boundAt), { from: instant(2024, 2, 29), cutoff: boundAt, limit: 1 });
    assert.equal(config.historyWindow(instant(2025, 3, 31)).from, instant(2024, 12, 31));
    config.update({ historyLookback: { count: 92, unit: 'days' } });
    assert.equal(config.historyWindow(instant(2025, 5, 31)).from, instant(2025, 2, 28));
    assert.equal(config.historyWindow(instant(2025, 5, 1)).from, instant(2025, 2, 1));
    assert.equal(config.historyWindow(instant(2025, 8, 31)).from, instant(2025, 5, 31));
});


test('connection identity isolates effective credentials and stays stable across restarts', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-credential-identity-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    const config = new Configuration(directory);
    config.update({ apiKey: 'fixture-account-a' });
    const original = connectionIdentity(config.value);
    assert.equal(connectionIdentity(new Configuration(directory).value), original);
    config.update({ apiKey: 'fixture-account-b' });
    assert.notEqual(connectionIdentity(config.value), original);
    assert.equal(connectionIdentity(new Configuration(directory).value), connectionIdentity(config.value));
    assert.ok(!connectionIdentity(config.value).includes('fixture-account-b'));
    assert.notEqual(connectionIdentity({ ...config.value, userId: 'other-user' }), connectionIdentity(config.value));
    assert.notEqual(connectionIdentity({ ...config.value, authMode: 'bearer' }), connectionIdentity(config.value));
    config.update({ authMode: 'none' });
    const anonymous = connectionIdentity(config.value);
    config.update({ apiKey: 'unused-key' });
    assert.equal(connectionIdentity(config.value), anonymous);
});

test('legacy configs initialize their installation identity once before deriving credential identity', t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-credential-config-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    writeFileSync(join(directory, 'config.json'), JSON.stringify({ userId: 'fixture-user', baseUrl: 'http://localhost', apiKey: 'fixture-key', paused: false }));
    const first = new Configuration(directory);
    assert.ok(first.value.installationId);
    const second = new Configuration(directory);
    assert.equal(second.value.installationId, first.value.installationId);
    assert.equal(connectionIdentity(second.value), connectionIdentity(first.value));
});
