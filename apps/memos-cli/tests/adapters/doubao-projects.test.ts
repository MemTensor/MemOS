import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { discoverProjects } from '../../src/adapters/projects.ts';
import { doubaoChatCachePath } from '../../src/adapters/doubao-work/capture.ts';
import { cacheWrite, projectKey, projectSnapshot } from '../helpers/doubao-project-cache.ts';

test('discover uses the latest complete native project list including renames and an explicit empty list', async t => {
  const home = await mkdtemp(join(tmpdir(), 'doubao-projects-'));
  t.after(() => rm(home, {recursive: true, force: true}));
  const dir = doubaoChatCachePath(home);
  await mkdir(dir, {recursive:true});
  const discover = () => discoverProjects('doubao-work', {home});
  const save = (file: string, record: unknown, seq: bigint) => writeFile(join(dir, file), cacheWrite(projectKey,record,seq));
  const project = {name:'New title',root:'/work/original-directory'};
  await save('000009.log',projectSnapshot([{...project,name:'Old title'}, {name:'Archived',root:'/archive'}]), 3n);
  await save('000002.log',projectSnapshot([project]), 6n);
  assert.deepEqual(await discover(),[{...project,workspaceKey:'1'}]);
  await save('000002.log',projectSnapshot([project],true), 7n);
  await assert.rejects(discover);
  await save('000002.log',projectSnapshot([{...project}, {...project, name:'Same folder'}, {name:'New project',root:''}]), 8n);
  assert.deepEqual((await discover()).map(({name,bindingUnavailable}) => [name,bindingUnavailable]), [
    ['New title','shared-directory'], ['Same folder','shared-directory'], ['New project','no-directory'],
  ]);
  await save('000002.log',projectSnapshot([]), 9n);
  assert.deepEqual(await discover(),[]);
  await save('000002.log',undefined, 10n);
  await assert.rejects(discover);
});
