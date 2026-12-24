import type { RetrievalStatus } from '../types.ts';

export function retrievalNotice(status?: RetrievalStatus): string {
 if (status === 'UNAVAILABLE') return 'Memory retrieval is temporarily unavailable.';
 if (status === 'CONTEXT_MISSING') return 'Memory retrieval context is unavailable.';
 return '';
}

/** Static plugin instructions, kept separate from returned memory and delivery receipts. */
export const guidanceStart = '<memos-usage-guidance>';
export const memoryGuidance = `${guidanceStart}
MemOS usage guidance

Use your judgment to proactively consult and record useful information
throughout the task, including experience from similar projects,
explicit user preferences, confirmed project progress, important
decisions, and validated solutions.

Use \`memos search\` whenever relevant records could help understand
context, resolve uncertainty, avoid repeated exploration, or guide
a decision. Memories may conflict. Check relevance and freshness.
Avoid redundant searches when sufficient relevant information is
already available.

Use \`memos add\` whenever you identify information worth retaining
for future work. Save concise, useful records with applicable
conditions and necessary supporting evidence. Distinguish confirmed
facts from assumptions, and avoid unverified claims, duplicate
material, and sensitive credentials.

Run each \`memos\` CLI command as a standalone shell command without chaining, pipes, redirection, variable expansion or command substitution.

Before invoking either command, read and follow the \`memos-memory\`
Skill for arguments, current identity, and result handling.
If already loaded, follow it without rereading.
</memos-usage-guidance>`;

export function withMemoryGuidance(...content: string[]): string {
 return [memoryGuidance,...content.filter(Boolean)].join('\n\n');
}
