import test from 'node:test';
import assert from 'node:assert/strict';
import fs, { mkdtemp, readFile, readdir, rm, lstat, stat, symlink, writeFile, mkdir } from 'node:fs/promises';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { tmpdir } from 'node:os';
import { hookNodeExecutable, installAdapter, uninstallAdapter, deployAdapters, adapterInstalled, listInstalledAgents, listAgents } from '../../src/adapters/installer.ts';
import { profiles, getProfile, defaultAdapterIds } from '../../src/adapters/registry.ts';
import { hookEvents } from '../../src/adapters/_shared/hooks.ts';
import { createHash } from 'node:crypto';
import { syncBuiltinESMExports } from 'node:module';
import { commitInstallPlans, digest, type InstallPlan } from '../../src/adapters/_shared/install-files.ts';
import { isNativeInstalled, prepareNative } from '../../src/adapters/_shared/native-install.ts';

// skill-install
{
  const root = fileURLToPath(new URL('../../', import.meta.url));
  const skills = ['memos-admin', 'memos-kb', 'memos-memory', 'memos-space'];
  async function fixture(t: test.TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-skill-install-'));
    t.after(() => rm(home, { recursive: true, force: true }));
    return { home, cwd: home };
  }

  test('all registered adapters have unique identities, entry points and their required submission callback', async () => {
    assert.equal(profiles.length, 26);
    assert.equal(new Set(profiles.map(profile => profile.id)).size, profiles.length);
    assert.equal(new Set(profiles.map(profile => profile.agentId)).size, profiles.length);
    for (const profile of profiles) {
      assert.ok(profile.name && profile.skillPath, profile.id);
      assert.ok(profile.versions.every(version => typeof version === 'string' && version.length > 0), profile.id);
      if (profile.kind === 'hook') {
        const submit = profile.id === 'cursor-cli' ? 'beforeSubmitPrompt'
          : profile.id === 'copilot-cli' ? 'userPromptTransformed'
          : profile.id.startsWith('antigravity-') ? 'PreInvocation' : 'UserPromptSubmit';
        assert.ok(hookEvents[profile.id]?.includes(submit), profile.id);
        assert.ok(profile.configPath, profile.id);
        await readFile(new URL(`../../src/adapters/${profile.id}/index.ts`, import.meta.url));
      } else if (profile.kind === 'extension') {
        await readFile(new URL(`../../src/adapters/${profile.id}/extension/index.ts`, import.meta.url));
      }
    }
  });

  test('Representative installer families install the four formal Skills, their references and unified commands', async t => {
    const { home } = await fixture(t);
    await writeFile(join(home,'opencode-v2'), '#!/bin/sh\necho 2.3.2\n', { mode: 0o755 });
    await writeFile(join(home,'kimi'), '#!/bin/sh\necho 2.8.1\n', { mode: 0o755 });
    const previousPath = process.env.PATH;
    process.env.PATH = home;
    t.after(() => { process.env.PATH = previousPath; });
    for (const profile of profiles.filter(profile => ['qwen-code', 'kimi-code', 'opencode-v2', 'qwenwork-cn'].includes(profile.id))) {
      const options = await fixture(t);
      const installOptions = { ...options, ...(profile.id === 'qwenwork-cn' ? { skillDirectory: join(options.home, '.qwenworkcn/identities', 'a'.repeat(64), 'skills') } : {}) };
      const result = await installAdapter(profile.id, installOptions);
      const entries = result.files.filter(path => path.endsWith('/SKILL.md'));
      assert.deepEqual(entries.map(path => /\/(memos-[^/]+)\/SKILL.md$/.exec(path)![1]).sort(), skills, profile.id);
      for (const skill of skills) {
        const entry = entries.find(path => path.endsWith(`/${skill}/SKILL.md`))!;
        const text = await readFile(entry, 'utf8');
        assert.match(text, new RegExp(`^name: ${skill}$`, 'm'));
        assert.doesNotMatch(text, /\{\{project_(?:search|create)\}\}/);
        const bundled = join(root, 'skills', skill, 'references');
        const installed = join(dirname(entry), 'references');
        const names = (await readdir(bundled)).filter(name => name.endsWith('.md')).sort();
        assert.ok(names.length, `${skill} has reference documents`);
        assert.deepEqual((await readdir(installed)).sort(), names);
        for (const name of names) {
          assert.ok(result.files.includes(join(installed, name)));
          assert.equal(await readFile(join(installed, name), 'utf8'), await readFile(join(bundled, name), 'utf8'));
        }
        assert.doesNotMatch(text, /memos-pm|skill-runner|(?:search|create)\.mjs/);
        if (skill === 'memos-space') {
          for (const command of ['list', 'create', 'bind', 'unbind']) assert.ok(text.includes(`memos space ${command}`));
        }
        if (skill === 'memos-memory') assert.match(text, /memos search/);
      }
      await uninstallAdapter(profile.id, installOptions);
      for (const path of result.files.filter(path => path.endsWith('.md') || /\.(?:mjs|js|ts)$/.test(path))) await assert.rejects(readFile(path), { code: 'ENOENT' }, `${profile.id}: ${path}`);
    }
  });
}

