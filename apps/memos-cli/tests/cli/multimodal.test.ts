import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, relative } from 'node:path';
import { readAddArgs } from '../../src/cli/add-input.ts';
import { help } from '../../src/cli/personal.ts';
import { run, type Request } from '../../src/cli/run.ts';

const imageUrl = 'https://example.org/image.png';
const fileUrl = 'https://example.org/report.pdf';

function capture() {
    const writes: { path: string; body: unknown }[] = [];
    const request: Request = async <T>(path: string, body: unknown) => {
        if (path === '/api/bind-context') return { context: 'current' } as T;
        writes.push({ path, body });
        return { ok: true, status: 'ACCEPTED' } as T;
    };
    return { writes, request };
}

test('add preserves ordered, repeated attachments and target on the host route', async () => {
    const { request, writes } = capture();
    const result = await run(['add', 'evidence', '--attach', imageUrl, fileUrl, '--space-id', 'A',
        '--attach', imageUrl, fileUrl], request, { MEMOS_PM_BIND_CONTEXT: 'current' });
    assert.equal(result.status, 'ACCEPTED');
    const image = { type: 'image_url', image_url: { url: imageUrl } };
    const file = { type: 'file', file: { file_data: fileUrl } };
    const content = [{ type: 'text', text: 'evidence' }, image, file, image, file];
    assert.deepEqual(writes, [{ path: '/api/add', body: { context: 'current', spaceId: 'A',
        input: { messages: [{ role: 'user', content }] } } }]);
});

test('attachment-only personal input and structured project input use the same local encoding', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'memos-cli-attachments-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const path = join(dir, '交付 报告.pdf');
    const bytes = Buffer.from('%PDF-1.4\n%%EOF');
    await writeFile(path, bytes);
    const local = relative(process.cwd(), path);
    const { request, writes } = capture();
    const result = await run(['add', '--attach', local, '--conversation-id', 'c1'], request, {});
    assert.equal(result.status, 'ACCEPTED');
    const messages = [{ role: 'user', content: [
        { type: 'file', file: { file_data: 'data:application/pdf;base64,' + bytes.toString('base64') } },
    ] }];
    assert.deepEqual(writes, [{ path: '/api/personal-memory', body: {
        command: 'add', input: { conversation_id: 'c1', messages },
    } }]);
    const json = join(dir, 'input.json');
    const conclusions = ['approved'];
    await writeFile(json, JSON.stringify({ conclusions, messages: [{ role: 'user', content: '', attachments: [local] }] }));
    assert.deepEqual(await readAddArgs(['--input', json, '--space-id', 'A']), { spaceId: 'A', input: { messages, conclusions } });
    for (const args of [['--attach', local], ['--input', json]]) {
        const invalid = await run(['add', ...args], request, {}, { absolutePathsOnly: true });
        assert.equal(invalid.status, 'INVALID_INPUT');
    }
    assert.equal(writes.length, 1);
});

test('add rejects incompatible or incomplete attachment arguments before dispatch', async () => {
    const { request, writes } = capture();
    for (const args of [
        ['--attach'], ['--attach', '--attach', imageUrl], ['--attach', ' '], ['--attach', fileUrl, '--input', '-'],
        ['--input', '-', '--attach', imageUrl], ['--attach', fileUrl, '--space-id', 'A'], ['--unknown', 'bad'],
        ['--attach', '--space-id', 'A'], ['--attach', fileUrl, '--attach'], ['--attach', fileUrl, '--unknown'],
        ['--image', imageUrl], ['--file', fileUrl], ['text', '--input', '-'],
    ]) assert.equal((await run(['add', ...args], request, {})).status, 'INVALID_INPUT', JSON.stringify(args));
    assert.equal(writes.length, 0);
    assert.deepEqual(await readAddArgs(['plain']), { text: 'plain' });
    assert.match(help(['add']), /--attach.*--input/);
});

test('structured input preserves attachments on their own messages and leaves text-only turns intact', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'memos-cli-messages-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const json = join(dir, 'input.json');
    const reply = { role: 'assistant', content: 'Please send the final version.' };
    await writeFile(json, JSON.stringify({ messages: [
        { role: 'user', content: 'draft', attachments: [imageUrl] },
        reply,
        { role: 'user', content: 'final', attachments: [fileUrl] },
    ] }));
    const result = await readAddArgs(['--input', json]);
    assert.deepEqual(result, { input: { messages: [
        { role: 'user', content: [{ type: 'text', text: 'draft' }, { type: 'image_url', image_url: { url: imageUrl } }] },
        reply,
        { role: 'user', content: [{ type: 'text', text: 'final' }, { type: 'file', file: { file_data: fileUrl } }] },
    ] } });
});
