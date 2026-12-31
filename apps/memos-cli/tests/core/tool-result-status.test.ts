import assert from 'node:assert/strict';
import test from 'node:test';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import { serializeRequest } from '../../src/cloud/protocol.ts';
import { uploadMessages } from '../../src/adapters/_shared/message-content.ts';
import type { Message } from '../../src/adapters/types.ts';

function wire(message:Message) {
 const projected=filterUploadTraces([{message,sourceId:'source',raw:{}}],'codex-cli').map(r=>r.message!);
 const request=messageRequest('local',{id:'fixture',agentType:'codex-cli'},'space',projected);
 return JSON.parse(serializeRequest('add/message',request)).messages;
}

test('tool results preserve exit codes on the wire without adding cloud fields or rewriting stdout',()=>{
 for(const exit_code of [0,37,-1]){
  const message={role:'tool',content:'{"output":"original"}',tool_call_id:'shell',exit_code,chat_time:'2026-12-01T12:00:00.000Z'};
  const [result]=wire(message);
  assert.equal(result.tool_call_id,'shell');
  assert.equal(result.chat_time,message.chat_time);
  assert.equal(result.exit_code,undefined);
  assert.deepEqual(JSON.parse(result.content),{exit_code,content:message.content});
  assert.equal(uploadMessages(message,true)[0].content,message.content);
 }
 const [failed]=wire({role:'tool',tool_call_id:'a',status:'failed',exit_code:2,content:''});
 assert.deepEqual(JSON.parse(failed.content),{status:'failed',exit_code:2,content:''});
 const embedded='{"exit_code":37,"output":"ok"}';
 assert.equal(wire({role:'tool',tool_call_id:'a',content:embedded})[0].content,embedded);
});

test('an explicit false success is a failure even without status, for standalone and embedded results',()=>{
 const failed={role:'tool',tool_call_id:'tool',success:false,content:'partial'};
 assert.deepEqual(JSON.parse(wire(failed)[0].content),{is_error:true,content:'partial'});
 assert.deepEqual(JSON.parse(wire({...failed,status:'cancelled'})[0].content),{status:'cancelled',content:'partial'});
 assert.equal(wire({...failed,success:true})[0].content,'partial');
 assert.equal(wire({...failed,success:'false'})[0].content,'partial');
 assert.equal(uploadMessages(failed,true)[0].content,'partial');
 const [block]=wire({role:'assistant',content:[{type:'tool_result',tool_use_id:'x',success:false,exit_code:3,content:'partial'}]});
 assert.equal(block.tool_call_id,'x');
 assert.deepEqual(JSON.parse(block.content),{is_error:true,exit_code:3,content:'partial'});
});
