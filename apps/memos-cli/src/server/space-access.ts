import { object } from '../adapters/_shared/transcript.ts';
import { accountSpaceList, type PersonalResult } from '../cloud/personal.ts';
import { connectionError } from '../config/config.ts';
import type { Store } from '../storage/store.ts';

const ttl = 5 * 60_000;
const viewerListTtl = 60_000;
const unavailable = (message: string): PersonalResult => ({ ok: false, status: 'UNAVAILABLE', data: null, error: { message } });

// /list/space is an account-wide operation with no page selector. Never infer
// removal from a malformed, filtered, or truncated response.
export function completeSpaceList(data: unknown, denied = new Map<string, string>()) {
    const list = accountSpaceList(data);
    if (!list) return;
    const envelope = object(data);
    const payload = object(envelope.data);
    if (envelope.code !== 0) return;
    for (const part of [envelope, payload, object(envelope.pagination), object(payload.pagination)]) {
        for (const key of ['total', 'total_count', 'totalCount'])
            if (part[key] !== undefined && part[key] !== list.length) return;
        for (const key of ['has_more','hasMore','has_next','hasNext','nextPage','next','next_page','next_cursor','nextCursor','partial','truncated'])
            if (part[key]) return;
        if (part.complete === false || part.success === false) return;
        for (const key of ['page','current','pages','total_pages','totalPages'])
            if (part[key] !== undefined && part[key] !== 1 && !(key === 'pages' && !list.length && part[key] === 0)) return;
    }
    const spaces = new Map<string, string>();
    for (const item of list) {
        const { space_id: id, space_name: name, access_status: status } = object(item);
        if (typeof id !== 'string' || !id.trim() || id.trim() !== id || spaces.has(id) || denied.has(id)) return;
        if (status !== undefined && status !== 'denied' && status !== 'accessible' && status !== 'allowed') return;
        (status === 'denied' ? denied : spaces).set(id, typeof name === 'string' ? name.trim() : '');
    }
    return spaces;
}

export class SpaceAccess {
    private readonly store: Store;
    private readonly fetch: () => Promise<PersonalResult>;
    private readonly changed: (scopes: Set<string>) => void;
    private pending?: Promise<PersonalResult>;
    private generation = 0;
    private checked = 0;
    private viewerList?: Map<string, string>;
    private connection = '';
    private stopped = false;
    private readonly receipts = new Set<string>();
    private createdDuringRead?: Set<string>;
    private readonly revokedAt = new Map<string, number>();
    private resetRevision = 0;
    revision = 0;

