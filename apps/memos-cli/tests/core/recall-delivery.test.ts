import assert from 'node:assert/strict';
import { mkdtemp, readFile, readdir, rm, stat, symlink, utimes, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, isAbsolute, join } from 'node:path';
import test from 'node:test';
import { responseData } from '../../src/cloud/protocol.ts';
import { deliverRecall, pruneRecallFiles } from '../../src/recall/delivery.ts';
import { personalSearchContent } from '../../src/recall/format.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { accountSpaces, PluginService } from '../helpers/configured-service.ts';

const time = '2026-03-02T08:00:00.123+08:00';
test('recall groups preserve cloud order, source evidence, original time and archived status', () => {
    const data = {
        preference_detail_list: [{ preference: 'pref', chat_time: time }, { content: '' }],
        event_detail_list: [{ content: 'event', create_time: 'ignored' }],
        project_detail_list: {
            topics: [], experiences: [], timelines: [], episodes: [],
            decisions: [{ content: '[' + time + ' | author | archived] previous', chat_time: time },
                { content: 'current', chat_time: '2026-03-05', sources: [{ conversation_id: 'source' }] }],
            messages: [{ content: 'original input', chat_time: 1234567890 }],
        },
    };
    const before = structuredClone(data);
    const { content } = responseData('search/memory', data);
    assert.equal(content, [
        '个人记忆\nPreferences (1)\n- [personal memory time="' + time + '"] pref',
        'Events (1)\n- [personal] event',
        '项目记忆\nDecisions (2)\n- [decisions] [memory time="' + time + '" | author | archived] previous',
        '- [decisions memory time="2026-03-05"] current\n  来源 conversation_id="source"',
        'Messages (1)\n- [messages memory time="1234567890"] original input',
    ].join('\n\n'));
    assert.deepEqual(responseData('search/memory', data, true), before);
    assert.deepEqual(data, before);
    for (const payload of [{ data: ['a', 'b'] }, { results: ['a', 'b'] }])
        assert.equal(personalSearchContent(payload), 'Memories (2)\n- [personal] a\n\n- [personal] b');
    assert.equal(personalSearchContent({ data: { content: 'only' } }), 'Memories (1)\n- [personal] only');
});

test('oversized automatic results use a private per-turn file and leave explicit search intact', async t => {
    const home = await mkdtemp(join(tmpdir(), 'memos recall '));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-key' });
    accountSpaces(service, 'space');
    service.store.bindProject('Project', '/fixture/project', 'space', service.config.value.baseUrl, 'qwen-code');
    const content = '个人记忆\nMemories (1)\n- [personal] ' + '🐋'.repeat(5000) + 'FULL_TAIL\n\n项目记忆\nDecisions (1)\n- [decisions] final';
    service.cloud.call = async () => ({ content }) as any;
    const event = (turnKey: string) => service.event({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/fixture/project',
        event: 'turn-start', turnKey, userInput: 'query' });
    const [first, duplicate] = await Promise.all([event('one'), event('one')]);
    assert.equal(first.context, duplicate.context);
    assert.equal(first.context, first.retrieval?.content);
    assert.ok(first.context.length < 3500);
    assert.equal(Buffer.from(first.context).toString(), first.context);
    assert.match(first.context, /Memories \(1\)[\s\S]+Decisions \(1\)/);
    assert.doesNotMatch(first.context, /FULL_TAIL/);
    const path = JSON.parse(first.context.split('from ')[1]!.split('\n')[0]!);
    assert.ok(isAbsolute(path));
    assert.equal(await readFile(path, 'utf8'), content);
    if (process.platform !== 'win32') {
        assert.equal((await stat(path)).mode & 0o777, 0o600);
        assert.equal((await stat(dirname(path))).mode & 0o777, 0o700);
    }
    const manual = await service.search({ sessionId: first.sessionId, conversationId: first.conversationId!, query: 'query' });
    assert.equal(manual.data?.content, content);
    assert.equal((await readdir(dirname(path))).length, 1);
    const second = await event('two');
    assert.notEqual(first.context, second.context);
    const other = join(dirname(path), 'unrelated.txt');
    await writeFile(other, 'keep');
    for (const file of [path, other]) await utimes(file, 1, 1);
    await pruneRecallFiles(dirname(path));
    assert.equal((await readdir(dirname(path))).length, 2);
    await assert.rejects(readFile(path), { code: 'ENOENT' });
    assert.equal(await readFile(other, 'utf8'), 'keep');
    const secondFile = JSON.parse(second.context.split('from ')[1]!.split('\n')[0]!);
    await rm(secondFile);
    const cached = await event('two');
    assert.match(cached.context, /Full results are unavailable/);
    assert.ok(!cached.context.includes(secondFile));
});

test('short recalls stay inline and unsafe directories produce a bounded preview without a file link', async t => {
    const home = await mkdtemp(join(tmpdir(), 'memos-recall-'));
    t.after(() => rm(home, { recursive: true, force: true }));
    const dir = join(home, 'recall-files');
    assert.deepEqual(await deliverRecall(dir, 'a'.repeat(8000)), { content: 'a'.repeat(8000) });
    assert.deepEqual(await readdir(home), []);
    await symlink(home, dir, 'junction');
    const { content: excerpt } = await deliverRecall(dir, 'a'.repeat(8001));
    assert.match(excerpt, /could not be saved/);
    assert.ok(excerpt.length < 3200 && !excerpt.includes(dir));
    assert.deepEqual(await readdir(home), ['recall-files']);
});

test('automatic upload excludes a recall file read and its result only in the matching turn', () => {
    const path = '/home/data/recall-files/memos-recall-01234567-abcd-4321-9876-aabbccddeeff.txt';
    const rows = ['one', 'two'].flatMap(nativeTurnId => [
        { nativeTurnId, message: { role: 'assistant', content: 'keep', tool_calls: [{ id: 'read', function: {
            name: 'read_file', arguments: JSON.stringify({ path: nativeTurnId === 'one' ? path : 'user.txt' }) } }] } },
        { nativeTurnId, message: { role: 'tool', tool_call_id: 'read', content: nativeTurnId === 'one' ? 'SECRET_RECALL' : 'user file' } },
    ]);
    const filtered = JSON.stringify(filterUploadTraces(rows).map(row => row.message));
    assert.doesNotMatch(filtered, /SECRET_RECALL|memos-recall-/);
    assert.match(filtered, /user file/);
    assert.match(filtered, /keep/);
});
