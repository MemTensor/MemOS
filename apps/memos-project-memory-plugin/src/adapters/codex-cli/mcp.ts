// Existing installations may retain this entry path when USE_MCP is false.
// It delegates to the same eight-tool server and contains no CLI dispatcher.
import { serveMcp } from '../../mcp/server.ts';
if (import.meta.main) await serveMcp();
