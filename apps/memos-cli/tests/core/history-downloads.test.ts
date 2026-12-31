import test from 'node:test';
import assert from 'node:assert/strict';
import { profiles } from '../../src/adapters/registry.ts';
import { rememberHistoryDownload } from '../../src/storage/history-downloads.ts';
import { Store, seedLegacyBatch } from '../helpers/configured-service.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import { serializeRequest } from '../../src/cloud/protocol.ts';

const time = '2026-12-15T09:19:42.701Z';
const messages = [{ role:'user',content:'HISTORY_ONLY "quoted } ]" C:\\tmp\\path\nnext line',chat_time:time }];
const download = { ok:true, status:'OK',data:{ conversation_id:'previous', messages }, error:null };
const text = JSON.stringify(download);
const ordinary = 'C:\\new\\test\n{"messages":[{"content":"business data"}]}\n';

test('all registered Agents keep the original trace but exclude downloaded bodies from the actual batch', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    for (const {agentId:agentType} of profiles) {
        const owner = { agentType, nativeSessionId:'shared-native-id', cwd:process.cwd() };
        const session = store.registerSession(owner);
        store.startTurn(session.id, 'turn');
        const result = {role:'tool',tool_call_id:'call',content:[{type:'text',text:ordinary+text+'\nafter'}],chat_time:time};
        const records = [ {role:'assistant',content:'',tool_calls:[{id:'call',type:'function',function:{name:'shell',arguments:'{}'}}],chat_time:time},
            result ].map((message,i) => ({sourceId:'source-'+i,nativeTurnId:'turn',raw:{type:'message',message},message}));
        assert.match(JSON.stringify(store.uploadTraces(session.id,records).map(row=>row.message)),/HISTORY_ONLY/,agentType);
        rememberHistoryDownload(store.db,owner,download);
        assert.equal(store.capture(session.id,records),2,agentType);
        seedLegacyBatch(store, session.id,'turn');
        const batch = store.row('SELECT messages FROM batches WHERE sessionId=?',session.id);
        assert.ok(batch,agentType);
        const wire = serializeRequest('add/message',messageRequest('fixture',session,'space',JSON.parse(String(batch.messages))));
        assert.doesNotMatch(wire,/HISTORY_ONLY/,agentType);
        const tool = JSON.parse(wire).messages.at(-1);
        assert.equal(tool.tool_call_id,'call',agentType);
        assert.equal(tool.chat_time,time,agentType);
        assert.equal(tool.content,ordinary+'{"type":"memos_history_read","message_count":1}\nafter',agentType);
        const trace = store.row("SELECT message FROM traces WHERE sessionId=? AND json_extract(message,'$.role')='tool'",session.id);
        assert.match(String(trace?.message),/HISTORY_ONLY/,agentType);
    }
    assert.doesNotMatch(JSON.stringify(store.rows('SELECT * FROM history_downloads')),/HISTORY_ONLY/);
});

test('nested tool blocks, pipeline transformations and execution ownership', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const owner = {agentType:'codex-cli',nativeSessionId:'parent',cwd:process.cwd()};
    const session = store.registerSession(owner);
    rememberHistoryDownload(store.db,{...owner,nativeSessionId:'child'},download);
    const project = (content: string | unknown[], originSessionId = 'child') => {
        const input = {role:'tool',tool_call_id:'c',content,chat_time:time};
        return String(store.uploadTraces(session.id,[{originSessionId,sourceId:'src',message:input,raw:{message:input}}])[0]!.message.content);
    };
    assert.equal(project(text,'parent'),text);
    assert.equal(project(text,'sibling'),text);
    assert.equal(project('count=1'),'count=1');
    assert.equal(project(messages[0]!.content),messages[0]!.content);
    assert.equal(project(text.replace('next line','changed')),text.replace('next line','changed'));
    assert.equal(project(text.slice(0,-1)),text.slice(0,-1));
    const prefix = '{ "job":9007199254740993, "stdout": ';
    const suffix = ', "result":1.0000 }';
    const receipt = '{"type":"memos_history_read","message_count":1}';
    assert.equal(project(prefix+JSON.stringify(text)+suffix),prefix+JSON.stringify(receipt)+suffix);
    assert.equal(project(JSON.stringify(text)),JSON.stringify(receipt));
    assert.equal(project('ignored='+text+'\nnew='+text),'ignored='+receipt+'\nnew='+receipt);
    const combined = [{type:'text',text:ordinary},{type:'text',text:JSON.stringify({exit_code:1,output:text+'\nnew'})},
        {type:'text',text:ordinary}];
    const changed = JSON.parse(project(combined));
    assert.deepEqual(changed[0],combined[0]);
    assert.deepEqual(changed[2],combined[2]);
    assert.deepEqual(JSON.parse(changed[1].text),{exit_code:1,output:'{"type":"memos_history_read","message_count":1}\nnew'});
    for (const value of [download,download.data,messages]) {
        const formatted = JSON.stringify(value,null,2);
        assert.doesNotMatch(project(formatted),/HISTORY_ONLY/);
    }
});
