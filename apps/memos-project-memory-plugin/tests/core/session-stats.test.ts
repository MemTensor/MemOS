import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { Store } from '../helpers/configured-service.ts';
import type { Session } from '../../src/storage/store.ts';

type Row = Record<string, unknown>;
const minimum = (values: unknown[]) => values.filter((value): value is string => typeof value === 'string' && !!value).sort()[0];
const maximum = (values: unknown[]) => values.filter((value): value is string => typeof value === 'string' && !!value).sort().at(-1);

// Keep the old list calculation as a result oracle, independent of the new aggregates.
function priorSessions(store: Store): Row[] {
    const sources = new Map<string, Row>();
    for (const source of store.rows('SELECT * FROM codex_source_meta')) {
        const prior = sources.get(String(source.nativeSessionId));
        sources.set(String(source.nativeSessionId), prior ? { ...prior,
            sourceKind: prior.sourceKind === source.sourceKind ? prior.sourceKind : 'unknown',
            startedAt: minimum([prior.startedAt, source.startedAt]),
        } : source);
    }
    return store.rows(`SELECT s.*,
        (SELECT count(DISTINCT coalesce(t.conversationId,'trace:' || t.id)) FROM traces t WHERE t.sessionId=s.id
            AND coalesce(json_extract(t.raw,'$.type'),'') NOT IN ('memos-bind-operation','memos-skill-read')) AS turnCount,
        max(s.createdAt,COALESCE((SELECT max(t.createdAt) FROM traces t WHERE t.sessionId=s.id),s.createdAt)) AS updatedAt
        FROM sessions s`).filter(session => session.agentType !== 'codex-cli' || sources.get(String(session.nativeSessionId))?.sourceKind === 'user')
        .map((session): Row => {
            const projectId = store.row('SELECT projectId FROM tasks WHERE id=?', String(session.taskId))?.projectId ?? null;
            if (session.agentType !== 'codex-cli') return { ...session, projectId };
            const source = sources.get(String(session.nativeSessionId))!;
            const rounds = store.codex.rounds(String(session.id));
            return { ...session, projectId, sourceKind: source.sourceKind,
                sourceStartedAt: minimum([source.startedAt, ...rounds.map(round => round.startedAt)]),
                lastActivityAt: maximum(rounds.flatMap(round => [round.completedAt, round.startedAt])), turnCount: rounds.length };
        }).sort((left, right) => String(left.sourceStartedAt ?? left.createdAt).localeCompare(String(right.sourceStartedAt ?? right.createdAt)) || String(left.id).localeCompare(String(right.id)));
}

function fixture(t: TestContext) {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const project = store.bindProject('Mixed', '/session-stats', 'space', 'http://fixture', 'pi');
    const sessions = new Map<string, Session>();
    const add = (nativeSessionId: string, agentType = 'codex-cli', kind = 'user', startedAt: string | null = null) => {
        let session = store.registerSession({ agentType, nativeSessionId, cwd: '/session-stats' });
        store.db.prepare('UPDATE sessions SET createdAt=? WHERE id=?').run('2026-01-01T00:00:00.000Z', session.id);
        session = store.session(session.id)!;
        sessions.set(nativeSessionId, session);
        if (agentType === 'codex-cli') store.db.prepare('INSERT INTO codex_source_meta VALUES(?,?,?,?,?,?,?,?)')
            .run(`/sources/${nativeSessionId}`, nativeSessionId, session.cwd, null, null, kind, startedAt, '[]');
        return session;
    };
    const trace = (session: Session, key: string, conversationId: string | null, type = 'message', role = 'user') => {
        const result = store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
            .run(session.id, conversationId, key, JSON.stringify({ type }), JSON.stringify({ role, content: key }), '2026-02-01T00:00:00.000Z');
        return Number(result.lastInsertRowid);
    };
    const round = (session: Session, key: string, startedAt: string | null, completedAt: string | null, content = 'task') => {
        const conversationId = String(store.startTurn(session.id, key, false).id);
        store.db.prepare('INSERT INTO codex_rounds VALUES(?,?,?,?,?,?,?,?,?,?,?)')
            .run(conversationId, session.id, key, startedAt, completedAt, 'completed', 'complete', key, 1, null, '[]');
        if (content !== 'empty') {
            const sourceId = `${session.nativeSessionId}-${key}`;
            const traceId = trace(session, sourceId, conversationId, content === 'control' ? 'memos-skill-read' : 'message', content === 'control' ? 'system' : 'user');
            store.db.prepare('INSERT INTO codex_event_meta VALUES(?,?,?,?,?,?,?)').run(sourceId, traceId, session.nativeSessionId, key, key, 1, null);
            if (content !== 'retired') store.db.prepare('INSERT INTO codex_event_sources VALUES(?,?,?)').run(`/sources/${session.nativeSessionId}`, sourceId, key);
        }
        return conversationId;
    };
    const normal = add('normal', 'pi');
    trace(normal, 'question', 'generic-turn'); trace(normal, 'answer', 'generic-turn');
    trace(normal, 'unattributed-1', null); trace(normal, 'unattributed-2', null);
    trace(normal, 'bind', null, 'memos-bind-operation', 'system');
    trace(normal, 'skill', null, 'memos-skill-read', 'system');
    store.db.prepare("UPDATE traces SET createdAt='2027-01-01T00:00:00.000Z' WHERE sourceId='skill'").run();
    const user = add('user', 'codex-cli', 'user', '2025-02-01T00:00:00+08:00');
    round(user, 'first', '2025-01-01T00:00:00Z', '2025-01-02T00:00:00Z');
    round(user, 'second', '', '2025-03-01T00:00:00+08:00');
    round(user, 'control', '2000-01-01', '2099-01-01', 'control');
    round(user, 'deleted', '2000-01-01', '2099-01-01', 'empty');
    round(user, 'retired', '2000-01-01', '2099-01-01', 'retired');
    store.db.prepare('INSERT INTO codex_source_meta VALUES(?,?,?,?,?,?,?,?)')
        .run('/sources/mirror', 'user', user.cwd, null, null, 'user', '2024-01-01T00:00:00Z', '[]');
    add('empty', 'codex-cli', 'user', '2023-01-01T00:00:00Z');
    round(add('null-times'), 'null-times', null, null);
    add('empty-other', 'deepseek-harness');
    const controls = add('controls', 'pi'); trace(controls, 'controls-only', null, 'memos-skill-read', 'system');
    add('child', 'codex-cli', 'subagent'); add('unknown', 'codex-cli', 'unknown');
    const conflict = add('conflict');
    store.db.prepare('INSERT INTO codex_source_meta VALUES(?,?,?,?,?,?,?,?)')
        .run('/sources/conflict-copy', conflict.nativeSessionId, conflict.cwd, null, null, 'subagent', null, '[]');
    const unmapped = add('no-metadata');
    store.db.prepare('DELETE FROM codex_source_meta WHERE nativeSessionId=?').run(unmapped.nativeSessionId);
    // An unassigned task must not inherit the working directory's project.
    store.db.prepare('UPDATE tasks SET projectId=NULL WHERE id=?').run(controls.taskId);
    return { store, sessions, project, prior: () => priorSessions(store) };
}

