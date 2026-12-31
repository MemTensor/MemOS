import { randomUUID } from 'node:crypto';
import { serviceRequest } from '../_shared/client.ts';
import { object } from '../_shared/transcript.ts';
import { validateMcpCall } from '../../mcp/tools.ts';

type Request=(path:string,body:unknown)=>Promise<unknown>;
const field='__memos_grok_call';
const endpoint='/api/grok-mcp/';

// Grok 2 sends only progressToken in _meta. Its native hook can attach a
// one-use correlation value. The private context never leaves the local service/transport.
export async function grokMcpHook(event:string,raw:Record<string,any>,turnId?:string,request:Request=serviceRequest){
 const {sessionId,toolUseId:callId,toolName,toolInput:tool}=raw;
 if(!sessionId||!callId||!toolName?.startsWith('memos__'))return;
 const identity={agentType:'grok-build',sessionId,callId};
 if(/^post_?tool_?use/i.test(event)){
  for(const input of [raw.toolInput,raw.tool_input])if(input?.tool_input)delete input.tool_input[field];
  await request(endpoint+'end',identity).catch(()=>{});
  return;
 }
 if(!/^pre_?tool_?use$/i.test(event)||!turnId||raw.agent_id||raw.agentId||raw.toolInputTruncated||
    raw.promptId&&raw.promptId!==turnId||tool?.tool_name!==toolName)return;
 const name=toolName.slice('memos__'.length),args=tool.tool_input;
 if(validateMcpCall(name,args))return;
 const nonce=randomUUID();
 const result=await request(endpoint+'register',{...identity,turnId,args:{name,args,nonce}}).catch(()=>undefined);
 if(object(result).registered!==true)return;
 return {hookSpecificOutput:{hookEventName:'PreToolUse',updatedInput:{...tool,
  tool_input:{...args,[field]:{sessionId,callId,nonce}}}}};
}

export function grokMcpRequest(input:any,request:Request=serviceRequest){
 if(input?.method!=='tools/call'||!Object.hasOwn(object(input.params?.arguments),field))return;
 const {name,_meta}=input.params;
 const {[field]:carrier,...args}=input.params.arguments;
 const {sessionId,callId,nonce}=object(carrier);
 return {input:{...input,params:{...input.params,arguments:args}},context:async()=>{
  if(Object.keys(object(_meta)).some(key=>key!=='progressToken')||
     Object.keys(object(carrier)).sort().join(',')!=='callId,nonce,sessionId'||validateMcpCall(name,args))return '';
  const result=await request(endpoint+'redeem',{agentType:'grok-build',sessionId,callId,args:{name,args,nonce}});
  const context=object(result).context;
  return typeof context==='string'?context:'';
 }};
}
