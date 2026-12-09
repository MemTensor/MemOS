import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';

class Element {
  max = ''; placeholder = ''; value = ''; type = 'password'; textContent = ''; hidden = false; disabled = false; required = false; checked = false; className = ''; name = '';
  children: Element[] = []; elements: Record<string, Element> = {}; listeners: Record<string, (event?: any) => any> = {}; dataset = {};
  append(...nodes: Element[]) { this.children.push(...nodes); }
  replaceChildren(...nodes: Element[]) { this.children = nodes; }
  addEventListener(type: string, callback: (event?: any) => any) { this.listeners[type] = callback; }
  focus() {}
  setAttribute() {} querySelector() { return this.elements.submit; }
  get text(): string { return this.textContent + this.children.map(node => node.text).join(''); }
}
async function harness() {
  const nodes = new Map<string, Element>();
  const node = (id: string) => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id)!; };
  const form = node('#config-form');
  for (const name of ['apiKey', 'userId', 'historyUploadConfirmCount', 'historyLookbackCount', 'historyLookbackUnit', 'historyTurnLimit', 'submit']) {
    const field = new Element(); field.name = name; form.elements[name] = field;
  }
  const document = { querySelector: node, querySelectorAll: () => [], createElement: () => new Element(), addEventListener() {} };
  (globalThis as any).document = document;
  // @ts-expect-error Viewer is plain browser JavaScript.
  const view = await import('../viewer/view.js');
  let savedKey = 'abcdefghijkl';
  let revealKey = async () => ({ apiKey: savedKey });
  const requests: { path: string; options: any }[] = [];
  const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8')).replace(/^import .*?;\n/, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
  const context: any = { ...view, document, window: { location: { hash: '' }, addEventListener() {} }, fetch: async (path: string, options: any) => {
    requests.push({ path, options });
    if (path === '/api/config/reveal-key') return { ok: true, json: revealKey };
    const body = JSON.parse(options.body);
    if (body.apiKey !== undefined) savedKey = body.apiKey;
    return { ok: true, json: async () => ({ ...body, historyLimits: { days: 92, months: 3, turns: 50000 }, apiKey: undefined, apiKeyLength: savedKey.length, keyConfigured: !!savedKey }) };
  } };
  runInNewContext(source + `\nreload = async () => {}; globalThis.app = { setConfig(next) { config = next; }, renderSettings };`, context);
  context.app.setConfig({ apiMode: 'algorithm', authMode: 'none', baseUrl: 'https://example.invalid/custom/product', cloudProjectId: 'test1', userId: 'user', uploadMaxBytes: 39000, historyLookback: { count: 7, unit: 'days' }, historyTurnLimit: 1000, historyLimits: { days: 92, months: 3, turns: 50000 }, historyUploadConfirmCount: 100, connectionConfigured: true, keyConfigured: true, apiKeyLength: 12 });
  return { app: context.app, form, requests, clear: node('#clear-api-key'), toggle: node('#toggle-api-key'),
    dialog: node('#settings-dialog'), notice: node('#config-notice'), setReveal(fn: typeof revealKey) { revealKey = fn; } };
}

test('settings mask the saved Key and submit only an explicit replacement or clear', async () => {
  const html = await readFile(new URL('../viewer/index.html', import.meta.url), 'utf8');
  assert.doesNotMatch(html, /name="(?:apiMode|baseUrl|connectionTestSpaceId|authMode|cloudProjectId|uploadMaxBytes)"|id="test-connection"/);
  const h = await harness();
  h.app.renderSettings();
  const field = h.form.elements.apiKey!;
  assert.equal(field.value, '');
  assert.equal(field.placeholder, '*****');
  const save = async () => {
    await h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
    return JSON.parse(h.requests.at(-1)!.options.body);
  };
  const history = { historyUploadConfirmCount: 100, historyLookback: { count: 7, unit: 'days' }, historyTurnLimit: 1000 };
  assert.deepEqual(await save(), history);
  assert.equal(h.requests[0]!.path, '/api/config');
  field.value = 'new-key';
  assert.deepEqual(await save(), { ...history, apiKey: 'new-key', authMode: 'token' });
  assert.equal(field.placeholder, '*****');
  h.clear.listeners.click!();
  assert.equal(field.placeholder, '');
  assert.equal(h.requests.length, 2);
  assert.equal((await save()).apiKey, '');
});

