import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate as tick } from 'node:timers/promises';
// @ts-expect-error Viewer modules are plain browser JavaScript.
import { TopicPager } from '../viewer/topic-pager.js';

function spaces(count: number) {
  return Array.from({ length: count }, (_, i) => ({
    space_id: String(i), space_name: 'Space ' + i, project_roots: ['/project/' + i],
  }));
}

function cloud(id: string, total: number, page = 1) {
  const offset = (page - 1) * 10;
  return { total, topic_detail_list: Array.from({ length: Math.min(10, total - offset) },
    (_, i) => ({ id: id + '-' + (offset + i) })) };
}

function deferred() {
  let release!: () => void;
  const wait = new Promise<void>(resolve => { release = resolve; });
  return { wait, release };
}

test('ordered pages span Spaces and reuse overflow without re-reading earlier pages', async () => {
  const counts = [3, 0, 5, 8, 12], calls: string[] = [];
  const gates = counts.map(deferred);
  const pager = new TopicPager(spaces(counts.length), async (id: string, page: number) => {
    calls.push(id + ':' + page);
    await gates[+id]!.wait;
    return cloud(id, counts[+id]!, page);
  });
  const progress: number[] = [];
  const loading = pager.load(1, () => progress.push(pager.page(1).topic_detail_list.length));
  gates[2]!.release();
  gates[1]!.release();
  await tick();
  assert.deepEqual(calls, ['0:1', '1:1', '2:1']);
  assert.equal(pager.page(1).topic_detail_list.length, 0);
  gates[0]!.release();
  await tick();
  assert.ok(progress.includes(3));
  assert.equal(pager.page(1).topic_detail_list.length, 8);
  gates[3]!.release();
  await loading;
  assert.equal(pager.page(1).total, undefined);
  assert.equal(pager.page(1).hasNext, true);
  gates[4]!.release();
  await pager.load(2);
  await pager.load(3);
  const pages = [1, 2, 3].map(n => pager.page(n));
  assert.deepEqual(pages.map(p => p.topic_detail_list.length), [10, 10, 8]);
  const rows = pages.flatMap(p => p.topic_detail_list);
  assert.deepEqual(rows.map(t => t.id), counts.flatMap((n, i) => Array.from({length: n}, (_, j) => i + '-' + j)));
  assert.deepEqual(rows[10], { ...spaces(4)[3], id: '3-2' });
  assert.equal(pages[2].total, 28);
  assert.equal(pages[2].pages, 3);
  await pager.load(1);
  assert.deepEqual(calls, ['0:1', '1:1', '2:1', '3:1', '4:1', '4:2']);
});

test('a full page does not wait on peers and scanning the empty tail requires explicit bounded clicks', async () => {
  const gate = deferred();
  let active = 0, peak = 0, calls = 0;
  const pager = new TopicPager(spaces(90), async (id: string) => {
    calls++;
    peak = Math.max(++active, peak);
    await (id === '0' ? Promise.resolve() : gate.wait);
    active--;
    return cloud(id, id === '0' ? 10 : 0);
  });
  await pager.load(1);
  assert.equal(pager.page(1).hasNext, false);
  assert.equal(pager.page(1).total, undefined);
  gate.release();
  await tick();
  assert.equal(calls, 3);
  assert.equal(peak, 3);
  for (let i = 0; i < 10 && pager.page(1).total === undefined; i++) {
    const before = calls;
    await pager.load(2);
    assert.ok(calls > before && calls - before <= 9);
  }
  assert.equal(calls, 90);
  assert.equal(pager.page(1).pages, 1);
  assert.equal(pager.page(1).total, 10);
});

test('a second page is only consumed when requested', async () => {
  const calls: string[] = [];
  const pager = new TopicPager(spaces(8), async (id: string) => {
    calls.push(id);
    return cloud(id, 10);
  });
  await pager.load(1);
  assert.deepEqual(calls, ['0', '1', '2']);
  assert.equal(pager.page(2).topic_detail_list.length, 0);
  await pager.load(2);
  assert.equal(pager.page(2).topic_detail_list.length, 10);
  assert.equal(pager.page(3).topic_detail_list.length, 0);
});

test('30 empty Spaces make progress once each without exhausting the account', async () => {
  const calls: string[] = [], checked: number[] = [];
  const pager = new TopicPager(spaces(90), async (id: string) => {
    calls.push(id);
    return cloud(id, id === '30' ? 10 : 0);
  });
  for (let n = 0; n < 4; n++) {
    const before = calls.length;
    await pager.load(1, () => checked.push(pager.page(1).checked));
    assert.ok(calls.length - before <= 9);
    if (n < 3) assert.equal(pager.page(1).checked, 9 * (n + 1));
  }
  assert.ok(checked.includes(30));
  assert.equal(pager.page(1).topic_detail_list.length, 10);
  assert.equal(calls.length, new Set(calls).size);
  assert.ok(calls.length <= 33);
});