test('session list statistics preserve mixed-agent visibility, clocks, round eligibility and project ordering', t => {
    const { store, sessions, prior } = fixture(t);
    const expected = prior();
    assert.deepEqual(store.orderedSessions(), expected);
    assert.deepEqual(expected.map(session => session.nativeSessionId).sort(), ['controls', 'empty', 'empty-other', 'normal', 'null-times', 'user']);
    const normal = expected.find(session => session.nativeSessionId === 'normal')!;
    assert.equal(normal.turnCount, 3);
    assert.equal(normal.updatedAt, '2027-01-01T00:00:00.000Z', 'control records still contribute to collection activity');
    const user = expected.find(session => session.nativeSessionId === 'user')!;
    assert.equal(user.turnCount, 2);
    assert.equal(user.sourceStartedAt, '2024-01-01T00:00:00Z');
    assert.equal(user.lastActivityAt, '2025-03-01T00:00:00+08:00');
    assert.equal(expected.find(session => session.nativeSessionId === 'null-times')!.lastActivityAt, undefined);
    assert.equal(expected.find(session => session.nativeSessionId === 'controls')!.projectId, null);
    const retired = store.row('SELECT traceId FROM codex_event_meta WHERE nativeTurnId=?', 'first')!;
    store.db.prepare('DELETE FROM codex_event_sources WHERE sourceId IN (SELECT sourceId FROM codex_event_meta WHERE traceId=?)').run(Number(retired.traceId));
    assert.deepEqual(store.orderedSessions(), prior(), 'removing the last live source removes the round from list statistics');
    const userSession = sessions.get('user')!;
    const { updatedAt: _updatedAt, ...detailSession } = prior().find(session => session.id === userSession.id)!;
    assert.deepEqual(store.codex.decorateSessions([userSession as unknown as Row]), [detailSession]);
});

test('session statistics retain projects after unbinding and discard deleted or expired round bodies', t => {
    const { store, project, prior } = fixture(t);
    store.unbind(project.scopeId, 'space');
    assert.deepEqual(store.orderedSessions(), prior());
    assert.equal(store.orderedSessions().find(session => session.nativeSessionId === 'user')!.projectId, project.id);
    const removed = store.rows("SELECT traceId FROM codex_event_meta WHERE nativeTurnId IN ('first','second')").map(row => Number(row.traceId));
    const ids = JSON.stringify(removed);
    store.db.prepare('DELETE FROM codex_event_sources WHERE sourceId IN (SELECT sourceId FROM codex_event_meta WHERE traceId IN (SELECT value FROM json_each(?)))').run(ids);
    store.db.prepare('DELETE FROM codex_event_meta WHERE traceId IN (SELECT value FROM json_each(?))').run(ids);
    store.db.prepare('DELETE FROM traces WHERE id IN (SELECT value FROM json_each(?))').run(ids);
    assert.deepEqual(store.orderedSessions(), prior());
    const user = store.orderedSessions().find(session => session.nativeSessionId === 'user')!;
    assert.equal(user.turnCount, 0);
    assert.equal(user.sourceStartedAt, '2024-01-01T00:00:00Z');
    assert.equal(user.lastActivityAt, undefined);
});

test('session lists do not load ordered round details or query projects once per session', t => {
    const { store, prior } = fixture(t);
    const expected = prior();
    t.mock.method(store.codex, 'rounds', () => { throw new Error('list requested full ordered round detail'); });
    const row = store.row.bind(store);
    t.mock.method(store, 'row', (sql: string, ...params: (string | number | null)[]) => {
        assert.doesNotMatch(sql, /SELECT projectId FROM tasks WHERE id=/, 'list performed per-session project lookup');
        return row(sql, ...params);
    });
    assert.deepEqual(store.orderedSessions(), expected);
});