    constructor(store: Store, fetch: () => Promise<PersonalResult>, changed: (scopes: Set<string>) => void) {
        this.store = store;
        this.fetch = fetch;
        this.changed = changed;
    }
    reset() {
        this.store.suspendedSpaces.clear();
        this.revokedAt.clear();
        this.receipts.clear();
        this.createdDuringRead = undefined;
        this.generation++;
        this.checked = 0;
        this.viewerList = undefined;
        this.pending = undefined;
        this.resetRevision = ++this.revision;
    }
    get checkedAt() { return this.checked || null; }
    get inFlight() { return this.pending; }
    close() { this.stopped = true; this.reset(); }
    // Business requests join existing checks. Only lifecycle and manual actions start them.
    async settle() {
        const generation = this.generation;
        while (this.pending && generation === this.generation) await this.pending;
        return !this.stopped && generation === this.generation;
    }
    blocked(id: string) {
        return this.store.suspendedSpaces.has(id) || this.denied(id);
    }
    invalidated(revision: number, ids: string[]) {
        if (revision < this.resetRevision || revision > this.revision) return true;
        if (!ids.length) return revision !== this.revision;
        return ids.some(id => this.blocked(id) || (this.revokedAt.get(id) ?? 0) > revision);
    }
    private invalidate(ids: Set<string>, scopes: Set<string>) {
        if (ids.size) {
            this.revision++;
            for (const id of ids) this.revokedAt.set(id, this.revision);
        }
        if (scopes.size) this.changed(scopes);
    }
    private suspend(connection: string, confirmed?: Map<string, string>) {
        if (!confirmed && this.fresh()) return;
        const ids = new Set<string>(), scopes = new Set<string>();
        // A failed storage transaction may also affect an unbound Space open in Viewer.
        for (const row of this.store.rows(`SELECT objectId,spaceId FROM bindings WHERE connectionId=? AND spaceId IS NOT NULL
            UNION ALL SELECT NULL,spaceId FROM space_names WHERE connectionId=? AND accessStatus='accessible'`, connection, connection)) {
            const id = String(row.spaceId);
            if (confirmed?.has(id) || this.createdDuringRead?.has(id) || (!confirmed && this.allowed(id))) continue;
            if (!this.store.suspendedSpaces.has(id)) ids.add(id);
            this.store.suspendedSpaces.add(id);
            if (row.objectId) scopes.add(String(row.objectId));
        }
        this.invalidate(ids, scopes);
    }
    private fresh() {
        const elapsed = Date.now() - this.checked;
        return this.connection === this.store.connectionId() && this.checked > 0 && elapsed >= 0 && elapsed < ttl;
    }
    // This projection preserves account order. Reading it never renews the access check.
    recentViewerSpaces() {
        if (!this.viewerList || this.pending || this.store.suspendedSpaces.size || !this.fresh()
            || Date.now() - this.checked >= viewerListTtl) return;
        return Array.from(this.viewerList, ([space_id, space_name]) => ({ space_id, space_name }));
    }
    currentSpaces() {
        if (!this.checked || this.connection !== this.store.connectionId()) return;
        return this.store.rows(`SELECT spaceId AS space_id,name AS space_name FROM space_names
            WHERE connectionId=? AND accessStatus='accessible' AND NOT space_suspended(spaceId)`, this.connection);
    }
    private status(id: string) {
        return this.store.row('SELECT accessStatus,checkedAt FROM space_names WHERE connectionId=? AND spaceId=?',this.store.connectionId(), id);
    }
    denied(id: string) { return this.status(id)?.accessStatus === 'denied'; }
    containsDeniedSpace(data: Record<string, unknown>, rows: unknown[]) {
        const ids = new Set([data.space_id, ...rows.map(row => object(row).space_id)]);
        for (const id of ids) if (typeof id === 'string' && this.blocked(id)) return true;
        return false;
    }
    allowed(id: string) {
        if (this.stopped || this.store.suspendedSpaces.has(id) || (!this.fresh() && !this.receipts.has(id))) return false;
        const row = this.status(id);
        const age = Date.now() - Number(row?.checkedAt);
        return row?.accessStatus === 'accessible' && age >= 0 && age < ttl;
    }
    async check() {
        if (this.stopped || connectionError(this.store.config!.value)) return false;
        if (!this.pending && this.fresh() && !this.store.suspendedSpaces.size) return true;
        const result = await this.refresh();
        return result.ok && !this.stopped && this.fresh();
    }
    async require(id: string) {
        if (!id) throw new Error('Space ID must not be empty');
        if (!this.pending && this.allowed(id)) return;
        if (!await this.check()) throw new Error('Space access could not be verified. Refresh the account Space list.');
        if (!this.allowed(id)) throw new Error('Space is not accessible with the current cloud connection');
    }
    // A creation receipt authorizes only that Space. An older list must not
    // detach it or extend the lifetime of the other entries.
    created(id: string, name: string) {
        this.store.db.prepare(`INSERT INTO space_names(connectionId,spaceId,name,accessStatus,checkedAt)
            VALUES(?,?,?,'accessible',?) ON CONFLICT(connectionId,spaceId) DO UPDATE SET
            name=excluded.name,accessStatus='accessible',checkedAt=excluded.checkedAt,deniedAt=NULL,lastErrorCode=NULL`)
            .run(this.store.connectionId(), id, name, Date.now());
        this.store.suspendedSpaces.delete(id);
        this.viewerList?.set(id, name);
        this.receipts.add(id);
        this.createdDuringRead?.add(id);
    }
    refresh(stillCurrent?: () => Promise<boolean>): Promise<PersonalResult> {
        if (this.stopped) return Promise.resolve(unavailable('Service stopped'));
        if (this.pending) return this.pending;
        this.viewerList = undefined;
        const generation = this.generation, connection = this.store.connectionId();
        // Only creations completed after the start of this read can be missing
        // from an otherwise valid snapshot. Protect them without skipping other revocations.
        const newer = new Set<string>();
        this.createdDuringRead = newer;
        const request = Promise.resolve().then(async () => {
            if (generation !== this.generation) return unavailable('Space authorization changed');
            const result = await this.fetch().catch(() => unavailable('Space access check failed'));
            if (generation !== this.generation) return unavailable('Space authorization changed');
            if (stillCurrent && !await stillCurrent()) return unavailable('The originating user turn ended');
            if (generation !== this.generation || connection !== this.store.connectionId())
                return unavailable('Space authorization changed during the request');
            const denied = new Map<string, string>();
            const list = result.ok && completeSpaceList(result.data, denied);
            if (!list) {
                this.suspend(connection);
                return result.ok ? unavailable('Incomplete cloud Space list; bindings were preserved') : result;
            }
            const now = Date.now();
            let scopes;
            try { scopes = this.reconcile(connection, list, now, newer, denied); }
            catch {
                this.checked = 0;
                this.receipts.clear();
                this.suspend(connection, list);
                const message = 'Space authorization update rolled back; bindings were preserved';
                this.store.diagnostic(message);
                return { ...unavailable(message), data: result.data };
            }
            this.receipts.clear();
            this.checked = now;
            this.connection = connection;
            // A concurrent creation can be newer than this snapshot. Recheck rather
            // than treating an incomplete inventory as a cacheable account result.
            if (!newer.size) this.viewerList = list;
            const resumed = this.store.suspendedSpaces.size > 0;
            this.store.suspendedSpaces.clear();
            this.invalidate(scopes.revoked, scopes.affected);
            if (resumed && !scopes.revoked.size) this.revision++;
            if (resumed && !scopes.affected.size) this.changed(new Set());
            return result;
        }).catch(() => unavailable('Space access check failed')).finally(() => {
            if (this.pending === request) { this.pending = undefined; this.createdDuringRead = undefined; }
        });
        this.pending = request;
        return request;
    }
    private reconcile(connection: string, list: Map<string, string>, now: number, newer: Set<string>, denied: Map<string, string>) {
        const store = this.store, db = store.db, affected = new Set<string>();
        const revoked = new Set<string>();
        db.exec('SAVEPOINT sync_space_access');
        try {
            store.cacheSpaceNames(new Map([...list].filter(([, name]) => name)));
            const allow = db.prepare(`INSERT INTO space_names(connectionId,spaceId,name,accessStatus,checkedAt)
                VALUES(?,?,?,'accessible',?) ON CONFLICT(connectionId,spaceId) DO UPDATE SET
                accessStatus='accessible',checkedAt=excluded.checkedAt,deniedAt=NULL,lastErrorCode=NULL`);
            for (const [id, name] of list) allow.run(connection, id, name, now);
            const missing = (id: string) => !list.has(id) && !newer.has(id);
            const removed = new Map(denied);
            for (const row of store.rows('SELECT spaceId,name,accessStatus FROM space_names WHERE connectionId=?', connection)) {
                const id = String(row.spaceId);
                if (!missing(id)) continue;
                if (row.accessStatus !== 'denied') revoked.add(id);
                removed.set(id, String(row.name));
            }
            for (const row of store.rows(`SELECT objectId,spaceId,pendingSpaceId,name FROM bindings
                WHERE connectionId=? AND (spaceId IS NOT NULL OR pendingSpaceId IS NOT NULL)`, connection)) {
                const id = String(row.spaceId ?? row.pendingSpaceId), scope = String(row.objectId);
                if (!missing(id)) continue;
                if (!removed.has(id)) removed.set(id, String(row.name));
                if (row.spaceId === null) {
                    db.prepare("UPDATE bindings SET pendingSpaceId=NULL,name='',status='unbound' WHERE objectId=? AND spaceId IS NULL AND pendingSpaceId=?")
                        .run(scope, id);
                } else {
                    const remaining = store.unbind(scope, id);
                    if (!remaining.spaceIds.length) store.revokeSessions(scope, connection);
                    store.diagnostic(`Space access revoked; removed binding ${scope} / ${id}`);
                }
                revoked.add(id);
                affected.add(scope);
            }
            const deny = db.prepare(`INSERT INTO space_names(connectionId,spaceId,name,accessStatus,checkedAt,deniedAt,lastErrorCode)
                VALUES(?,?,?,'denied',?,?,?) ON CONFLICT(connectionId,spaceId) DO UPDATE SET
                accessStatus='denied',checkedAt=excluded.checkedAt,deniedAt=COALESCE(deniedAt,excluded.deniedAt),lastErrorCode=excluded.lastErrorCode`);
            for (const [id, name] of removed) {
                if (!missing(id)) continue;
                if (denied.has(id) && !this.denied(id)) revoked.add(id);
                deny.run(connection, id, name, now, now, denied.has(id) ? 'ACCESS_DENIED' : 'NOT_IN_ACCOUNT');
            }
            db.exec('RELEASE sync_space_access');
            return { affected, revoked };
        } catch (error) {
            db.exec('ROLLBACK TO sync_space_access; RELEASE sync_space_access');
            throw error;
        }
    }
}
