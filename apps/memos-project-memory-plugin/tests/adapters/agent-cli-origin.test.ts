import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { spawn } from 'node:child_process';
import { mkdtemp, mkdir, writeFile, symlink, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, delimiter } from 'node:path';
import { fileURLToPath } from 'node:url';
import { PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { processHook } from '../../src/adapters/_shared/hooks.ts';

test('an Agent-launched CLI without a carrier cannot become a personal terminal', async t => {
    const home = await mkdtemp(join(tmpdir(), 'memos-cli-origin-'));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    const server = createLocalServer(service);
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    t.after(async () => { server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); await service.stop(); await rm(home, { recursive: true, force: true }); });
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    service.configure({ apiKey: 'fixture-only' });
    service.store.bindProject('Project', home, 'project-space', service.config.value.baseUrl, 'qwen-code');
    service.cloud.call = async () => ({ content: 'PERSONAL_PLUS_PROJECT' }) as any;
    let personalCalls = 0;
    service.personal.execute = async () => { personalCalls++; return { ok: true, status: 'FOUND', data: { memory_detail_list: [{ id: 'personal', memory: 'PERSONAL_ONLY' }] }, error: null }; };
    const request = Object.assign((event: any) => service.event(event), { activation: async () => true, createContext: (event: any) => service.createContext(event) });
    const hook = await processHook('qwen-code', { session_id: 'native', turn_id: 'one', cwd: home, prompt: 'question' }, { event: 'UserPromptSubmit', request });
    assert.match(JSON.stringify(hook), /PERSONAL_PLUS_PROJECT/);
    const bin = join(home, 'bin'), sdk = join(home, 'agent with spaces'); await mkdir(bin); await mkdir(sdk);
    const cli = fileURLToPath(new URL('../../src/cli/index.ts', import.meta.url));
    const launch = join(sdk, 'cli-entry.mjs');
    await writeFile(launch, `import {spawn} from 'node:child_process'; const child=spawn(process.execPath,[${JSON.stringify(cli)},...process.argv.slice(2)],{stdio:'inherit'}); child.on('close',code=>process.exitCode=code??1);`);
    await symlink(launch, join(bin, 'qwen'));
    const env = { PATH: bin + delimiter + process.env.PATH, HOME: home, MEMOS_PM_URL: `http://127.0.0.1:${address.port}`, MEMOS_PM_DATA_DIR: join(home, 'data') };
    async function invoke(entry: string, args: string[], extra: NodeJS.ProcessEnv = {}) {
        const child = spawn(process.execPath, [entry, ...args], { env: { ...env, ...extra }, stdio: ['ignore', 'pipe', 'pipe'] });
        let stdout = '', stderr = ''; child.stdout.on('data', part => stdout += part); child.stderr.on('data', part => stderr += part);
        const [code] = await once(child, 'close'); assert.ok(stdout, stderr);
        return { code, result: JSON.parse(stdout) };
    }
    const standalone = await invoke(cli, ['search', 'question about qwen']);
    assert.equal(standalone.result.status, 'FOUND'); assert.match(standalone.result.data.content, /PERSONAL_ONLY/);
    const before = personalCalls;
    for (const args of [['search', 'question'], ['add', 'material'], ['space', 'list'], ['config', 'get', 'platform.base_url']]) {
        const host = await invoke(launch, args);
        assert.equal(host.result.status, 'CONTEXT_MISSING', JSON.stringify({ args, ...host }));
    }
    assert.equal(personalCalls, before);
    // Qwen's installed bootstrap also stamps this existing native environment key.
    assert.equal((await invoke(cli, ['search', 'question'], { QWEN_CODE_CLI: launch })).result.status, 'CONTEXT_MISSING');
});
