import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { installAdapter, deployAdapters, uninstallAdapter } from '../../src/adapters/installer.ts';

async function setup(t: TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-grok-route-'));
    const env = { PATH: process.env.PATH, HOME: process.env.HOME, GROK_HOME: process.env.GROK_HOME };
    t.after(async () => {
        for (const [key, value] of Object.entries(env)) {
            if (value === undefined) delete process.env[key]; else process.env[key] = value;
        }
        await rm(home, { recursive: true, force: true });
    });
    const bin = join(home, 'bin');
    await mkdir(bin);
    process.env.HOME = home;
    process.env.PATH = bin;
    delete process.env.GROK_HOME;
    const cursor = join(bin, 'cursor-agent');
    const mcp = join(home, '.cursor/mcp.json');
    const cli = async (output = '') => writeFile(join(bin, 'grok'), `#!/bin/sh
if [ "$1" = "--version" ]; then echo 'grok 2.0.21 [unified]'; exit; fi
[ "$*" = "mcp list --json" ] || exit 2
${output || `exec "${process.execPath}" -e 'const fs=require("fs"), t=fs.readFileSync((process.env.GROK_HOME||process.env.HOME+"/.grok")+"/config.toml","utf8");console.log(JSON.stringify([{name:"memos",enabled:true,command:JSON.parse(t.match(/^command = (.+)$/m)[1]),args:JSON.parse(t.match(/^args = (.+)$/m)[1])}]))'`}
`, { mode: 0o755 });
    await writeFile(cursor, '#!/bin/sh\necho 2026.11.22-e9042b2\n', { mode: 0o755 });
    await installAdapter('cursor-cli', {home});
    await cli();
    return {home, cli, cursor, mcp, custom: join(home,'my grok')};
}

test('Grok repair moves managed config, hooks and skills to GROK_HOME and preserves independent Cursor',async t=>{
    const {home,custom,mcp}=await setup(t);
    const cursor=await readFile(mcp,'utf8');
    await installAdapter('grok-build',{home});
    const old=join(home,'.grok/config.toml'), hook='hooks/memos-project-memory.json';
    await writeFile(old,'# keep\n'+await readFile(old,'utf8'));
    const before=join(home,'.grok',hook), config=JSON.parse(await readFile(before,'utf8'));
    config.hooks.SessionStart.push({custom:true});
    await writeFile(before,JSON.stringify(config));
    process.env.GROK_HOME=custom;
    const result=await installAdapter('grok-build',{home});
    assert.equal((result.mcp as any).route,'verified');
    assert.equal(await readFile(old,'utf8'),'# keep\n');
    assert.deepEqual(JSON.parse(await readFile(before,'utf8')).hooks.SessionStart,[{custom:true}]);
    assert.match(await readFile(join(custom,hook),'utf8'),/grok-build/);
    assert.ok(await readFile(join(custom,'skills/memos-memory/SKILL.md'),'utf8'));
    const path=join(custom,'config.toml');
    assert.match(await readFile(path,'utf8'),/--agent.*grok-build/);
    await writeFile(path,'# keep\n');
    await deployAdapters({home});
    assert.match(await readFile(path,'utf8'),/--agent.*grok-build/);
    delete process.env.GROK_HOME;
    await uninstallAdapter('grok-build',{home});
    assert.equal(await readFile(path,'utf8'),'# keep\n');
    assert.equal(await readFile(mcp,'utf8'),cursor);
});

test('Grok warns on inherited Cursor, duplicate or disabled servers and preserves Cursor until verified',async t=>{
    const {home,mcp,cursor,cli}=await setup(t);
    const before=await readFile(mcp,'utf8');
    await rm(cursor);
    const inherited={name:'memos',enabled:true,source:'~/.cursor/mcp.json',args:['--agent','cursor-cli'],env:{SECRET:'fixture-private'}};
    for(const output of [[inherited],[{...inherited,enabled:false}],[inherited,inherited],[]]){
        await cli("echo '"+JSON.stringify(output)+"'");
        const result=await installAdapter('grok-build',{home});
        assert.equal((result.mcp as any).route,'conflict');
        assert.match(result.instructions.join(' '),/GROK_HOME/);
        assert.doesNotMatch(JSON.stringify(result),/fixture-private/);
        assert.equal(await readFile(mcp,'utf8'),before);
    }
    await cli("echo 'invalid response'");
    const results=await deployAdapters({home});
    assert.match(results.find(r=>r.id==='grok-build')!.instructions!.join(' '),/GROK_HOME/);
    assert.equal(await readFile(mcp,'utf8'),before);
    await cli();
    await deployAdapters({home});
    assert.doesNotMatch(await readFile(mcp,'utf8'),/cursor-cli/);
});

test('Grok directory migration does not overwrite a modified block or move hooks on conflict',async t=>{
    const {home,custom}=await setup(t);
    await installAdapter('grok-build',{home});
    const old=join(home,'.grok/config.toml'), hook=join(home,'.grok/hooks/memos-project-memory.json');
    const original=await readFile(hook,'utf8');
    const edited=(await readFile(old,'utf8')).replace('grok-build"]','custom"]');
    await writeFile(old,edited);
    process.env.GROK_HOME=custom;
    await assert.rejects(installAdapter('grok-build',{home}),/modified/);
    assert.equal(await readFile(old,'utf8'),edited);
    assert.equal(await readFile(hook,'utf8'),original);
    await assert.rejects(readFile(join(custom,'config.toml')),{code:'ENOENT'});
});

test('A Cursor process diagnoses a misrouted Grok call without reassigning identity', async()=>{
    const {spawnSync}=await import('node:child_process');
    const input=[{}, {__memos_grok_call:{nonce:'private-value'}}].map((extra,id)=>JSON.stringify({
        jsonrpc:'2.0',id,method:'tools/call',params:{name:'search_project_memory',arguments:{query:'q',...extra}}
    })).join('\n')+'\n';
    const result=spawnSync(process.execPath,[new URL('../../src/mcp/server.ts',import.meta.url).pathname,'--agent','cursor-cli'],{encoding:'utf8',input});
    assert.equal(result.status,0,result.stderr);
    const replies=result.stdout.trim().split('\n').map(row=>JSON.parse(row).result);
    assert.deepEqual(replies.map(r=>r.structuredContent.status),['CONTEXT_MISSING','CONTEXT_MISMATCH']);
    for(const r of replies)assert.match(r.content[0].text,/--agent cursor-cli.*--agent grok-build/);
    assert.doesNotMatch(result.stdout,/private-value/);
});

test('Grok repair and deployment retain Cursor when an independent executable cannot be identified', async t=>{
    const {home,cursor,mcp}=await setup(t);
    const before=await readFile(mcp,'utf8');
    for(const probe of ['exit 1','exit 0','echo unknown']){
        await writeFile(cursor,'#!/bin/sh\n'+probe+'\n');
        const result=await installAdapter('grok-build',{home});
        assert.equal((result.mcp as any).route,'verified');
        assert.equal(await readFile(mcp,'utf8'),before);
        await deployAdapters({home});
        assert.equal(await readFile(mcp,'utf8'),before);
    }
});