test('a failed Space blocks later rows until explicit retry and preserves successful reads', async () => {
  const calls: string[] = [];
  const pager = new TopicPager(spaces(3), async (id: string) => {
    calls.push(id);
    if (id === '1' && calls.filter(i => i === id).length === 1) throw new Error('timeout');
    return cloud(id, 4);
  });
  await assert.rejects(pager.load(1), { message: 'timeout', spaceId: '1', cloudPage: 1 });
  assert.equal(pager.page(1).topic_detail_list.length, 4);
  assert.equal(pager.page(1).total, undefined);
  await pager.load(1);
  assert.equal(pager.page(1).topic_detail_list.length, 10);
  assert.deepEqual(calls, ['0', '1', '2', '1']);
});

test('concurrent clicks share a single bounded read across empty windows', async () => {
  const calls: string[] = [], gate = deferred();
  const pager = new TopicPager(spaces(10), async (id: string) => {
    calls.push(id);
    if (id === '1') await gate.wait;
    return cloud(id, id === '0' || id === '9' ? 10 : 0);
  });
  await pager.load(1);
  const progress: number[] = [];
  const foreground = pager.load(2, () => progress.push(pager.page(2).checked));
  const second = pager.load(2);
  gate.release();
  await Promise.all([foreground, second]);
  assert.equal(pager.page(2).total, 20);
  assert.ok(progress.length > 0);
  assert.deepEqual(calls, spaces(10).map(s => s.space_id));
});

test('failure retries only on explicit demand', async () => {
  const calls: number[] = [];
  const pager = new TopicPager(spaces(1), async (id: string, page: number) => {
    calls.push(page);
    if (page === 2 && calls.length === 2) throw new Error('timeout');
    return cloud(id, 25, page);
  });
  await pager.load(1);
  await assert.rejects(pager.load(2), /timeout/);
  assert.deepEqual(calls, [1, 2]);
  await pager.load(2);
  assert.equal(pager.page(2).hasNext, true);
  await pager.load(3);
  await pager.load(1);
  assert.deepEqual(calls, [1, 2, 2, 3]);
});

test('stop discards late results, suppresses callbacks and prevents further reads', async () => {
  let calls = 0, progress = 0;
  const gate = deferred();
  const pager = new TopicPager(spaces(10), async (id: string) => {
    calls++;
    await gate.wait;
    return cloud(id, 1);
  });
  const loading = pager.load(1, () => progress++);
  await tick();
  pager.stop();
  gate.release();
  await loading;
  assert.equal(progress, 0);
  assert.equal(calls, 3);
  assert.equal(pager.page(1).topic_detail_list.length, 0);
});

test('only the current request window is needed when two Spaces fill the page', async () => {
  const calls: string[] = [];
  const pager = new TopicPager(spaces(90), async (id: string) => {
    calls.push(id);
    return cloud(id, 5);
  });
  await pager.load(1);
  assert.deepEqual(calls, ['0', '1', '2']);
  assert.equal(pager.page(1).topic_detail_list.length, 10);
});

test('exact, empty and partial page boundaries have accurate totals at exhaustion', async () => {
  for (const total of [0, 1, 9, 10, 11, 20, 21]) {
    const pager = new TopicPager(spaces(1), async (id: string, page: number) => cloud(id, total, page));
    const pages = Math.ceil(total / 10);
    for (let n = 1; n <= Math.max(1, pages); n++) {
      await pager.load(n);
      const page = pager.page(n);
      assert.equal(page.topic_detail_list.length, Math.min(10, total - (n - 1) * 10));
      assert.equal(page.hasNext, n < pages);
      if (n >= pages) assert.deepEqual([page.total, page.pages], [total, pages]);
    }
  }
  const empty = new TopicPager([], () => assert.fail('unexpected read'));
  await empty.load(1);
  assert.equal(empty.page(1).total, 0);
});

test('reject drift before publishing inconsistent rows; IDs are unique within each Space', async () => {
  for (const bad of [cloud('0', 12, 2), cloud('0', 11, 1),
    { total: 11, topic_detail_list: [{ id: '0-1' }] }, { total: 11, topic_detail_list: [] }]) {
    const pager = new TopicPager(spaces(1), async (id: string, page: number) => page === 1 ? cloud(id, 11) : bad);
    await pager.load(1);
    await assert.rejects(pager.load(2), { code: 'TOPICS_CHANGED' });
    assert.equal(pager.page(2).topic_detail_list.length, 0);
  }
  const shared = new TopicPager(spaces(2), async () => ({ total: 1, topic_detail_list: [{ topic_id: 'same' }] }));
  await shared.load(1);
  assert.equal(shared.page(1).total, 2);
});
