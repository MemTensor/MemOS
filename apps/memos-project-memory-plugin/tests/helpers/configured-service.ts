import { mkdirSync, writeFileSync, mkdtempSync, rmSync, existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService as Service } from '../../src/server/service.ts';
import { Store as Storage } from '../../src/storage/store.ts';
import { profiles } from '../../src/adapters/registry.ts';

export function configureAgent(home: string, agentType: string) {
    const profile = profiles.find(profile => profile.agentId === agentType);
    if (!profile) throw new Error('Unknown fixture Agent: ' + agentType);
    const directory = join(home, '.memos-project-memory/adapters');
    mkdirSync(directory, { recursive: true });
    const path = join(directory, profile.id + '.json');
    if (existsSync(path)) {
        const current = JSON.parse(readFileSync(path, 'utf8'));
        if (Object.keys(current).length && current.installed !== false) return;
    }
    writeFileSync(join(directory, profile.id + '.json'), JSON.stringify({ installed: true, installedAt: new Date().toISOString() }));
}

/** Bound-business fixtures represent an Agent whose MemOS installation already exists. */
function configureBoundAgents(store: Storage, home: string) {
    const bind = store.bindProject.bind(store);
    store.bindProject = (...args: Parameters<Storage['bindProject']>) => {
        if (args[4]) configureAgent(home, args[4]);
        return bind(...args);
    };
}

export class PluginService extends Service {
    constructor(dataDir: string, options: ConstructorParameters<typeof Service>[1] = {}) {
        const home = options.home ?? join(dataDir, 'fixture-agent-home');
        super(dataDir, { ...options, home });
        configureBoundAgents(this.store, home);
    }
}

export class Store extends Storage {
    private temporaryHome?: string;
    constructor(...args: ConstructorParameters<typeof Storage>) {
        const [path, config, suppliedHome] = args;
        const temporaryHome = !suppliedHome && (typeof path !== 'string' || path === ':memory:') ? mkdtempSync(join(tmpdir(), 'pm-store-agent-fixture-')) : undefined;
        const home = suppliedHome ?? temporaryHome ?? join(dirname(path as string), 'fixture-agent-home');
        super(path, config, home);
        configureBoundAgents(this, home);
        this.temporaryHome = temporaryHome;
    }
    override close() {
        super.close();
        if (this.temporaryHome) rmSync(this.temporaryHome, { recursive: true, force: true });
    }
}

// Supply a complete account snapshot independently of the project's memory API.
export function accountSpaces(service: Service, ...ids: string[]) {
    const execute = service.personal.execute.bind(service.personal);
    service.personal.execute = async (command, input) => command === 'space list'
        ? { ok: true, status: 'SUCCESS', data: { code: 0, data: { list: ids.map(space_id => ({ space_id })) } }, error: null }
        : execute(command, input);
}

// Transport and migration fixtures deliberately exercise arbitrary pre-upgrade
// payloads (including isolated tool calls). Seed the old snapshot shape directly.
export function seedLegacyBatch(store: Storage, sessionId: string, key: string, completedAt = new Date().toISOString()) {
    const turn = store.startTurn(sessionId,key,false);
    store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(completedAt,turn.id);
    store['prepareTurnUpload'](store.session(sessionId)!,turn.id);
}

export function reply(key: string, timestamp = new Date().toISOString()) {
    return [{sourceId:key+'-answer',raw:{role:'assistant',content:'answer',timestamp}}];
}
