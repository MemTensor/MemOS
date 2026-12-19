import test from 'node:test';
import assert from 'node:assert/strict';
import { parseMcpJson,patchMcpJson } from '../../src/mcp/json-config.ts';

test('MCP JSONC edits retain foreign fields, URLs, comments, trailing commas and allow repeated repair/removal',()=>{
 const variants=['{}','{\n// keep\n"foreign":"https://example/a//b",\n}', '{"mcp":{"other":{"command":"user"},},"flag":true,}', '{"mcp":{"other":{"command":"user"}},"flag":true}', '{"mcp":{"memos":{"command":"old"},"other":7}}', '{"😀":"keep",/* , */"mcp":{"other":true /* , */}}', '{"mcp":{"other":"a,}b",/* , */"memos":0/* , */}}'];
 for(const original of variants){
  const installed=patchMcpJson(original,['mcp','memos'],{command:'new',args:['😀']});
  assert.equal(patchMcpJson(installed,['mcp','memos'],{command:'new',args:['😀']}),installed);
  assert.equal(parseMcpJson(installed).mcp.memos.command,'new');
  const before=parseMcpJson(original);const after=parseMcpJson(installed);
  assert.equal(after.flag,before.flag);assert.equal(after.foreign,before.foreign);
  if(original.includes('// keep'))assert.ok(installed.includes('// keep'));
  const repaired=patchMcpJson(installed,['mcp','memos'],{command:'updated'});assert.equal(parseMcpJson(repaired).mcp.memos.command,'updated');
  const removed=patchMcpJson(repaired,['mcp','memos'],undefined,true);assert.equal(parseMcpJson(removed).mcp.memos,undefined);assert.deepEqual(parseMcpJson(removed).mcp.other,before.mcp?.other);
 }
});
