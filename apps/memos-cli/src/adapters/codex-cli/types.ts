import type { ProtocolLevel } from '../_shared/tool-protocol.ts';
import type { Message, TraceInput } from '../types.ts';

export type CodexSourceKind = 'user' | 'subagent' | 'background' | 'unknown';
export type CodexTurnStatus = 'running' | 'completed' | 'interrupted' | 'failed' | 'cancelled';
export interface CodexRecord extends TraceInput {
    message: Message;
    sourceOrdinal: number;
    originSessionId: string;
    agentPath?: string;
    rootTurnId?: string;
}
export interface CodexExpectedChild {
    callId: string;
    agentId?: string;
    agentPath?: string;
    kind: 'spawn' | 'followup';
    status: 'pending' | 'started' | 'failed';
    dispatchedAt?: string;
    sourceOrdinal?: number;
}
export interface CodexTurn {
    nativeTurnId: string;
    rootTurnId: string;
    parentTurnId?: string;
    startedAt?: string;
    completedAt?: string;
    status: CodexTurnStatus;
    records: CodexRecord[];
    expectedChildren: CodexExpectedChild[];
    displays?: { id: string; type: string; ordinal: number; level: Exclude<ProtocolLevel, 'L0'> }[];
    gaps: string[];
    sourceKind?: CodexSourceKind;
}
export interface CodexSnapshot {
    nativeSessionId: string;
    cwd: string;
    parentNativeSessionId?: string;
    agentPath?: string;
    sourceKind: CodexSourceKind;
    startedAt?: string;
    sourcePath: string;
    turns: CodexTurn[];
    rolledBack?: boolean;
    warnings?: string[];
    gaps: string[];
}
export interface CodexParserState {
    snapshot: CodexSnapshot;
    activeTurnId?: string;
    pending: { raw: unknown; ordinal: number }[];
    lineNumber: number;
    historyStartOrdinal?: number;
    expiredPrefix?: string;
    checkedCompactTools?: boolean;
    initialEnvironment?: { developerTurn?: string; current_date?: string; timezone?: string };
}
// This describes the persisted parser format, independently of the plugin release.
export const codexReaderVersion = 17;
export interface CodexReaderState {
    version: typeof codexReaderVersion;
    byteOffset: number;
    fileIdentity: string;
    observedSize: number;
    modifiedAt: number;
    changedAt?: number;
    prefixDigest: string;
    prefixLength: number;
    tailDigest: string;
    tailLength: number;
    parser: CodexParserState;
}
