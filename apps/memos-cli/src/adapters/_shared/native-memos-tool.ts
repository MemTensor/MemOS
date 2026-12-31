import { routingEnvironmentKeys } from './host-session.ts';
export { routingEnvironmentKeys };
import { run, type CliResult, type Request } from '../../cli/run.ts';
import { isAbsolute } from 'node:path';
import { outputOptions } from '../../cli/personal.ts';

export const memosToolDescription = 'Execute MemOS commands. Pass business arguments after memos as args, for example ["search", "question"] or ["space", "list", "--scope", "project"]. For requested attachments use ["add", "Keep report", "--attach", "/absolute/path/report.pdf", "https://example.org/layout.png"]. Put optional text first. Each --attach takes one or more absolute paths or cloud-accessible HTTP(S) URLs with supported extensions. Alternatively use --input with an absolute JSON path and messages[].attachments. The plugin encodes local files. The host supplies session context automatically.';
export const memosToolSchema = {
 type:'object',properties:{args:{type:'array',items:{type:'string'}}},required:['args'],additionalProperties:false,
};

export function nativeContextEnvironment(env:NodeJS.ProcessEnv,context:string):NodeJS.ProcessEnv {
 const result={...env};
 for(const key of routingEnvironmentKeys)delete result[key];
 result.MEMOS_PM_BIND_CONTEXT=context;
 return result;
}

/** A host-owned token is private execution metadata; it never becomes an argv option. */
export async function nativeMemos(args:unknown,context:string,request?:Request,io:'embedded'|'shell'='embedded'):Promise<CliResult> {
 const fail=(status:'INVALID_INPUT'|'CONTEXT_MISSING',message:string):CliResult=>({ok:false,status,data:null,error:{message}});
 if(!Array.isArray(args)||args.some(arg=>typeof arg!=='string'))return fail('INVALID_INPUT','args must be an array of strings');
 let normalized:string[];
 try{normalized=outputOptions(args).args;}catch{return fail('INVALID_INPUT','Use --format json|text at most once');}
 const command=normalized[0];
 for(const arg of normalized) {
  const option=arg.split('=',1)[0];
  if(option==='--context'||option==='--session-id'
   ||option==='--conversation-id'&&['search','add','correct'].includes(command))
   return fail('INVALID_INPUT','The host supplies the current session and turn; pass only business arguments');
 }
 if(io==='embedded'&&!normalized.includes('--help')&&!normalized.includes('-h')) {
  // stdin belongs to the host (MCP framing or its interactive terminal), not
  // this in-process CLI invocation. Relative files likewise have no tool cwd.
  if(command==='add'||command==='correct') {
   const index=normalized.indexOf('--input'),file=index<0?undefined:normalized[index+1];
   if(file==='-')return fail('INVALID_INPUT','Native tools cannot read stdin; use text arguments or an absolute JSON file path');
   if(file!==undefined&&!file.startsWith('--')&&!isAbsolute(file))return fail('INVALID_INPUT','Native --input requires an absolute file path');
  }
  if(command==='extract'&&!normalized.includes('--message')&&!normalized.includes('--messages')) {
   let material=false;
   for(let index=1;index<normalized.length;index++) {
    if(normalized[index]==='--conversation-id'){index++;continue;}
    if(!normalized[index].startsWith('--'))material=true;
   }
   if(!material)return fail('INVALID_INPUT','Native tools cannot read stdin; supply extraction text or --messages');
  }
 }
 if(!context)return fail('CONTEXT_MISSING','This tool call lacks valid execution context');
 const result=await run(normalized,request,{MEMOS_PM_BIND_CONTEXT:context},{absolutePathsOnly:io==='embedded'});
 // Preserve source conversation_id and project business fields. Only legacy
 // current-route fields are private, including at the response's data boundary.
 const clean=(value:unknown):unknown=>{
  if(!value||typeof value!=='object'||Array.isArray(value))return value;
  const {sessionId,conversationId,createContext,mcpContext,createIdentifiers,identifiers,context:route,...business}=value as Record<string,unknown>;
  return business;
 };
 return {...clean(result) as CliResult,...(result.data?{data:clean(result.data)}:{})} as CliResult;
}
