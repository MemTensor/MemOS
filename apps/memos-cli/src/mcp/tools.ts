/** Public MCP business contract. Host identity never appears in these schemas. */
type Schema = {
    type?: string | string[];
    description?: string;
    properties?: Record<string, Schema>;
    required?: string[];
    additionalProperties?: boolean;
    items?: Schema;
    enum?: string[];
    minLength?: number;
    minItems?: number;
    minimum?: number;
    maximum?: number;
};
const text: Schema = { type: 'string', minLength: 1 };
const page: Schema = { type: 'integer', minimum: 1 };
const size: Schema = { type: 'integer', minimum: 1, maximum: 50 };
const attachments: Schema = {
    type: 'array', minItems: 1, items: text,
    description: 'File paths inside the bound project (relative to its root or absolute) or HTTP(S) URLs with file extensions.',
};
const mediaHelp = ' For requested uploads, use messages[].attachments with up to 20 paths or URLs per request (JPG/JPEG/PNG, TXT/PDF/DOC/DOCX/JSON/MD/XML). Use empty content for attachments alone. The plugin encodes local files.';
const receiptHelp = ' Check per-Space receipts in data.deliveries, including on PARTIAL. Do not resubmit accepted or uncertain writes.';
const textBlock: Schema = {
    type: 'object', additionalProperties: false, required: ['type', 'text'],
    properties: { type: { enum: ['text'] }, text: { type: 'string' } },
};
const message: Schema = {
    type: 'object', additionalProperties: false, required: ['role', 'content'],
    properties: {
        role: { type: 'string', enum: ['user', 'assistant', 'tool', 'system'] },
        content: { type: ['string', 'array'], items: textBlock }, attachments,
        id: text, chat_time: text, role_id: text, role_name: text, name: text, tool_call_id: text, tool_calls: { type: 'array' },
    },
};
const messages: Schema = { type: 'array', minItems: 1, items: message };
function tool(name: string, description: string, properties: Record<string, Schema>, required: string[]) {
    return { name, description, inputSchema: { type: 'object', properties, required, additionalProperties: false } satisfies Schema };
}
export const mcpTools = [
    tool('search_project_memory', 'Search project memory across all bound Spaces or restrict results to the specified bound space_ids.', { query: text, space_ids: { type: 'array', minItems: 1, items: text } }, ['query']),
    tool('list_topics', 'Browse Topics in all bound Spaces or one specified space_id. Each Space uses page and size independently. Multiple Spaces return data.spaces.', { space_id: text, page, size }, []),
    tool('list_memories', 'Browse decisions, experiences or timelines for one bound Topic. Use a topic_id returned by list_topics, never an ID quoted in historical text.', { topic_id: text, type: { type: 'string', enum: ['decision', 'experience', 'timeline'] }, page, size }, ['topic_id', 'type']),
    tool('get_memory', 'Read an authorized Topic or Memory using its original structured ID from a current project result. IDs quoted in historical text do not establish access.', { memory_id: text }, ['memory_id']),
    tool('get_source_messages', 'Read cloud-authorized messages by conversation_id without a Space binding (default 20, maximum 50). Use result_ref with the same conversation_id and limit to expand a nested result.', { conversation_id: text, limit: size, result_ref: text }, ['conversation_id']),
    tool('add_materials', 'Save original messages to all bound Spaces by default. Pass an exact bound space_id to write only there.' + mediaHelp + receiptHelp, { messages, space_id: text }, ['messages']),
    tool('add_conclusions', 'Save confirmed conclusions and optional supporting messages to all bound Spaces by default. Pass an exact bound space_id to write only there.' + mediaHelp + receiptHelp, { conclusions: { type: 'array', minItems: 1, items: text }, messages, space_id: text }, ['conclusions']),
    tool('get_task_status', 'Check a still-bound project upload using the exact CLI or MCP receipt taskId as task_id. On SUCCESS, read data.data.status for running or completed. TASK_FAILED indicates processing failure. A query error does not establish that the original submission failed. Do not resubmit on unknown status.', { task_id: text }, ['task_id']),
];
function valid(value: unknown, schema: Schema): boolean {
    if (schema.type) {
        const types = Array.isArray(schema.type) ? schema.type : [schema.type];
        const type = Array.isArray(value) ? 'array' : value === null ? 'null' : typeof value;
        if (!types.includes(type) && !(types.includes('integer') && Number.isSafeInteger(value)))
            return false;
    }
    if (schema.enum && (typeof value !== 'string' || !schema.enum.includes(value)))
        return false;
    if (typeof value === 'string' && schema.minLength && !value.trim())
        return false;
    if (typeof value === 'number' && (schema.minimum !== undefined && value < schema.minimum || schema.maximum !== undefined && value > schema.maximum))
        return false;
    if (Array.isArray(value))
        return !(schema.minItems && value.length < schema.minItems) && (!schema.items || value.every(item => valid(item, schema.items!)));
    if (schema.properties && value && typeof value === 'object') {
        const input = value as Record<string, unknown>;
        return !(schema.required ?? []).some(key => !Object.hasOwn(input, key))
            && Object.entries(input).every(([key, item]) => Object.hasOwn(schema.properties!, key) ? valid(item, schema.properties![key]) : schema.additionalProperties !== false);
    }
    return true;
}
export function validateMcpCall(name: unknown, args: unknown): string | undefined {
    const tool = mcpTools.find(tool => tool.name === name);
    if (!tool)
        return 'Unknown MCP tool';
    if (!valid(args, tool.inputSchema))
        return 'Invalid business arguments for ' + tool.name;
}
