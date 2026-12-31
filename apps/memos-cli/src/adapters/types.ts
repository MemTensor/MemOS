import type { ErrorDetail } from '../cloud/errors.ts';
export type EventKind = 'session-start' | 'turn-start' | 'trace-available' | 'turn-end' | 'session-end';
export interface Message { role: string; content: string | unknown[]; chat_time?: string; role_id?: string; role_name?: string; tool_calls?: unknown[]; [key: string]: unknown }
export interface TraceInput { receivedAt?: string | null; sourceId: string; raw: unknown; message?: Message; nativeTurnId?: string }
export interface AgentEvent { agentType: string; nativeSessionId: string; cwd: string; event: EventKind; userInput?: string; deadlineAt?: number; title?: string; titleRevision?: number; nativeTurnId?: string; turnKey?: string; parentNativeSessionId?: string; records?: TraceInput[]; raw?: unknown }
export type RetrievalStatus = 'FOUND' | 'EMPTY' | 'INVALID_QUERY' | 'CONTEXT_MISSING' | 'UNAVAILABLE';
export interface EventResult { captured?: boolean; recallAllowed?: boolean; sessionId: string; conversationId: string | null; context: string; overview: string; overviewDelivered?: boolean; retrieval?: { status: RetrievalStatus; content: string; error?: ErrorDetail }; retrievalMissing?: boolean }
export interface AdapterProfile { id: string; agentId: string; name: string; kind: 'hook' | 'extension' | 'native-skill'; command: string; versions: string[]; minimumVersion?: string; configPath?: string; skillPath: string; retention: 'history' | 'request-view'; limitations?: string[] }
