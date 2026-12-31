import { stat } from 'node:fs/promises';
import { CodexSources } from './codex-source.ts';
import type { SearchRead } from './codex-search-reader.ts';

// Only the parent can dispatch work. No database, configuration or cloud client.
let sources: CodexSources;
let active = 0, lastUpdate = 0;
function progress() {
    const now = performance.now();
    if (now - lastUpdate < 250) return;
    lastUpdate = now;
    process.send?.({ id: active, progress: true });
}

process.once('disconnect', () => process.exit(0));
process.on('message', async (message: { roots: string[] } | { probe: string } | SearchRead) => {
    if ('roots' in message) {
        sources = new CodexSources(message.roots, progress);
        return;
    }
    if ('probe' in message) {
        // Must bypass the serialized identity reads, even when one is stuck.
        const ok = await stat(message.probe).then(() => true, () => false);
        process.send?.({ probe: ok });
        return;
    }
    const { id, session, turn, lookup } = message;
    active = id;
    process.send?.({ id, started: true });
    try {
        const result = lookup === 'directory' ? await sources.sessionDirectory(session)
            : lookup === 'initialization' ? await sources.initializationStart(session, turn)
            : await sources.toolTurn(session, turn!);
        process.send?.({ id, result });
    } catch {
        process.send?.({ id, failed: true });
    }
});
