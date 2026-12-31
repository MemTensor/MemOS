import { fileURLToPath } from 'node:url';
import { StdioMcpClient } from '../../mcp/client.ts';
import { mcpTools, validateMcpCall } from '../../mcp/tools.ts';
import { packageModule } from '../../runtime/paths.ts';
import { routingEnvironmentKeys } from './native-memos-tool.ts';

export interface NativeMcpClient {
 listTools():Promise<Array<Record<string,any>>>;
 callTool(name:string,args:unknown,metadata:Record<string,unknown>,signal?:AbortSignal):Promise<Record<string,any>>;
 close():Promise<void>;
}
export interface NativeMcp {
 call(name:string,args:unknown,context:string,signal?:AbortSignal):Promise<Record<string,any>>;
 close():Promise<void>;
}
/** Host tools share the standard MCP contract and transport; only identity acquisition differs. */
export function createNativeMcp(agentType:string,transport?:NativeMcpClient,executable=process.versions.bun?'node':process.execPath):NativeMcp {
 const env={...process.env};for(const key of routingEnvironmentKeys)delete env[key];
 const client=transport??new StdioMcpClient({command:executable,args:[fileURLToPath(packageModule('mcp/server')),'--agent',agentType],env});
 let ready:Promise<void>|undefined,closed=false;
 return {
  async call(name,args,context,signal){
   if(closed)throw new Error('MemOS MCP bridge is closed');
   if(!context)throw new Error('This execution lacks valid host context');
   const error=validateMcpCall(name,args);if(error)throw new Error(error);
   // Fix both business input and execution identity before any transport await.
   const snapshot=JSON.parse(JSON.stringify({args,metadata:{agentType,context}}));
   ready??=client.listTools().then(tools=>{
    if(tools.length!==mcpTools.length||new Set(tools.map(tool=>tool.name)).size!==mcpTools.length||tools.some(tool=>!mcpTools.some(expected=>expected.name===tool.name)))throw new Error('Unexpected MemOS MCP tool list');
   });
   await ready;
   if(closed)throw new Error('MemOS MCP bridge is closed');
   return client.callTool(name,snapshot.args,snapshot.metadata,signal);
  },
  async close(){closed=true;await client.close();},
 };
}
export const nativeMcpTools=mcpTools.map(tool=>({...tool,nativeName:'memos_'+tool.name}));
/** Use the host-owned Zod instance; no SDK or schema package is a plugin dependency. */
export function openCodeArgs(z:any,schema:any):Record<string,any> {
 const convert=(s:any):any=>{
  let value:any;
  if(Array.isArray(s.type))value=z.union(s.type.map((type:string)=>convert({...s,type})));
  else if(s.enum)value=z.enum(s.enum);
  else if(s.type==='object')value=z.object(openCodeArgs(z,s)).strict();
  else if(s.type==='array')value=z.array(convert(s.items??{}));
  else if(s.type==='integer')value=z.number().int();
  else if(s.type==='string')value=z.string();
  else value=z.unknown();
  if(s.minLength)value=value.min(s.minLength);if(s.minItems)value=value.min(s.minItems);
  if(s.minimum!==undefined)value=value.min(s.minimum);if(s.maximum!==undefined)value=value.max(s.maximum);
  return value;
 };
 return Object.fromEntries(Object.entries(schema.properties??{}).map(([key,s])=>{const value=convert(s);return[key,(schema.required??[]).includes(key)?value:value.optional()];}));
}