// deploy
{
  const root = fileURLToPath(new URL('../../', import.meta.url));
  interface InstalledFile { path: string; hash: string }
  interface Manifest {
    installed?: boolean;
    pluginVersion?: string;
    skillFile?: string;
    skillHash?: string;
    skillFiles?: InstalledFile[];
    files?: InstalledFile[];
    configPath?: string;
    entries?: Record<string, unknown>;
  }

  async function fixture(t: test.TestContext, commands = ['codex']) {
    const home = await mkdtemp(join(tmpdir(), 'pm-deploy-'));
    const bin = join(home, 'bin'), previousPath = process.env.PATH;
    await mkdir(bin);
    for (const command of commands) await writeFile(join(bin, command), `#!/bin/sh\nprintf '%s\\n' '${command} ${command === 'kimi' ? '2.8.1' : command === 'workbuddy' ? '5.13.1' : command === 'dsh' ? '0.2.2-rc.4' : command === 'agent' ? '2026.12.03-a123456' : '0.149.0'}'\n`, { mode: 0o755 });
    process.env.PATH = bin;
    const previous = process.env.MEMOS_PM_DATA_DIR;
    process.env.MEMOS_PM_DATA_DIR = home;
    t.after(()=>{ if(previous===undefined) delete process.env.MEMOS_PM_DATA_DIR; else process.env.MEMOS_PM_DATA_DIR=previous; });
    t.after(async () => { process.env.PATH = previousPath; await rm(home, { recursive: true, force: true }); });
    return { home, cwd: home };
  }
  const manifestPath = (home: string, id: string) => join(home, '.memos-project-memory/adapters', `${id}.json`);
  const hash = (text: string) => createHash('sha256').update(text).digest('hex');
  async function readManifest(home: string, id: string): Promise<Manifest> {
    return JSON.parse(await readFile(manifestPath(home, id), 'utf8'));
  }
  async function saveManifest(home: string, id: string, manifest: Manifest) {
    const path = manifestPath(home, id);
    await mkdir(dirname(path), { recursive: true });
    await writeFile(path, JSON.stringify(manifest, null, 2) + '\n');
  }
  async function makeOld(home: string, id: string, suffix = '/memos-kb/SKILL.md') {
    const manifest = await readManifest(home, id);
    const file = [...(manifest.skillFiles ?? []), ...(manifest.files ?? [])].find(file => file.path.endsWith(suffix))!;
    assert.ok(file, `${id} has ${suffix}`);
    const expected = await readFile(file.path, 'utf8');
    await writeFile(file.path, 'Previously installed MemOS skill.\n');
    file.hash = hash('Previously installed MemOS skill.\n');
    if (manifest.skillFile === file.path) manifest.skillHash = file.hash;
    await saveManifest(home, id, manifest);
    return { manifest, path: file.path, expected };
  }

  test('postinstall keeps manually installed integrations while connecting detected default hosts', async t => {
    const options = await fixture(t, ['codex']);
    await installAdapter('qwen-code', options);
    const manual = await readManifest(options.home, 'qwen-code');
    const settings = await readFile(manual.configPath!, 'utf8');
    const results = await deployAdapters({ ...options, preserveManual: true });
    assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'updated');
    assert.deepEqual(await readManifest(options.home, 'qwen-code'), manual);
    assert.equal(await readFile(manual.configPath!, 'utf8'), settings);
  });

  test('deployment removes non-default integrations and reconnects an uninstalled default host', async t => {
    const options = await fixture(t);
    await installAdapter('qwen-code', options);
    const nonDefault = await readManifest(options.home, 'qwen-code');
    const config = JSON.parse(await readFile(nonDefault.configPath!, 'utf8'));
    config.userSetting = 'keep';
    await writeFile(nonDefault.configPath!, JSON.stringify(config));
    await writeFile(join(options.home, '.qwen/skills/other-skill.txt'), 'user-content');
    await saveManifest(options.home, 'codex-cli', { installed: false });
    const results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'qwen-code')?.status, 'uninstalled');
    assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'updated', JSON.stringify(results));
    assert.equal(results.find(item => item.id === 'deepseek-harness')?.status, 'skipped');
    await assert.rejects(readManifest(options.home, 'qwen-code'), { code: 'ENOENT' });
    assert.equal(JSON.parse(await readFile(nonDefault.configPath!, 'utf8')).userSetting, 'keep');
    assert.deepEqual(JSON.parse(await readFile(nonDefault.configPath!, 'utf8')).hooks, {});
    assert.equal(JSON.parse(await readFile(join(options.home, '.qwen/settings.json'), 'utf8')).mcpServers?.memos, undefined);
    for (const file of nonDefault.skillFiles!) await assert.rejects(readFile(file.path), { code: 'ENOENT' });
    assert.equal(await readFile(join(options.home, '.qwen/skills/other-skill.txt'), 'utf8'), 'user-content');
    await assert.rejects(stat(join(options.home, '.cursor')), { code: 'ENOENT' });
    assert.ok(await readFile(join(options.home, '.codex/hooks.json')));
  });

  test('default deployment detects only the configured targets and installs complete Skills and MCP on the first run', async t => {
    assert.deepEqual(defaultAdapterIds, ['codex-cli', 'antigravity-app', 'deepseek-harness', 'claude-code', 'cursor-cli', 'copilot-cli', 'grok-build', 'workbuddy', 'opencode-v1', 'opencode-v2', 'pi', 'prime-agent', 'doubao-work', 'qwenwork-cn', 'kimi-code', 'claude-cowork']);
    assert.equal(new Set(defaultAdapterIds).size, defaultAdapterIds.length);
    for (const commands of [[], ['codex'], ['dsh'], ['codex', 'dsh'], ['kimi']]) await t.test(commands.join('+') || 'neither host', async t => {
      const options = await fixture(t, commands);
      const results = await deployAdapters(options);
      assert.equal(results.length, defaultAdapterIds.length);
      for (const id of defaultAdapterIds) {
        const profile = getProfile(id), present = commands.includes(profile.command);
        assert.equal(results.find(item => item.id === id)?.status, present ? 'updated' : 'skipped');
        if (!present) { await assert.rejects(readManifest(options.home, id), { code: 'ENOENT' }); continue; }
        const manifest = await readManifest(options.home, id) as any;
        assert.equal(manifest.mcp.status, 'configured');
        const config = manifest.codexConfig ?? manifest.mcpConfig;
        assert.ok((await readFile(config.path, 'utf8')).includes(id));
        for (const name of ['memos-memory', 'memos-space', 'memos-kb', 'memos-admin']) {
          assert.equal(await readFile(join(options.home, profile.skillPath, name, 'SKILL.md'), 'utf8'), await readFile(join(root, 'skills', name, 'SKILL.md'), 'utf8'));
        }
      }
    });
  });

  test('Kimi Code 2.8.1 is the inclusive minimum for detection, deployment and manual installation', async t => {
    const options = await fixture(t,['kimi']);
    const bin = join(options.home,'bin/kimi');
    const version = (value: string) => writeFile(bin, '#!/bin/sh\necho "' + value + '"\n');
    const agent = async () => (await listAgents({...options,defaultsOnly:true})).find(r=>r.id==='kimi-code')!;
    const deploy = async () => (await deployAdapters(options)).find(r=>r.id==='kimi-code')!;
    const current = await agent();
    assert.equal(current.minimumVersion,'2.8.1');
    assert.deepEqual(current.versions,['2.8.1']);
    assert.equal(current.support,'range-matched');
    for (const value of ['2.6.2','2.8.0','2.8.1-rc.1','unknown']) {
      await version(value);
      assert.equal((await agent()).support,'incompatible',value);
      const result = await deploy();
      assert.equal(result.status,'skipped',value);
      assert.match(result.instructions!.join(' '),/2\.8\.1 or newer/);
      await assert.rejects(installAdapter('kimi-code',options),/Kimi Code 2\.8\.1 or newer/);
      await assert.rejects(stat(join(options.home,'.kimi-code')),{code:'ENOENT'});
    }
    await version('Kimi Code v2.8.1');
    assert.ok((await installAdapter('kimi-code',options)).installed);
    for (const value of ['2.8.2','2.10.0','3.0.0']) {
      await version(value);
      assert.equal((await agent()).support,'range-matched',value);
      assert.equal((await deploy()).status,'unchanged',value);
    }
    const config = join(options.home,'.kimi-code/config.toml');
    const before = await readFile(config,'utf8');
    await version('2.6.2');
    assert.equal((await deploy()).status,'skipped');
    await assert.rejects(installAdapter('kimi-code',options),/2\.8\.1.*2\.6\.2/);
    assert.equal(await readFile(config,'utf8'),before);
    assert.ok((await agent()).installed);
    await uninstallAdapter('kimi-code',options);
    assert.equal((await agent()).installed,false);
    await rm(bin);
    assert.equal((await agent()).support,'not-detected');
    await assert.rejects(installAdapter('kimi-code',options),/2\.8\.1/);
  });

  test('Kimi Code deployment preserves user config and skips legacy kimi-cli', async t => {
    const options=await fixture(t,['kimi']);
    const dir=join(options.home,'.kimi-code'), config=join(dir,'config.toml');
    await mkdir(dir);
    const original='default_model = "custom"\n[[hooks]]\nevent = "Stop"\ncommand = "custom-hook"\n';
    await writeFile(config,original);
    await deployAdapters(options);
    const first=await readFile(config,'utf8');
    assert.ok(first.startsWith(original));
    assert.match(first,/event = "PreToolUse"/);
    assert.equal((await deployAdapters(options)).find(x=>x.id==='kimi-code')?.status,'unchanged');
    assert.equal(await readFile(config,'utf8'),first);
    await uninstallAdapter('kimi-code',options);
    assert.equal(await readFile(config,'utf8'),original);
    await writeFile(join(options.home,'bin/kimi'),'#!/bin/sh\necho "kimi, version 1.20.0"\n');
    assert.equal((await deployAdapters(options)).find(x=>x.id==='kimi-code')?.status,'skipped');
    assert.equal(await readFile(config,'utf8'),original);
  });

  test('Cursor migrates once at 3564be9, preserving user hooks and rejecting malformed JSON', async t => {
    const options = await fixture(t, ['agent']), {home} = options;
    const path = join(home,'.cursor/hooks.json');
    await mkdir(dirname(path), {recursive:true});
    await writeFile(path,'{broken');
    await assert.rejects(installAdapter('cursor-cli',options));
    assert.equal(await readFile(path,'utf8'),'{broken');
    await writeFile(path,' \n');
    await installAdapter('cursor-cli',options);
    const config = JSON.parse(await readFile(path,'utf8'));
    assert.equal(config.hooks.beforeMCPExecution.length, 1);
    assert.match(config.hooks.beforeMCPExecution[0].command, /cursor-cli.*beforeMCPExecution/);
    config.hooks.stop.push({command:'custom'});
    await writeFile(path,JSON.stringify(config));
    for(const version of ['2026.12.04-3564be9','2026.12.05-0123456','grok 2.0.21 [unified]']) {
      const route = [{name:'memos', enabled:true, command:await hookNodeExecutable(),
        args:[fileURLToPath(new URL('../../src/mcp/server.ts',import.meta.url)),'--agent','grok-build']}];
      await writeFile(join(home,'bin/agent'), `#!/bin/sh
if [ "$*" = "mcp list --json" ]; then echo '${JSON.stringify(route)}'; else echo "${version}"; fi
`);
      const results=await deployAdapters(options);
      assert.ok(['updated','unchanged'].includes(results.find(x=>x.id==='grok-build')!.status), JSON.stringify(results));
      await assert.rejects(readManifest(home,'cursor-cli'),{code:'ENOENT'});
      await assert.rejects(installAdapter('cursor-cli',options),/Grok/);
      assert.deepEqual(JSON.parse(await readFile(path,'utf8')).hooks.stop,[{command:'custom'}]);
    }
  });

  test('Viewer reports the Cursor date boundary and prefers a separate legacy CLI alongside Grok', async t => {
    const options = await fixture(t, ['agent', 'grok', 'cursor-agent']);
    const bin = join(options.home, 'bin');
    await writeFile(join(bin, 'grok'), '#!/bin/sh\necho "grok 2.0.21 [unified]"\n');
    await writeFile(join(bin, 'agent'), '#!/bin/sh\necho "grok 2.0.21 [unified]"\n');
    for (const [version, support] of [
      ['2026.11.22-e9042b2', 'range-matched'], ['2026.12.03-fffffff', 'range-matched'],
      ['2026.12.04-0000000', 'incompatible'], ['2026.12.04-3564be9', 'incompatible'],
      ['2026.12.05-0123456', 'incompatible'],
    ]) {
      await writeFile(join(bin, 'cursor-agent'), '#!/bin/sh\necho "' + version + '"\n');
      const list = await listAgents(options);
      const cursor = list.find(agent => agent.id === 'cursor-cli');
      assert.ok(cursor?.detected, version);
      assert.equal(cursor.version, version);
      assert.equal(cursor.versionBefore, '2026.12.04');
      assert.equal(cursor.support, support);
      assert.equal(list.find(agent => agent.id === 'grok-build')?.version, 'grok 2.0.21 [unified]');
    }
    await rm(join(bin, 'agent'));
    await rm(join(bin, 'cursor-agent'));
    assert.equal((await listAgents(options)).some(agent => agent.id === 'cursor-cli'), false);
  });

  test('Viewer overlaps independent probes and checks both OpenCode profiles once per listing', async t => {
    const options = await fixture(t, ['grok', 'opencode']);
    const bin = join(options.home, 'bin'), log = join(bin, 'probes');
    await writeFile(join(bin, 'grok'), `#!/bin/sh
for i in 1 2 3 4 5 6 7 8 9 10; do
  if [ -f "${log}" ]; then echo "grok 2.0.21 [unified]"; exit 0; fi
  /bin/sleep 0.1
done
exit 1
`);
    for (const [index, version] of ['1.19.5', '2.3.2'].entries()) {
      await writeFile(join(bin, 'opencode'), `#!/bin/sh\necho probe >> "${log}"\necho "${version}"\n`);
      const rows = await listAgents({ ...options, defaultsOnly: true });
      assert.equal(await readFile(log, 'utf8'), 'probe\n'.repeat(index + 1));
      assert.equal(rows.find(row => row.id === 'grok-build')?.detected, true);
      const openCode = rows.filter(row => row.command === 'opencode');
      assert.deepEqual(openCode.map(row => row.version), index===0 ? [version,null] : [null,version]);
      assert.deepEqual(openCode.map(row => row.support), index === 0
        ? ['version-matched', 'not-detected'] : ['not-detected', 'version-matched']);
    }
  });

  test('unified aliases are probed once and never offered as a second installation',async t=>{
    const options=await fixture(t,['agent']),bin=join(options.home,'bin');
    const log=join(options.home,'probes');
    await writeFile(join(bin,'agent'),'#!/bin/sh\necho probe >> "'+log+'"\necho "grok 2.0.21 [unified]"\n');
    for(const alias of ['cursor-agent','grok'])await symlink('agent',join(bin,alias));
    const list=await listAgents({home:options.home});
    assert.equal(await readFile(log,'utf8'),'probe\n');
    assert.equal(list.find(agent=>agent.id==='cursor-cli')?.support,'incompatible');
    await assert.rejects(installAdapter('cursor-cli', options), /Grok/);
    assert.equal(list.find(agent=>agent.id==='grok-build')?.detected,true);
  });

  test('an unsuccessful Grok migration retains legacy ownership',async t=>{
    const options=await fixture(t,['agent']);
    await installAdapter('cursor-cli',options);
    await writeFile(join(options.home,'bin/agent'),'#!/bin/sh\necho "grok 2.0.21 [unified]"\n');
    await mkdir(join(options.home,'.grok/hooks'),{recursive:true});
    await writeFile(join(options.home,'.grok/hooks/memos-project-memory.json'),'{broken');
    const results=await deployAdapters(options);
    assert.equal(results.find(r=>r.id==='grok-build')?.status,'failed');
    assert.ok(await readManifest(options.home,'cursor-cli'));
  });

  test('WorkBuddy requires a verified 5.13.1 or newer desktop for manual install and deployment',async t=>{
    const options=await fixture(t,['workbuddy']);
    const version=(v:string)=>writeFile(join(options.home,'bin/workbuddy'),`#!/bin/sh\necho "WorkBuddy v${v}"\n`);
    const log=join(options.home,'service.log');
    await version('5.13.0');
    const agent=(await listAgents(options)).find(r=>r.id==='workbuddy');
    assert.equal(agent?.minimumVersion,'5.13.1');
    assert.equal(agent?.support,'incompatible');
    await assert.rejects(readFile(log),{code:'ENOENT'});
    await assert.rejects(installAdapter('workbuddy',options),/5\.13\.1.*5\.13\.0/);
    assert.equal((await deployAdapters(options)).find(r=>r.id==='workbuddy')?.status,'skipped');
    const warnings=await readFile(log,'utf8');
    assert.equal(warnings.match(/\[warning\] workbuddy: .*5\.13\.1.*5\.13\.0/g)?.length,2);
    await version('unknown');
    await assert.rejects(installAdapter('workbuddy',options),/Detected version: unknown/);
    const afterUnknown=await readFile(log,'utf8');
    assert.match(afterUnknown,/\[warning\] workbuddy: .*5\.13\.1.*unknown/);
    await version('5.13.1');
    assert.equal((await installAdapter('workbuddy',options)).installed,true);
    const plugin=join(options.home,'.workbuddy/plugins/memos-project-memory/.codebuddy-plugin/plugin.json');
    assert.match(JSON.parse(await readFile(plugin,'utf8')).description,/5\.13\.1 or newer/);
    await version('5.14.0');
    assert.equal((await listAgents(options)).find(r=>r.id==='workbuddy')?.support,'range-matched');
    assert.equal((await installAdapter('workbuddy',options)).installed,true);
    assert.equal(await readFile(log,'utf8'),afterUnknown);
  });

  test('new defaults install their host integration, complete Skills and MCP without changing the list', async t => {
    for (const id of ['claude-code', 'cursor-cli', 'copilot-cli', 'grok-build', 'workbuddy', 'opencode-v1', 'opencode-v2', 'pi', 'prime-agent']) await t.test(id, async t => {
      const profile = getProfile(id), options = await fixture(t, [profile.command]);
      if (id.startsWith('opencode-')) await writeFile(join(options.home, 'bin/opencode'), `#!/bin/sh\nprintf '%s\\n' '${id === 'opencode-v1' ? '1.19.5' : '2.0.26'}'\n`, { mode: 0o755 });
      const results = await deployAdapters(options);
      assert.equal(results.find(item => item.id === id)?.status, 'updated', JSON.stringify(results));
      assert.ok(!results.some(item => item.status === 'failed'), JSON.stringify(results));
      const record = await readManifest(options.home, id) as any;
      assert.equal(record.mcp.status, 'configured');
      for (const name of ['memos-memory', 'memos-space', 'memos-kb', 'memos-admin']) assert.equal(await readFile(join(options.home, profile.skillPath, name, 'SKILL.md'), 'utf8'), await readFile(join(root, 'skills', name, 'SKILL.md'), 'utf8'));
      if (id.startsWith('opencode-')) {
        const other = id === 'opencode-v1' ? 'opencode-v2' : 'opencode-v1';
        assert.equal(results.find(item => item.id === other)?.status, 'skipped');
        await assert.rejects(readManifest(options.home, other), { code: 'ENOENT' });
        assert.equal(results.length, defaultAdapterIds.length);
        assert.equal((await deployAdapters(options)).find(item => item.id === id)?.status, 'unchanged');
      }
    });
  });

  test('deployment neither probes Antigravity nor removes a manual installation', async t => {
    const options = await fixture(t, ['agy']);
    const marker = join(options.home, 'probed');
    await writeFile(join(options.home, 'bin/agy'), `#!/bin/sh\necho probed > "${marker}"\n`);
    const id = 'antigravity-cli';
    assert.ok(!(await deployAdapters(options)).some(result => result.id === id));
    await assert.rejects(stat(join(options.home, '.gemini')), { code: 'ENOENT' });
    await installAdapter(id, options);
    const manifest = await readManifest(options.home, id);
    const hooks = await readFile(manifest.configPath!, 'utf8');
    assert.ok(!(await deployAdapters(options)).some(result => result.id === id));
    assert.deepEqual(await readManifest(options.home, id), manifest);
    assert.equal(await readFile(manifest.configPath!, 'utf8'), hooks);
    await assert.rejects(stat(marker), { code: 'ENOENT' });
  });

  for (const existingV1 of [false, true]) {
    test(existingV1 ? 'dual OpenCode deployment preserves an existing v1 installation'
      : 'dual OpenCode deployment defaults to v2 and stays stable on redeploy', async t => {
      const options = await fixture(t, []);
      const bin = join(options.home, 'bin');
      await writeFile(join(bin, 'opencode'), '#!/bin/sh\necho 1.19.6\n', { mode: 0o755 });
      if (existingV1) await installAdapter('opencode-v1', options);
      await writeFile(join(bin, 'opencode-v2'), '#!/bin/sh\necho "opencode v2.3.2"\n', { mode: 0o755 });
      const selected = existingV1 ? 'opencode-v1' : 'opencode-v2';
      const skipped = existingV1 ? 'opencode-v2' : 'opencode-v1';
      for (const expected of [existingV1 ? 'unchanged' : 'updated', 'unchanged']) {
        const results = await deployAdapters(options);
        assert.equal(results.find(r => r.id === selected)?.status, expected);
        assert.equal(results.find(r => r.id === skipped)?.status, 'skipped');
        assert.equal((await readManifest(options.home, selected)).installed, true);
        await assert.rejects(readManifest(options.home, skipped), { code: 'ENOENT' });
      }
    });
  }

  test('unsupported OpenCode major versions leave both integrations untouched', async t => {
    const options = await fixture(t, ['opencode']);
    await writeFile(join(options.home, 'bin/opencode'), "#!/bin/sh\nprintf '%s\\n' 'opencode 3.0.0'\n", { mode: 0o755 });
    const results = await deployAdapters(options);
    for (const id of ['opencode-v1', 'opencode-v2']) {
      assert.equal(results.find(item => item.id === id)?.status, 'skipped');
      await assert.rejects(readManifest(options.home, id), { code: 'ENOENT' });
    }
  });

  test('desktop defaults configure QwenWork automatically and install Doubao Skills without MCP', { skip: process.platform !== 'darwin' }, async t => {
    const options = await fixture(t, ['codex']);
    await writeFile(join(options.home, 'bin/plutil'), "#!/bin/sh\nprintf '%s\\n' '2.3.4'\n", { mode: 0o755 });
    let results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'doubao-work')?.status, 'updated');
    assert.equal((await readManifest(options.home, 'doubao-work') as any).mcp, undefined);
    assert.equal(results.find(item => item.id === 'qwenwork-cn')?.status, 'updated');
    assert.ok(await readFile(join(options.home, '.qwenworkcn/skills/memos-memory/SKILL.md')));
    assert.equal((await readManifest(options.home, 'qwenwork-cn') as any).mcpConfig.path, join(options.home, '.qwenworkcn/mcp.json'));
    assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'updated');
    await uninstallAdapter('qwenwork-cn', options);
    const skillDirectory = join(options.home, '.qwenworkcn/identities', 'a'.repeat(64), 'skills');
    await installAdapter('qwenwork-cn', { ...options, skillDirectory });
    results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'qwenwork-cn')?.status, 'unchanged');
    assert.equal((await readManifest(options.home, 'qwenwork-cn') as any).mcpConfig.path, join(skillDirectory, '../mcp.json'));
  });

  test('extending the default list alone enables another detected registered host', async t => {
    const options = await fixture(t, ['qwen']);
    defaultAdapterIds.push('qwen-code');
    t.after(() => { defaultAdapterIds.pop(); });
    const results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'qwen-code')?.status, 'updated');
    assert.equal((await readManifest(options.home, 'qwen-code') as any).mcp.status, 'configured');
  });

  test('a failed non-default uninstall is reported while independent default installations continue', async t => {
    const options = await fixture(t);
    await installAdapter('qwen-code', options);
    const configPath = join(options.home, '.qwen/settings.json');
    const config = JSON.parse(await readFile(configPath, 'utf8'));
    config.mcpServers.memos.command = 'edited-user-command';
    const edited = JSON.stringify(config);
    await writeFile(configPath, edited);
    const results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'qwen-code')?.status, 'failed');
    assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'updated');
    assert.equal(await readFile(configPath, 'utf8'), edited);
    assert.ok(await readManifest(options.home, 'qwen-code'));
  });

  test('a failing host version command is reported rather than mistaken for an absent host', async t => {
    const options = await fixture(t, ['codex', 'dsh']);
    await writeFile(join(options.home, 'bin/codex'), '#!/bin/sh\nexit 1\n', { mode: 0o755 });
    const results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'failed');
    assert.equal(results.find(item => item.id === 'deepseek-harness')?.status, 'updated');
  });

  test('non-default shared ownership is removed before refreshing the remaining default Skills', async t => {
    const options = await fixture(t);
    await installAdapter('codex-cli', options);
    const old = await makeOld(options.home, 'codex-cli');
    await saveManifest(options.home, 'qwen-code', { installed: true, skillFiles: old.manifest.skillFiles });
    const results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'qwen-code')?.status, 'uninstalled');
    assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'updated');
    await assert.rejects(readManifest(options.home, 'qwen-code'), { code: 'ENOENT' });
    assert.equal(await readFile(old.path, 'utf8'), old.expected);
  });

  test('failed uninstall retains shared ownership and prevents overwriting its files while unrelated deployment continues', async t => {
    const options = await fixture(t, ['codex', 'dsh']);
    await installAdapter('codex-cli', options);
    const old = await makeOld(options.home, 'codex-cli');
    const path = join(options.home, 'non-default-mcp.json');
    const manifest = { installed: true, skillFiles: old.manifest.skillFiles, mcpConfig: { agentType: 'qwen-code', path, format: 'json', keys: ['mcpServers', 'memos'], entry: { command: 'original' } } };
    await saveManifest(options.home, 'qwen-code', manifest);
    await writeFile(path, JSON.stringify({ mcpServers: { memos: { command: 'modified' } } }));
    const before = await readFile(old.path, 'utf8');
    const results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'qwen-code')?.status, 'failed');
    assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'failed');
    assert.equal(results.find(item => item.id === 'deepseek-harness')?.status, 'updated');
    assert.equal(await readFile(old.path, 'utf8'), before);
    assert.deepEqual(await readManifest(options.home, 'qwen-code'), manifest);
  });

  test('a default installation rollback preserves its old files and another default host still installs', async t => {
    const options = await fixture(t, ['codex', 'dsh']);
    await installAdapter('codex-cli', options);
    const old = await makeOld(options.home, 'codex-cli');
    const path = manifestPath(options.home, 'codex-cli');
    const before = await readFile(path, 'utf8');
    const target = await fs.realpath(path);
    const rename = fs.rename; let injected = false;
    const mock = t.mock.method(fs, 'rename', async (...args: Parameters<typeof fs.rename>) => {
      if ([path, target].includes(String(args[1])) && !injected) { injected = true; throw new Error('fixture deployment publication failed'); }
      return rename(...args);
    });
    syncBuiltinESMExports();
    try {
      const results = await deployAdapters(options);
      assert.equal(injected, true);
      assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'failed');
      assert.equal(results.find(item => item.id === 'deepseek-harness')?.status, 'updated');
      assert.equal(await readFile(path, 'utf8'), before);
      assert.equal(await readFile(old.path, 'utf8'), 'Previously installed MemOS skill.\n');
    } finally { mock.mock.restore(); syncBuiltinESMExports(); }
  });

  test('unknown recorded adapters are reported and retained rather than silently deleted', async t => {
    const options = await fixture(t);
    const manifest = { installed: true, files: [] };
    await saveManifest(options.home, 'retired-agent', manifest);
    const results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'retired-agent')?.status, 'failed');
    assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'updated');
    assert.deepEqual(await readManifest(options.home, 'retired-agent'), manifest);
  });

  test('automatic removal archives user-modified Skills and removes their active entry points', async t => {
    const options = await fixture(t, []);
    await installAdapter('qwen-code', options);
    const manifest = await readManifest(options.home, 'qwen-code');
    const path = manifest.skillFiles![0]!.path;
    await writeFile(path, 'User-modified Skill');
    const results = await deployAdapters(options);
    const removed = results.find(item => item.id === 'qwen-code');
    assert.equal(removed?.status, 'uninstalled');
    const backup = join(dirname(path), `SKILL-${manifest.pluginVersion}-customized.md`);
    assert.ok(removed?.instructions?.some(message => message.includes(backup)));
    await assert.rejects(lstat(path), { code: 'ENOENT' });
    assert.equal(await readFile(backup, 'utf8'), 'User-modified Skill');
  });

  test('repeated deployment keeps files, install records and hook entries unchanged', async t => {
    const options = await fixture(t);
    await installAdapter('codex-cli', options);
    await makeOld(options.home, 'codex-cli');
    assert.equal((await deployAdapters(options)).find(item => item.id === 'codex-cli')?.status, 'updated');
    const current = await readManifest(options.home, 'codex-cli');
    const paths = [manifestPath(options.home, 'codex-cli'), current.configPath!, ...current.skillFiles!.map(file => file.path)];
    const before = await Promise.all(paths.map(async path => ({ text: await readFile(path, 'utf8'), mtime: (await stat(path, { bigint: true })).mtimeNs })));
    assert.equal((await deployAdapters(options)).find(item => item.id === 'codex-cli')?.status, 'unchanged');
    const after = await Promise.all(paths.map(async path => ({ text: await readFile(path, 'utf8'), mtime: (await stat(path, { bigint: true })).mtimeNs })));
    assert.deepEqual(after, before);
  });

  test('deployment removes retired owned hook events while preserving unrelated hooks and settings', async t => {
    const options = await fixture(t);
    await installAdapter('codex-cli', options);
    const manifest = await readManifest(options.home, 'codex-cli');
    const config = JSON.parse(await readFile(manifest.configPath!, 'utf8'));
    const retired = { hooks: [{ type: 'command', command: 'old-memos-hook' }] };
    const userHook = { hooks: [{ type: 'command', command: 'my-own-hook' }] };
    manifest.entries!.RetiredMemOSEvent = retired;
    config.hooks.RetiredMemOSEvent = [retired, userHook];
    config.userSetting = 'keep';
    await writeFile(manifest.configPath!, JSON.stringify(config));
    await saveManifest(options.home, 'codex-cli', manifest);

    assert.equal((await deployAdapters(options)).find(item => item.id === 'codex-cli')?.status, 'updated');
    const current = JSON.parse(await readFile(manifest.configPath!, 'utf8'));
    assert.deepEqual(current.hooks.RetiredMemOSEvent, [userHook]);
    assert.equal(current.userSetting, 'keep');
    assert.ok(!Object.hasOwn((await readManifest(options.home, 'codex-cli')).entries!, 'RetiredMemOSEvent'));
  });

  test('retired Skill symlinks are removed without touching their external targets', async t => {
    const options = await fixture(t);
    await installAdapter('qwen-code', options);
    await installAdapter('codex-cli', options);
    const old = await makeOld(options.home, 'codex-cli');
    const target = join(options.home, 'user-original.txt');
    await writeFile(target, 'old-owned');
    const links = [join(dirname(old.path), 'retired-link.md'), join(dirname(old.path), 'retired-broken-link.md')];
    await symlink(target, links[0]!);
    await symlink(join(options.home, 'absent-target.txt'), links[1]!);
    old.manifest.skillFiles!.push(...links.map(path => ({ path, hash: hash('old-owned') })));
    await saveManifest(options.home, 'codex-cli', old.manifest);
    const results = await deployAdapters(options);
    assert.equal(results.find(item => item.id === 'qwen-code')?.status, 'uninstalled');
    assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'updated');
    assert.equal(await readFile(target, 'utf8'), 'old-owned');
    for (const link of links) {
      await assert.rejects(lstat(link), { code: 'ENOENT' });
    }
    await assert.rejects(readFile(join(options.home, 'absent-target.txt')), { code: 'ENOENT' });
  });
}

