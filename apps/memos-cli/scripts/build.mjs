import { readdir, readFile, writeFile, mkdir, rm, chmod, mkdtemp, rename, lstat, cp } from 'node:fs/promises';
import { join, dirname, relative } from 'node:path';
import { createHash, randomUUID } from 'node:crypto';
import ts from 'typescript';
import { pathToFileURL } from 'node:url';

// Each entry loads one immutable dependency graph. Only current.json selects a release.
const staging = await mkdtemp('.dist-build-'), outputs = new Map();
async function build(dir) {
 for (const entry of (await readdir(dir, { withFileTypes: true })).sort((a,b)=>a.name.localeCompare(b.name))) {
  const path = join(dir, entry.name);
  if (entry.isDirectory()) { await build(path); continue; }
  if (!path.endsWith('.ts')) continue;
  const name = path.slice('src/'.length).replace(/\.ts$/, '.js');
  const result = ts.transpileModule(await readFile(path,'utf8'), { reportDiagnostics:true, compilerOptions:{target:ts.ScriptTarget.ES2023,module:ts.ModuleKind.ESNext} });
  const errors = result.diagnostics?.filter(item=>item.category===ts.DiagnosticCategory.Error)??[];
  if (errors.length) throw new Error(`${path}: ${errors.map(item=>ts.flattenDiagnosticMessageText(item.messageText,'\n')).join('\n')}`);
  const output = result.outputText.replace(/(from\s*['"]|import\(['"]|new URL\(['"])([^'"\n]+)\.ts(['"])/g,'$1$2.js$3')
   .replace(/import\.meta\.main/g,"(import.meta.main || globalThis[Symbol.for('memos-project-memory.main')] === import.meta.url)");
  outputs.set(name,output);
  await mkdir(join(staging,'dist',dirname(name)),{recursive:true});
  await writeFile(join(staging,'dist',name),output);
 }
}
async function hashTree(hash, dir, prefix='') {
 for (const entry of (await readdir(dir,{withFileTypes:true})).sort((a,b)=>a.name.localeCompare(b.name))) {
  const name=join(prefix,entry.name),path=join(dir,entry.name);
  if(entry.isDirectory())await hashTree(hash,path,name);
  else if(entry.isFile())hash.update(name).update('\0').update(await readFile(path)).update('\0');
 }
}
function exportsOf(name,code) {
 const names=new Set(),file=ts.createSourceFile(name,code,ts.ScriptTarget.Latest,true,ts.ScriptKind.JS);
 for(const statement of file.statements){
  if(ts.isExportAssignment(statement)){names.add('default');continue;}
  if(ts.isExportDeclaration(statement)){
   if(statement.exportClause&&ts.isNamedExports(statement.exportClause))for(const item of statement.exportClause.elements)names.add(item.name.text);
   else throw new Error(`Unsupported wildcard export in ${name}`);
  }
  if(!statement.modifiers?.some(item=>item.kind===ts.SyntaxKind.ExportKeyword))continue;
  if(statement.modifiers.some(item=>item.kind===ts.SyntaxKind.DefaultKeyword)){names.add('default');continue;}
  if(ts.isVariableStatement(statement))for(const declaration of statement.declarationList.declarations){
   if(!ts.isIdentifier(declaration.name))throw new Error(`Unsupported exported binding in ${name}`);
   names.add(declaration.name.text);
  }
  else if(statement.name)names.add(statement.name.text);
 }
 return [...names];
}
async function atomic(path,text){
 if(await readFile(path,'utf8').catch(()=>null)===text)return;
 await mkdir(dirname(path),{recursive:true});
 const temp=path+'.'+randomUUID();await writeFile(temp,text);await rename(temp,path);
}
async function removeStale(relativePath='') {
 for(const entry of await readdir(join('dist',relativePath),{withFileTypes:true})){
  if(!relativePath&&entry.name==='releases')continue;
  const name=join(relativePath,entry.name);
  if(entry.isDirectory())await removeStale(name);
  else if(entry.isFile()&&name.endsWith('.js')&&!outputs.has(name))await rm(join('dist',name));
 }
}
try {
 await build('src');
 for(const directory of ['viewer','skills'])if(await lstat(directory).catch(()=>null))await cp(directory,join(staging,directory),{recursive:true});
 if(await lstat(join(staging,'viewer')).catch(()=>null)){
  const markdownIt=new URL(import.meta.resolve('markdown-it/browser'));
  await cp(markdownIt,join(staging,'viewer','markdown-it.js'));
  await cp(new URL('../../LICENSE',markdownIt),join(staging,'viewer','markdown-it.LICENSE'));
 }
 const metadata=JSON.parse(await readFile('package.json','utf8').catch(()=>'{"type":"module"}'));
 await writeFile(join(staging,'package.json'),JSON.stringify({type:'module',version:metadata.version}));
 // Dependencies and storage compatibility are part of the release, alongside code and assets.
 const epoch=Number(outputs.get('runtime/revision.js')?.match(/export const STORAGE_EPOCH = (\d+)/)?.[1]??1);
 const compatibility={storageEpoch:epoch,dependencies:metadata.dependencies??{}};
 await writeFile(join(staging,'compatibility.json'),JSON.stringify(compatibility));
 const hash=createHash('sha256');await hashTree(hash,staging);
 const revision=hash.digest('hex');
 let viewer;
 if(outputs.has('runtime/viewer-assets.js')){
  const {loadViewerAssets,viewerAssetInfo,viewerAssets}=await import(pathToFileURL(join(staging,'dist/runtime/viewer-assets.js')));
  const assets=await loadViewerAssets(pathToFileURL(staging+'/'));
  viewer=Object.fromEntries(viewerAssets.map(name=>[name,viewerAssetInfo(assets.get(name))]));
 }
 await writeFile(join(staging,'release.json'),JSON.stringify({revision,storageEpoch:compatibility.storageEpoch,viewer}));
 await chmod(join(staging,'dist/cli/index.js'),0o755);
 const existing=await lstat('dist').catch(error=>{if(error.code!=='ENOENT')throw error;});
 if(existing?.isSymbolicLink())throw new Error('Build output directory must not be a symbolic link');
 await mkdir('dist/releases',{recursive:true});
 const release=join('dist/releases',revision);
 if(!await lstat(release).catch(()=>null))await rename(staging,release);
 const old=JSON.parse(await readFile('dist/current.json','utf8').catch(()=>'null'));
 await atomic('dist/_load.mjs',`import {readFileSync} from 'node:fs';
export async function load(path,main){
 const {current}=JSON.parse(readFileSync(new URL('./current.json',import.meta.url),'utf8'));
 if(!/^[a-f0-9]{64}$/.test(current))throw new Error('Invalid runtime release');
 const url=new URL('./releases/'+current+'/dist/'+path,import.meta.url);
 if(main)globalThis[Symbol.for('memos-project-memory.main')]=url.href;
 return import(url.href);
}
`);
 for(const [name,code] of outputs){
  const loader=relative(dirname(join('dist',name)),join('dist','_load.mjs')).replaceAll('\\','/');
  const names=exportsOf(name,code);
  let facade=(code.startsWith('#!')?code.split('\n')[0]+'\n':'')+`import {load as __memos_load} from ${JSON.stringify(loader.startsWith('.')?loader:'./'+loader)};\nconst __memos_release = await __memos_load(${JSON.stringify(name)}, import.meta.main);\n`;
  for(const item of names)facade+=item==='default'?'export default __memos_release.default;\n':`export const ${item} = __memos_release.${item};\n`;
  await atomic(join('dist',name),facade);
 }
 await chmod('dist/cli/index.js',0o755);
 // Keep rollback builds on disk, but only ship the selected release in npm packages.
 await atomic('dist/.npmignore',`/releases/*\n!/releases/${revision}/\n`);
 // Published after every required facade and the complete release are available.
 await atomic('dist/current.json',JSON.stringify({current:revision,previous:old?.current===revision?old.previous:old?.current??null}));
 if(existing)await removeStale();
} finally {await rm(staging,{recursive:true,force:true});}
