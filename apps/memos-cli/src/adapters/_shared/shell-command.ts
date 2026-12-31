import { realpath } from 'node:fs/promises';
import { packageModule } from '../../runtime/paths.ts';
import { isCliCommand } from '../../cli/personal.ts';

export const missingShellContextMessage = 'Missing execution context. Use a standalone `memos` command.';

/** Parse a single literal command without evaluating any shell syntax. */
export function commandArgs(command:string):string[]|undefined{
 if(!/^[ \t]*memos[ \t]+/.test(command)||/[\r\0]/.test(command))return;
 const words:string[]=[];
 const fragments=/([ \t]+)|'([^']*)'|"((?:[^"\\$`!]|\\["\\$`])*)"|\\(.)|([\p{L}\p{M}\p{N}_.\/,:+@-]+)/guy;
 let word:string|undefined;
 while(fragments.lastIndex<command.length){
  const part=fragments.exec(command);if(!part)return;
  if(part[1]){if(word!==undefined)words.push(word);word=undefined;}
  else word=(word??'')+(part[2]??part[3]?.replace(/\\(["\\$`])/g,'$1')??part[4]??part[5]);
 }
 if(word!==undefined)words.push(word);
 return words[0]==='memos'&&isCliCommand(words.slice(1))?words.slice(1):undefined;
}

export async function literalMemosArgs(command: string) {
  // Workspace Bash often uses the absolute npm link. Verify its destination
  // before parsing the arguments, and preserve the original command verbatim.
  const absolute = /^[ \t]*(\/[\p{L}\p{M}\p{N}_.\/+@-]+\/memos)(?=[ \t])/u.exec(command);
  if (!absolute) return commandArgs(command);
  const path = await realpath(absolute[1]).catch(() => undefined);
  if (!path || path !== await realpath(packageModule('cli/index'))) return;
  return commandArgs('memos' + command.slice(absolute[0].length));
}