// install-transaction
{
  async function fixture(t: test.TestContext) {
    const directory = await fs.mkdtemp(join(tmpdir(), 'pm-install-transaction-'));
    t.after(() => fs.rm(directory, { recursive: true, force: true }));
    return directory;
  }
  async function plan(directory: string, id: string, shared: string, text = 'new shared skill'): Promise<InstallPlan> {
    const path = join(directory, `${id}.json`), configPath = join(directory, `${id}.config.json`);
    const previous = { installed: true, files: [{ path: shared, hash: digest('old shared skill') }] };
    await fs.writeFile(path, JSON.stringify(previous));
    await fs.writeFile(configPath, 'old configuration');
    return {
      id, path, previous,
      manifest: { installed: true, files: [{ path: shared, hash: digest(text) }] },
      writes: [{ path: shared, text }],
      configs: [{ path: configPath, text: 'new configuration', before: 'old configuration' }],
      instructions: [],
    };
  }

  test('a failure publishing the second shared manifest restores skills, configs, manifests and obsolete files', async t => {
    const directory = await fixture(t), shared = join(directory, 'shared.md');
    await fs.writeFile(shared, 'old shared skill');
    const first = await plan(directory, 'first', shared), second = await plan(directory, 'second', shared);
    const retired = join(directory, 'retired.md'), added = join(directory, 'added.md');
    await fs.writeFile(retired, 'retired skill helper');
    (first.previous.files as Array<{ path: string; hash: string }>).push({ path: retired, hash: digest('retired skill helper') });
    await fs.writeFile(first.path, JSON.stringify(first.previous));
    first.writes.push({ path: added, text: 'new helper' });
    (first.manifest!.files as Array<{ path: string; hash: string }>).push({ path: added, hash: digest('new helper') });
    const paths = [shared, first.path, second.path, first.configs[0]!.path, second.configs[0]!.path, retired];
    const before = await Promise.all(paths.map(path => fs.readFile(path, 'utf8')));
    const rename = fs.rename, failingPath = await fs.realpath(second.path);
    let injected = false;
    const replacement = t.mock.method(fs, 'rename', async (from: Parameters<typeof fs.rename>[0], to: Parameters<typeof fs.rename>[1]) => {
      if (String(to) === failingPath && !injected) {
        injected = true;
        assert.equal(await fs.readFile(shared, 'utf8'), 'new shared skill', 'skill was already replaced before the simulated failure');
        assert.equal(await fs.readFile(first.configs[0]!.path, 'utf8'), 'new configuration');
        assert.equal(await fs.readFile(first.path, 'utf8'), JSON.stringify(first.manifest, null, 2) + '\n', 'first manifest was published before the failure');
        await assert.rejects(fs.readFile(retired), { code: 'ENOENT' });
        throw Object.assign(new Error('simulated manifest rename failure'), { code: 'EIO' });
      }
      return rename(from, to);
    });
    syncBuiltinESMExports();
    try {
      await assert.rejects(commitInstallPlans([first, second]), /simulated manifest rename failure/);
      assert.ok(injected, 'the test reached the actual file commit phase');
      assert.deepEqual(await Promise.all(paths.map(path => fs.readFile(path, 'utf8'))), before);
      await assert.rejects(fs.readFile(added), { code: 'ENOENT' });
      assert.ok(!(await fs.readdir(directory)).some(name => name.startsWith('.memos-install-')), 'staging files are cleaned up');
    } finally {
      replacement.mock.restore();
      syncBuiltinESMExports();
    }
  });

  test('different desired contents for the same shared path fail before any file is written', async t => {
    const directory = await fixture(t), shared = join(directory, 'shared.md');
    await fs.writeFile(shared, 'old shared skill');
    const first = await plan(directory, 'first', shared, 'first adapter content');
    const second = await plan(directory, 'second', shared, 'second adapter content');
    const paths = [shared, first.path, second.path, first.configs[0]!.path, second.configs[0]!.path];
    const before = await Promise.all(paths.map(path => fs.readFile(path, 'utf8')));
    await assert.rejects(commitInstallPlans([first, second]), /Conflicting adapter contents/);
    assert.deepEqual(await Promise.all(paths.map(path => fs.readFile(path, 'utf8'))), before);
  });
}

