import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { createLocalServer } from '../../src/server/http.ts';
import { PluginService } from '../helpers/configured-service.ts';

// V8 can include part of the invalid input in the SyntaxError message.
const malformed = '{"part":demo_marker}';

test('invalid JSON stays out of hook stderr without changing Cursor fallback decisions', () => {
    for (const [adapter, event, status, stdout] of [
        ['cursor-cli', 'beforeSubmitPrompt', 0, '{"continue":true}'], ['cursor-cli', 'preToolUse', 1, ''],
        ['grok-build', 'PostToolUse', 0, ''],
    ] as const) {
        const entry = fileURLToPath(new URL('../../src/adapters/' + adapter + '/index.ts', import.meta.url));
        const result = spawnSync(process.execPath, [entry, event], {
            input: malformed, encoding: 'utf8', env: { ...process.env, MEMOS_PM_URL: 'http://127.0.0.1:1' },
        });
        assert.ifError(result.error);
        assert.equal(result.status, status);
        assert.equal(result.stdout, stdout);
        assert.doesNotMatch(result.stderr, /demo_marker/);
        assert.match(result.stderr, /Invalid JSON hook input/);
    }
});

test('invalid JSON stays out of local HTTP errors and stored diagnostics', async t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-json-privacy-'));
    const service = new PluginService(dir), server = createLocalServer(service);
    t.after(async () => {
        await new Promise<void>(done => server.close(() => done()));
        service.close();
        rmSync(dir, { recursive: true });
    });
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const response = await fetch('http://127.0.0.1:' + address.port + '/api/events', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: malformed,
    });
    assert.equal(response.status, 400);
    const body = await response.json();
    const rows = service.store.rows('SELECT message FROM diagnostics');
    assert.doesNotMatch(JSON.stringify([body, rows]), /demo_marker/);
    assert.deepEqual(body, { error: 'Invalid JSON request body' });
    assert.ok(rows.some(row => row.message === 'Invalid JSON request body'));
});
