import { object } from '../_shared/transcript.ts';
import { encoded, mcpName, mcpText, only, shellOutput } from '../_shared/tool-result.ts';

function grokShell(result: Record<string, unknown>): string | undefined {
    const { output, output_for_prompt: prompt, ...metadata } = result;
    if (result.type !== 'Bash' || result.truncated || result.timed_out || result.signal || result.output_file ||
        result.exit_code !== 0 || !Array.isArray(output) || typeof prompt !== 'string') return;
    const frame = object(encoded(prompt));
    if (!only(frame, ['output', 'exitCode']) || frame.exitCode !== result.exit_code || typeof frame.output !== 'string') return;
    const bytes = Buffer.from(frame.output);
    if (bytes.length !== output.length || !output.every((byte, i) => byte === bytes[i])) return;
    return shellOutput(metadata, frame.output) ?? JSON.stringify({ ...metadata, output: frame.output });
}

export function grokToolResult(raw:Record<string,unknown>,name:string,value:unknown) {
    const result=object(value);
    if(name==='run_terminal_command')return grokShell(result);
    if(!mcpName(name)||!only(result,['success']))return;
    const success=object(result.success);
    if(raw.toolOutputKind!=='object'&&success.structuredContent===undefined)return;
    if(Array.isArray(success.content)&&success.content.length===1) {
        const part=object(success.content[0]),nested=object(part.text);
        if(only(part,['text'])&&only(nested,['text'])&&typeof nested.text==='string')
            return mcpText({...success,content:[{type:'text',text:nested.text}]});
    }
    return mcpText(success);
}