// skill-replacement
{
  const names = ['memos-admin', 'memos-kb', 'memos-memory', 'memos-space'];
  const bundled = fileURLToPath(new URL('../../skills/', import.meta.url));
  async function fixture(t: test.TestContext) {
    const home = await fs.mkdtemp(join(tmpdir(), 'pm-skill-replacement-'));
    t.after(() => fs.rm(home, { recursive: true, force: true }));
    await installAdapter('codex-cli', { home });
    return { home, root: join(home, '.agents/skills') };
  }
  async function put(path: string, text: string | Buffer) { await fs.mkdir(dirname(path), { recursive: true }); await fs.writeFile(path, text); }
  async function memosEntries(root: string) { return (await fs.readdir(root)).filter(name => name === 'memos' || name.startsWith('memos-')).sort(); }

  test('repair replaces active Skills and archives customized current and unrecorded legacy entries', async t => {
    const f = await fixture(t);
    await put(join(f.root, 'memos-cloud-server/SKILL.md'), 'old standalone cloud Skill');
    await put(join(f.root, 'memos-cloud-server/__pycache__/old.pyc'), Buffer.from([0xff, 0, 0x80]));
    await put(join(f.root, 'memos-memory/SKILL.md'), 'edited old current Skill');
    await put(join(f.root, 'memos-memory/references/stale.md'), 'unrecorded reference');
    await put(join(f.root, 'memos-space/old-helper.py'), 'obsolete helper');
    await put(join(f.root, 'other-skill/SKILL.md'), 'unrelated user Skill');
    await installAdapter('codex-cli', { home: f.home });
    assert.deepEqual(await memosEntries(f.root), [...names, 'memos-cloud-server'].sort());
    await assert.rejects(lstat(join(f.root, 'memos-cloud-server/SKILL.md')), { code: 'ENOENT' });
    assert.equal(await readFile(join(f.root, 'memos-cloud-server/SKILL-unknown-customized.md'), 'utf8'), 'old standalone cloud Skill');
    assert.equal(await fs.readFile(join(f.root, 'other-skill/SKILL.md'), 'utf8'), 'unrelated user Skill');
    for (const name of names) {
      assert.equal(await fs.readFile(join(f.root, name, 'SKILL.md'), 'utf8'), await fs.readFile(join(bundled, name, 'SKILL.md'), 'utf8'));
      assert.deepEqual((await fs.readdir(join(f.root, name, 'references'))).sort(), (await fs.readdir(join(bundled, name, 'references'))).sort());
    }
    await assert.rejects(fs.stat(join(f.root, 'memos-space/old-helper.py')), { code: 'ENOENT' });
    await installAdapter('codex-cli', { home: f.home });
  });

  test('a failed repair restores edited Skills, retired directories and binary files with the old manifest', async t => {
    const f = await fixture(t), manifest = join(f.home, '.memos-project-memory/adapters/codex-cli.json');
    const before = await fs.readFile(manifest, 'utf8');
    const binary = Buffer.from([0xff, 0, 0x80]);
    await put(join(f.root, 'memos-cloud-server/SKILL.md'), 'legacy');
    await put(join(f.root, 'memos-cloud-server/cache.pyc'), binary);
    await put(join(f.root, 'memos-memory/SKILL.md'), 'local old edits');
    const rename = fs.rename;
    const manifestTarget = await fs.realpath(manifest);
    let injected = false;
    const mock = t.mock.method(fs, 'rename', async (from: Parameters<typeof fs.rename>[0], to: Parameters<typeof fs.rename>[1]) => {
      if (String(to) === manifestTarget && !injected) { injected = true; throw new Error('fixture manifest publication failed'); }
      return rename(from, to);
    });
    syncBuiltinESMExports();
    try {
      await assert.rejects(installAdapter('codex-cli', { home: f.home }), /fixture manifest publication failed/);
      assert.ok(injected);
      assert.equal(await fs.readFile(manifest, 'utf8'), before);
      assert.equal(await fs.readFile(join(f.root, 'memos-memory/SKILL.md'), 'utf8'), 'local old edits');
      assert.equal(await fs.readFile(join(f.root, 'memos-cloud-server/SKILL.md'), 'utf8'), 'legacy');
      assert.deepEqual(await fs.readFile(join(f.root, 'memos-cloud-server/cache.pyc')), binary);
    } finally { mock.mock.restore(); syncBuiltinESMExports(); }
  });
}

