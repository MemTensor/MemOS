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
    gaps: string[];
}
export interface CodexParserState {
    snapshot: CodexSnapshot;
    ignoredMetricEvents?: number;
    activeTurnId?: string;
    pending: { raw: unknown; ordinal: number }[];
    lineNumber: number;
    historyStartOrdinal?: number;
}
// Re-read sources previously truncated at a Space boundary. Expired IDs stay tombstoned.
export const codexReaderVersion = 6;
export interface CodexReaderState {
    version: typeof codexReaderVersion;
    byteOffset: number;
    fileIdentity: string;
    observedSize: number;
    modifiedAt: number;
    prefixDigest: string;
    prefixLength: number;
    tailDigest: string;
    tailLength: number;
    parser: CodexParserState;
}
