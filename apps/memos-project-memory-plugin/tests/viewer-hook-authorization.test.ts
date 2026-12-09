import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';

class Element {
  children: Element[] = []; textContent = ''; hidden = false; disabled = false; className = ''; elements = {}; dataset = {};
  listeners: Record<string, (event?: any) => any> = {};
  append(...nodes: Element[]) { this.children.push(...nodes); }
  replaceChildren(...nodes: Element[]) { this.children = nodes; }
  addEventListener(type: string, callback: (event?: any) => any) { this.listeners[type] = callback; }
  setAttribute() {}
  get text(): string { return this.textContent + this.children.map(node => node.text).join(''); }
}
const all = (node: Element): Element[] => [node, ...node.children.flatMap(all)];
test('Viewer keeps Codex pending until recheck confirms trust and never treats a failed check as active', async () => {
  const nodes = new Map<string, Element>();
  const node = (id: string) => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id)!; };
  const document = { querySelector: node, querySelectorAll: () => [], createElement: () => new Element(), addEventListener() {} };
  (globalThis as any).document = document;
  // @ts-expect-error Viewer is browser JavaScript.
  const view = await import('../viewer/view.js');
  let status = 'pending', unavailable = false;
  const requests: string[] = [];
  const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8'))
    .replace(/^import .*?;\n/, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
  const context: any = { ...view, document, window: { location: { hash: '#agents' }, addEventListener() {} },
    fetch: async (path: string) => {
      requests.push(path);
      if (unavailable && path.endsWith('/authorization')) throw new Error('offline');
      return { ok: true, json: async () => path === '/api/adapters'
        ? [{ id: 'codex-cli', name: 'Codex', installed: true, limitations: ['Hook trust'] }]
        : path.endsWith('/authorization') ? { status } : { installed: true, authorization: { status } } };
    } };
  runInNewContext(source + '\nreload = renderAgents; globalThis.app = { renderAgents, changeAdapter };', context);
  await context.app.renderAgents();
  assert.match(node('#agent-list').text, /待授权/);
  assert.match(node('#agent-list').text, /Settings.*Hooks/);
  assert.doesNotMatch(node('#agent-list').text, /接入已生效/);
  status = 'active';
  const recheck = all(node('#agent-list')).find(item => item.textContent === '重新检查授权');
  assert.ok(recheck);
  await recheck.listeners.click!({ currentTarget: recheck });
  assert.match(node('#agent-list').text, /接入已生效/);
  assert.match(node('#agent-notice').text, /接入已生效/);
  status = 'pending';
  await context.app.changeAdapter({ id: 'codex-cli', name: 'Codex', installed: true }, 'repair', new Element());
  assert.match(node('#agent-notice').text, /待授权/);
  assert.doesNotMatch(node('#agent-notice').text, /接入已生效/);
  unavailable = true;
  await context.app.renderAgents();
  assert.match(node('#agent-list').text, /授权待核验/);
  assert.doesNotMatch(node('#agent-list').text, /接入已生效/);
  assert.ok(requests.filter(path => path.endsWith('/authorization')).length >= 3);
});
