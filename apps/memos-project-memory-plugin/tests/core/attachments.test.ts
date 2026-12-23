import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, rm, symlink, truncate, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { normalizeMessages } from '../../src/attachments/normalize.ts';
import { maxBodyBytes, PayloadTooLarge } from '../../src/adapters/_shared/client.ts';
import { explicitMessageRequest, messageRequest } from '../../src/cloud/upload.ts';

async function folder(t: test.TestContext) {
    const cwd = await mkdtemp(join(tmpdir(), 'memos-files-'));
    t.after(() => rm(cwd, { recursive: true, force: true }));
    return cwd;
}
const image = (url: string) => ({ type: 'image_url', image_url: { url } });
const file = (file_data: string) => ({ type: 'file', file: { file_data } });
const attached = (...attachments: unknown[]) => [{ role: 'user', content: '', attachments }];
const messages = (...content: unknown[]) => [{ role: 'user', content }];

test('local attachments use the MIME type for each supported extension and preserve source order', async t => {
    const cwd = await folder(t);
    const types = {
        jpg: 'image/jpeg', JPEG: 'image/jpeg', png: 'image/png', pdf: 'application/pdf',
        txt: 'text/plain', doc: 'application/msword', docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        json: 'application/json', md: 'text/markdown', xml: 'application/xml',
    };
    const input = [], expected = [];
    for (const [ext, mime] of Object.entries(types)) {
        const path = '报告 1.' + ext;
        const bytes = Buffer.from([0, 255, ext.length]);
        await writeFile(join(cwd, path), bytes);
        const block = mime.startsWith('image/') ? image : file;
        input.push(path);
        expected.push(block('data:' + mime + ';base64,' + bytes.toString('base64')));
    }
    assert.deepEqual(await normalizeMessages(attached(...input), { cwd }), messages(...expected));
    assert.equal(input[0], '报告 1.jpg');
});

test('only explicit attachments trigger reads and MCP cannot follow paths or links outside the project', async t => {
    const parent = await folder(t), cwd = join(parent, 'repo');
    await mkdir(cwd);
    await writeFile(join(parent, 'external.md'), 'outside');
    await symlink(join(parent, 'external.md'), join(cwd, 'link.md'));
    const options = { cwd, restrictToRoot: true };
    for (const source of ['link.md', '../external.md', join(parent, 'external.md')])
        await assert.rejects(normalizeMessages(attached(source), options), /inside the current project/);
    const text = messages({ type: 'text', text: '../external.md' });
    assert.deepEqual(await normalizeMessages(text, options), text);
    await assert.rejects(normalizeMessages(attached('missing.png'), options), /Cannot read/);
});

test('reject invalid inputs without echoing data, and enforce limits before upload', async t => {
    const cwd = await folder(t);
    for (const value of ['bad.gif', 'bad.exe', 'file:///bad.png', 'data:image/png;base64,AAAA',
        'data:application/pdf;base64,SECRET!!', '', null, { type: 'file', file: {} }, 'https://example.invalid/doc?name=foo.pdf'])
        await assert.rejects(normalizeMessages(attached(value), { cwd }), e => !String(e).includes('SECRET'));
    const url = 'https://example.invalid/report.pdf';
    const items = Array(20).fill(url);
    assert.deepEqual(await normalizeMessages(attached(...items), { cwd }), messages(...items.map(file)));
    await assert.rejects(normalizeMessages([...attached(...items), ...attached(url)], { cwd }), /20/);
    const path = join(cwd, 'large.pdf');
    await writeFile(path, '');
    await assert.rejects(normalizeMessages(attached(path), { cwd }), /nonempty/);
    await truncate(path, maxBodyBytes);
    await assert.rejects(normalizeMessages(attached(path), { cwd }), PayloadTooLarge);
});

test('explicit writes preserve images while automatic capture still replaces them', () => {
    const session = { id: 'session', agentType: 'test' };
    const input = messages(image('data:image/png;base64,AQID'));
    assert.deepEqual(explicitMessageRequest('u', session, 's', input).messages, input);
    assert.deepEqual(messageRequest('u', session, 's', input).messages, messages({ type: 'text', text: '[image]' }));
});

test('cloud error reports redact attachment bodies echoed by an upstream service', async () => {
    const { redactCloudText } = await import('../../src/cloud/client.ts');
    const safe = redactCloudText('bad data:application/pdf;base64,JVBERg== or data:image/png;base64,AQID', '');
    assert.equal(safe, 'bad [attachment] or [attachment]');
});

test('signed URLs preserve query parameters while extension detection uses the pathname', async () => {
    const jpg = 'https://example.invalid/asset.JpEg?signature=abc%3D&name=x.pdf';
    const pdf = 'https://example.invalid/v1/file.PDF#x.png';
    assert.deepEqual(await normalizeMessages(attached(jpg, pdf), { cwd: '', restrictToRoot: true }), messages(image(jpg), file(pdf)));
});

test('automatic captures replace structured documents in messages and tool arguments, leaving prose intact', () => {
    const session = { id: 'session', agentType: 'test' };
    const pdf = file('data:application/pdf;base64,JVBERg==');
    const args = { messages: [...messages(pdf), ...attached('https://example.invalid/private.pdf')] };
    const input = [...messages(pdf), {role:'assistant', content:'keep this text', tool_calls:[
        {id:'call', type:'function', function:{name:'add_materials', arguments:JSON.stringify(args)}},
    ]}];
    const result = messageRequest('u', session, 's', input);
    assert.doesNotMatch(JSON.stringify(result), /JVBERg|private.pdf/);
    assert.deepEqual(result.messages[0].content, [{type:'text',text:'[file]'}]);
    assert.deepEqual(result.messages[1].content, [{ type: 'text', text: 'keep this text' }]);
    assert.deepEqual(explicitMessageRequest('u', session, 's', messages(pdf)).messages, messages(pdf));
});