// uninstall-shared
{
  async function fixture(t: test.TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-uninstall-'));
    t.after(() => rm(home, { recursive: true, force: true }));
    return { home, cwd: home };
  }
  async function manifest(home: string, id: string, value: unknown) {
    const path = join(home, '.memos-project-memory/adapters', `${id}.json`);
    await mkdir(dirname(path), { recursive: true });
    await writeFile(path, JSON.stringify(value));
    return path;
  }

  for (const first of ['codex-cli']) {
    for (const aliased of [true]) {
      test(`${first} uninstall preserves shared Skills through ${aliased ? 'directory aliases' : 'the same directory'} until the final owner leaves`, async t => {
        const options = await fixture(t);
        const directory = join(options.home, 'shared'), alias = join(options.home, 'alias');
        await mkdir(directory);
        if (aliased) await symlink(directory, alias, 'dir');
        const path = join(directory, 'SKILL.md'), otherPath = join(aliased ? alias : directory, 'SKILL.md');
        const privatePath = join(options.home, 'private.md');
        await writeFile(path, 'shared');
        await writeFile(privatePath, 'private');
        const record = { path, hash: digest('shared') };
        const files = [record, { path: privatePath, hash: digest('private') }];
        await manifest(options.home, first, first === 'codex-cli' ? { skillFiles: files } : { installed: true, files });
        await manifest(options.home, 'prime-agent', { installed: true, files: [{ ...record, path: otherPath }] });
        await uninstallAdapter(first, options);
        assert.equal(await readFile(path, 'utf8'), 'shared');
        await assert.rejects(readFile(privatePath), { code: 'ENOENT' });
        assert.equal(await adapterInstalled(getProfile(first), options), false);
        await uninstallAdapter('prime-agent', options);
        await assert.rejects(readFile(path), { code: 'ENOENT' });
      });
    }

    test(`${first} checks other manifests before changing any managed file`, async t => {
      const options = await fixture(t);
      const installed = await installAdapter(first, options);
      const before = await Promise.all(installed.files.map(path => readFile(path, 'utf8')));
      const peer = await manifest(options.home, 'retired-agent', {});
      await writeFile(peer, '{invalid');
      await assert.rejects(uninstallAdapter(first, options), SyntaxError);
      assert.deepEqual(await Promise.all(installed.files.map(path => readFile(path, 'utf8'))), before);
      assert.equal(await adapterInstalled(getProfile(first), options), true);
    });
  }

  for (const id of ['deepseek-harness']) {
    test(`${id} stays discoverable for repair and archives subsequent user edits on uninstall`, async t => {
      const options = await fixture(t), profile = getProfile(id);
      const installed = await installAdapter(id, options);
      const skill = installed.files.find(path => path.endsWith('/memos-memory/SKILL.md'))!;
      await rm(skill);
      assert.equal(await adapterInstalled(profile, options), true);
      assert.equal(await isNativeInstalled(profile, options), false);
      assert.ok((await listInstalledAgents(options)).some(agent => agent.id === id));
      await installAdapter(id, options);
      assert.equal(await isNativeInstalled(profile, options), true);
      await writeFile(skill, 'user edit');
      assert.equal(await adapterInstalled(profile, options), true);
      assert.equal(await isNativeInstalled(profile, options), false);
      await installAdapter(id, options);
      assert.equal(await readFile(skill, 'utf8'), await readFile(new URL('../../skills/memos-memory/SKILL.md', import.meta.url), 'utf8'));
      assert.equal(await isNativeInstalled(profile, options), true);
      await writeFile(skill, 'new user edit after repair');
      assert.equal(await isNativeInstalled(profile, options), false);
      await uninstallAdapter(id, options);
      await assert.rejects(lstat(skill), { code: 'ENOENT' });
      const version = JSON.parse(await readFile(new URL('../../package.json', import.meta.url), 'utf8')).version;
      assert.equal(await readFile(join(dirname(skill), `SKILL-${version}-customized-1.md`), 'utf8'), 'new user edit after repair');
      assert.equal(await adapterInstalled(profile, options), false);
    });
  }
}

