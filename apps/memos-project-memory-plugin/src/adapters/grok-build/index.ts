import { basename, dirname, isAbsolute } from 'node:path';
import { runHook } from '../_shared/hooks.ts';
import { hostShellHook } from '../_shared/shell.ts';
import { object, textField, transcriptLines } from '../_shared/transcript.ts';
import { nativeToolTurn } from './identity.ts';
import { grokMcpHook } from './mcp.ts';
export { profile } from './profile.ts';

/** Grok 1.0.112 omits promptId from tool hooks but persists it on each ACP tool_call. */
export async function grokToolTurn(raw:Record<string,any>,env:NodeJS.ProcessEnv=process.env){
 const path=raw.transcriptPath;
 if(typeof path==='string'&&isAbsolute(path)&&basename(path)===raw.sessionId+'.jsonl')
  return nativeToolTurn(raw,env).catch(()=>undefined);
 if(typeof path!=='string'||!isAbsolute(path)||basename(path)!=='updates.jsonl'||basename(dirname(path))!==raw.sessionId
   ||!raw.toolUseId||raw.toolInputTruncated)return;
 let owner:string|undefined;
 for await(const line of transcriptLines(path)){
  if(!line.trim())continue;
  const row=JSON.parse(line),params=row.params,update=params?.update;
  if(row.method!=='session/update'||update?.sessionUpdate!=='tool_call'||update.toolCallId!==raw.toolUseId)continue;
  if(owner||params.sessionId!==raw.sessionId||update.title!==raw.toolName)return;
  owner=textField(object(params._meta),'promptId');
  if(!owner)return;
 }
 return owner;
}

if(import.meta.main)await runHook('grok-build',async(name,input)=>{
 const raw=object(input),command=textField(object(raw.toolInput),'command');
 if(typeof raw.toolName==='string'&&raw.toolName.startsWith('memos__')){
  const turn=/^pre_?tool_?use$/i.test(name)?await grokToolTurn(raw).catch(()=>undefined):undefined;
  return grokMcpHook(name,raw,turn);
 }
 if(raw.toolName!=='run_terminal_command'||!command||!/^\s*(memos\s|MEMOS_PM_TOOL_CALL=)/.test(command))return;
 if(!/^pre_?tool_?use$/i.test(name))return hostShellHook('grok-build',name,raw);
 const turn=await grokToolTurn(raw).catch(()=>undefined);
 const promptId=raw.promptId&&raw.promptId!==turn?undefined:turn;
 const decision=await hostShellHook('grok-build',name,{...raw,promptId});
 // Never log command text, workspace paths or credentials.
 const updated=object(object(decision).hookSpecificOutput).updatedInput;
 if(textField(object(updated),'command')?.startsWith("MEMOS_PM_TOOL_CALL='' ")){
  console.error(promptId?'[memos-project-memory] Grok Shell registration failed.':
   '[memos-project-memory] Grok could not verify the Shell call against the active turn and transcript.');
 }
 return decision;
});
