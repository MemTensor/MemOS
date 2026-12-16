import { isCliCommand } from '../../cli/personal.ts';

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