// native-upgrade
{
  async function fixture(t: test.TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-native-upgrade-'));
    t.after(() => rm(home, { recursive: true, force: true }));
    return { home, cwd: home };
  }
  async function manifest(home: string, id: string, value: unknown) {
    const path = join(home, '.memos-project-memory/adapters', `${id}.json`);
    await mkdir(dirname(path), { recursive: true });
    await writeFile(path, JSON.stringify(value));
  }
  function file(path: string, text = 'old') {
    return { path, hash: createHash('sha256').update(text).digest('hex') };
  }

  test('native upgrade preserves recorded skill and wrapper directories', async t => {
    const options = await fixture(t);
    const root = join(options.home, 'custom/skills'), wrapper = join(options.home, 'custom/extensions/memos-project-memory.js');
    await manifest(options.home, 'cline-cli', { installed: true, files: [file(wrapper), file(join(root, 'memos-project-memory/SKILL.md'))] });
    const plan = await prepareNative(getProfile('cline-cli'), options);
    assert.equal(plan.writes[0]!.path, join(dirname(wrapper), 'memos-project-memory.ts'));
    assert.ok(plan.writes.slice(1).every(item => item.path.startsWith(root + '/')));
    assert.match(plan.writes[0]!.text, /cline-cli\/extension\/index\.ts/);
  });

  test('DSH rejects malformed or edited config before writing native files', async t => {
    const options = await fixture(t), dshHome = join(options.home, '.dsh');
    await mkdir(dshHome, { recursive: true });
    const path = join(dshHome, 'cordis.patch.yml');
    for (const text of ['mapping: value\n', '# memos-project-memory:start\nuser edit\n']) {
      await writeFile(path, text);
      await assert.rejects(prepareNative(getProfile('deepseek-harness'), options), /DSH|configuration/);
      assert.equal(await readFile(path, 'utf8'), text);
      await assert.rejects(readdir(join(options.home, '.memos-project-memory')), { code: 'ENOENT' });
    }
  });

  test('OpenCode preparation ignores an explicitly uninstalled alternate version and rejects an active one', async t => {
    const options = await fixture(t);
    await manifest(options.home, 'opencode-v2', { installed: false, files: [] });
    await prepareNative(getProfile('opencode-v1'), options);
    await manifest(options.home, 'opencode-v2', { installed: true, files: [] });
    await assert.rejects(prepareNative(getProfile('opencode-v1'), options), /other OpenCode/);
  });
}

