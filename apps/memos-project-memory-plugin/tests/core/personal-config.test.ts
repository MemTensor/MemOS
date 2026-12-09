import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Configuration, connectionIdentity } from '../../src/config/config.ts';

function fixture(t: { after(fn: () => void): void }) {
    const root = mkdtempSync(join(tmpdir(), 'pm-personal-config-'));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    return { root, directory: join(root, 'plugin'), home: join(root, 'home') };
}

test('personal and project addresses are independent and environment overrides are never persisted', t => {
    const { directory, home } = fixture(t);
    const env = { MEMOS_PERSONAL_BASE_URL: 'https://personal.example/v1/', MEMOS_BASE_URL: 'https://fallback.example',
        MEMOS_PROJECT_BASE_URL: 'https://project.example/product/', MEMOS_API_KEY: 'environment-key' };
    const config = new Configuration(directory, { env, home });
    config.update({ baseUrl: 'https://saved-project.example', personalBaseUrl: 'https://saved-personal.example', apiKey: 'saved-key' });
    assert.equal(config.value.baseUrl, 'https://project.example/product');
    assert.equal(config.value.personalBaseUrl, 'https://personal.example/v1');
    assert.equal(config.value.apiKey, 'environment-key');
    const saved = JSON.parse(readFileSync(config.path, 'utf8'));
    assert.equal(saved.baseUrl, 'https://saved-project.example');
    assert.equal(saved.personalBaseUrl, 'https://saved-personal.example');
    assert.equal(saved.apiKey, 'saved-key');
    const reload = new Configuration(directory, { env: {}, home });
    assert.equal(reload.value.baseUrl, saved.baseUrl);
    assert.equal(reload.value.personalBaseUrl, saved.personalBaseUrl);
    assert.equal(reload.value.apiKey, saved.apiKey);
    assert.ok(!JSON.stringify(config.public()).includes('environment-key'));
});

test('the legacy base URL environment variable only affects personal cloud access', t => {
    const { directory, home } = fixture(t);
    const config = new Configuration(directory, { env: { MEMOS_BASE_URL: 'https://legacy.example/v1' }, home });
    assert.equal(config.value.personalBaseUrl, 'https://legacy.example/v1');
    assert.equal(config.value.baseUrl, 'https://legacy-personal.example.invalid/api/openmem/v1');
    const mode = config.value.apiMode;
    config.update({ personalBaseUrl: 'https://another.example' });
    assert.equal(config.value.apiMode, mode);
});

test('old cloud CLI scalar configuration migrates without overriding an existing plugin key', t => {
    const { directory, home } = fixture(t);
    mkdirSync(join(home, '.memos'), { recursive: true });
    writeFileSync(join(home, '.memos', 'config.yaml'), `platform:\n  api_key: 'legacy-key'\n  base_url: https://legacy.example/api/openmem/v1\ndefaults:\n  user_id: old-user\n  conversation_id: saved-conversation\n  agent_id: null\n  app_id: "app\\nvalue"\n  multi_view_enabled: true\n`);
    const config = new Configuration(directory, { env: {}, home });
    assert.equal(config.value.apiKey, 'legacy-key');
    assert.equal(config.value.personalBaseUrl, 'https://legacy.example/api/openmem/v1');
    assert.equal(config.value.userId, 'memos-cli');
    assert.equal(config.value.personalDefaults?.conversation_id, 'saved-conversation');
    assert.equal(config.value.personalDefaults?.multi_view_enabled, true);
    config.update({ apiKey: 'plugin-key', personalBaseUrl: 'https://plugin.example' });
    const reload = new Configuration(directory, { env: {}, home });
    assert.equal(reload.value.apiKey, 'plugin-key');
    assert.equal(reload.value.personalBaseUrl, 'https://plugin.example');
    reload.update({ apiKey: '' });
    assert.equal(new Configuration(directory, { env: {}, home }).value.apiKey, '');
});

test('personal defaults merge with cloud CLI environment defaults without writing overrides', t => {
    const { directory, home } = fixture(t);
    const config = new Configuration(directory, { env: { MEMOS_APP_ID: 'environment-app', MEMOS_USER_ID: 'ignored-user' }, home });
    config.update({ personalDefaults: { agent_id: 'agent', app_id: 'saved-app' } });
    config.update({ personalDefaults: { conversation_id: 'conversation' } });
    assert.equal(config.value.userId, 'memos-cli');
    assert.deepEqual(config.value.personalDefaults, { agent_id: 'agent', app_id: 'environment-app', conversation_id: 'conversation' });
    const saved = JSON.parse(readFileSync(config.path, 'utf8'));
    assert.equal(saved.personalDefaults.app_id, 'saved-app');
    assert.equal(saved.userId, 'memos-cli');
    assert.throws(() => config.update({ personalDefaults: { user_id: 'other-user' } }));
});

test('user normalization retains a durable pair of connection identities until storage migration succeeds', t => {
    const { directory, home } = fixture(t);
    mkdirSync(directory, { recursive: true });
    writeFileSync(join(directory, 'config.json'), JSON.stringify({ userId: 'old-user', installationId: 'installation',
        baseUrl: 'https://project.example', apiMode: 'engineering', authMode: 'token', apiKey: 'saved-key', paused: false }));
    const config = new Configuration(directory, { env: { MEMOS_API_KEY: 'other-key' }, home });
    assert.equal(config.value.userId, 'memos-cli');
    assert.ok(config.previousConnectionIdentity);
    assert.ok(config.migratedConnectionIdentity);
    assert.notEqual(config.previousConnectionIdentity, config.migratedConnectionIdentity);
    assert.notEqual(config.migratedConnectionIdentity, connectionIdentity(config.value));
    assert.ok(!JSON.stringify(config.public()).includes('previousConnectionIdentity'));
    const interrupted = new Configuration(directory, { env: {}, home });
    assert.equal(interrupted.previousConnectionIdentity, config.previousConnectionIdentity);
    assert.equal(interrupted.migratedConnectionIdentity, connectionIdentity(interrupted.value));
    interrupted.completeIdentityMigration();
    assert.equal(new Configuration(directory, { env: {}, home }).previousConnectionIdentity, undefined);
});

test('invalid service addresses fail before replacing persisted configuration', t => {
    const { directory, home } = fixture(t);
    const config = new Configuration(directory, { env: {}, home });
    const before = readFileSync(config.path, 'utf8');
    for (const personalBaseUrl of ['file:///tmp/cloud', 'https://user:secret@example.com', 'https://example.com?api_key=secret'])
        assert.throws(() => config.update({ personalBaseUrl }));
    assert.equal(readFileSync(config.path, 'utf8'), before);
    assert.throws(() => new Configuration(directory, { env: { MEMOS_PROJECT_BASE_URL: 'file:///tmp' }, home }));
});