test('settings reveal the saved Key only on demand and never submit viewing as a replacement', async () => {
  const h = await harness(); h.app.renderSettings();
  const field = h.form.elements.apiKey!;
  assert.equal(field.type, 'password'); assert.equal(h.requests.length, 0);
  await h.toggle.listeners.click!();
  assert.equal(field.type, 'text'); assert.equal(field.value, 'abcdefghijkl');
  assert.equal(h.toggle.textContent, '隐藏');
  assert.equal(h.requests[0]!.path, '/api/config/reveal-key');
  await h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
  assert.equal('apiKey' in JSON.parse(h.requests.at(-1)!.options.body), false);
  assert.equal(field.type, 'password'); assert.equal(field.value, '');
  await h.toggle.listeners.click!();
  await h.toggle.listeners.click!();
  assert.equal(field.type, 'password'); assert.equal(field.value, '');
  assert.equal(h.toggle.textContent, '显示');
});

test('settings toggle an entered replacement without fetching or losing the draft', async () => {
  const h = await harness(); h.app.renderSettings();
  const field = h.form.elements.apiKey!; field.value = 'replacement';
  h.form.listeners.input!({ target: field });
  await h.toggle.listeners.click!();
  assert.equal(field.type, 'text'); assert.equal(h.requests.length, 0);
  await h.toggle.listeners.click!();
  assert.equal(field.type, 'password'); assert.equal(field.value, 'replacement');
  await h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
  assert.equal(JSON.parse(h.requests[0]!.options.body).apiKey, 'replacement');
});

test('settings discard a revealed Key on close and ignore a reveal response after clearing', async () => {
  const h = await harness(); h.app.renderSettings();
  await h.toggle.listeners.click!(); h.dialog.listeners.close!();
  const field = h.form.elements.apiKey!;
  assert.equal(field.type, 'password'); assert.equal(field.value, '');
  let finish!: (value: { apiKey: string }) => void;
  let started!: () => void;
  const reading = new Promise<void>(resolve => { started = resolve; });
  h.setReveal(() => new Promise(resolve => { finish = resolve; started(); }));
  const pending = h.toggle.listeners.click!();
  await reading;
  h.clear.listeners.click!(); finish({ apiKey: 'old-saved-key' }); await pending;
  assert.equal(field.value, ''); assert.equal(field.type, 'password');
  assert.equal(field.placeholder, '');
});

test('a failed reveal keeps the Key hidden and allows another attempt', async () => {
  const h = await harness(); h.app.renderSettings();
  h.setReveal(async () => { throw new Error('read failed'); });
  await h.toggle.listeners.click!();
  assert.equal(h.form.elements.apiKey!.value, '');
  assert.equal(h.form.elements.apiKey!.type, 'password');
  assert.equal(h.toggle.disabled, false);
  assert.match(h.notice.text, /read failed/);
});

test('settings edit the history window and turn cap, using the bounds returned by the server', async () => {
  const h = await harness();
  h.app.renderSettings();
  const fields = h.form.elements;
  assert.equal(fields.historyLookbackUnit!.value, 'days');
  assert.equal(Number(fields.historyLookbackCount!.max), 92);
  fields.historyLookbackUnit!.value = 'months';
  h.form.listeners.change!({ target: fields.historyLookbackUnit });
  assert.equal(Number(fields.historyLookbackCount!.max), 3);
  assert.equal(Number(fields.historyTurnLimit!.max), 50000);
  fields.historyLookbackCount!.value = '2';
  fields.historyTurnLimit!.value = '2400';
  await h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
  assert.deepEqual(JSON.parse(h.requests.at(-1)!.options.body), {
    historyUploadConfirmCount: 100, historyLookback: { count: 2, unit: 'months' }, historyTurnLimit: 2400,
  });
});