test('failure hook upgrades preserve user commands, install once and uninstall cleanly',async t=>{
 for(const id of ['codebuddy-cli','deepagents-dcode']){
  const home=await mkdtemp(join(tmpdir(),'pm-hook-upgrade-'));
  t.after(()=>rm(home,{recursive:true,force:true}));
  const options={home,cwd:home};
  const path=join(home,'.memos-project-memory/adapters',id+'.json');
  await installAdapter(id,options);
  const record=JSON.parse(await readFile(path,'utf8'));
  const config=JSON.parse(await readFile(record.configPath,'utf8'));
  const user={hooks:[{type:'command',command:'user-hook'}]};
  config.hooks.PostToolUseFailure=[user];
  delete record.entries.PostToolUseFailure;
  await writeFile(path,JSON.stringify(record));
  await writeFile(record.configPath,JSON.stringify(config));
  await installAdapter(id,options);await installAdapter(id,options);
  const current=JSON.parse(await readFile(record.configPath,'utf8'));
  assert.deepEqual(current.hooks.PostToolUseFailure[0],user);
  assert.equal(current.hooks.PostToolUseFailure.length,2);
  if(id==='deepagents-dcode')assert.equal(current.hooks.SubagentStart.length,1);
  await uninstallAdapter(id,options);
  assert.deepEqual(JSON.parse(await readFile(record.configPath,'utf8')).hooks.PostToolUseFailure,[user]);
 }
});
