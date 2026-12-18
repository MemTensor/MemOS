import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { installAdapter, uninstallAdapter } from '../../src/adapters/installer.ts';

test('Doubao installs only CLI Skills and drops obsolete connector metadata on upgrade',async t=>{
  const home=await mkdtemp(join(tmpdir(),'doubao-skill-'));
  t.after(()=>rm(home,{recursive:true,force:true}));
  const path=join(home,'.memos-project-memory/adapters/doubao-work.json');
  const first=await installAdapter('doubao-work',{home});
  assert.equal(first.mcp,undefined);
  assert.doesNotMatch(first.instructions.join(' '),/MCP|hook/i);
  assert.ok(first.files.every(file=>file.startsWith(join(home,'DoubaoWork/skills')+'/') && file.endsWith('.md')));
  const skills=first.files.filter(file=>file.endsWith('/SKILL.md'));
  assert.equal(skills.length,4);
  for(const file of first.files){
    const text=await readFile(file,'utf8');
    if(skills.includes(file)) {
      assert.match(text,/doubao-work\/cli\.ts'/);
      assert.doesNotMatch(text,/hook|On other hosts/i);
    }
    assert.doesNotMatch(text,/context_token|\bMCP\b|search_project_memory|list_topics|get_source_messages|get_task_status|add_materials|add_conclusions/);
  }
  const manifest=JSON.parse(await readFile(path,'utf8'));
  assert.equal(manifest.mcp,undefined);
  assert.equal(manifest.mcpConfig,undefined);
  await writeFile(path,JSON.stringify({...manifest,mcp:{status:'optional'},mcpConfig:{path:join(home,'old.json')}}));
  for(let i=0;i<2;i++){
    const installed=await installAdapter('doubao-work',{home});
    assert.deepEqual(installed,first);
    assert.deepEqual(JSON.parse(await readFile(path,'utf8')),manifest);
  }
  await uninstallAdapter('doubao-work',{home});
  for(const file of first.files)await assert.rejects(readFile(file),{code:'ENOENT'});
});
