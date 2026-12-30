import { MCPServerStreamableHttp } from '@openai/agents';
import { isDeepStrictEqual } from 'node:util';
import { z } from 'zod';

const serverTool = z.object({
  name: z.string().min(1).max(128),
  description: z.string().min(1),
  inputSchema: z.record(z.string(), z.unknown()),
});

export const mcpRequest = z.strictObject({
  operation: z.literal('mcp'),
  baseUrl: z.url({ protocol: /^https$/ }),
  apiKey: z.string().min(1).optional(),
  timeout: z.int().positive(),
  action: z.discriminatedUnion('kind', [
    z.strictObject({ kind: z.literal('list') }),
    z.strictObject({ kind: z.literal('call'), operationId: z.string().regex(/^[a-f0-9]{64}$/),
      pinned: z.boolean(), name: z.string(), arguments: z.record(z.string(), z.unknown()), directory: z.array(serverTool).max(128) }),
    z.strictObject({ kind: z.literal('lookup'), operationId: z.string().regex(/^[a-f0-9]{64}$/) }),
  ]),
});

// Match definitive JSON-RPC rejections only. A server-side internal error
// or a timeout can arrive after the operation has already been applied.
const rejectedRequest = z.object({
  name: z.literal('ProtocolError'),
  code: z.literal([-32700, -32600, -32601, -32602, -32021, -32022]),
});

async function lookup(server: MCPServerStreamableHttp, operationId: string) {
  const template = 'centaeris://operations/{operationId}';
  const { resourceTemplates } = await server.listResourceTemplates();
  if (!resourceTemplates.some(t => t.uriTemplate === template)) throw Error('No operation resource');
  const uri = template.replace('{operationId}', operationId);
  const { contents } = await server.readResource(uri);
  if (contents.length !== 1 || contents[0].uri !== uri || typeof contents[0].text !== 'string') {
    throw Error('Missing operation');
  }
  return contents[0].text;
}

export async function mcp(input: z.infer<typeof mcpRequest>, authorize: () => Promise<void>) {
  const { action, timeout, apiKey } = input;
  function deliver<T>(payload: T) {
    if (apiKey && JSON.stringify(payload).includes(JSON.stringify(apiKey).slice(1, -1))) {
      throw Error('MCP response contained credentials');
    }
    return payload;
  }
  const url = new URL(input.baseUrl);
  if (url.username || url.password || url.search || url.hash) throw Error('Invalid MCP endpoint');
  let sent = false;
  let denied = false;
  const server = new MCPServerStreamableHttp({
    url: input.baseUrl, timeout, errorFunction: null,
    requestInit: apiKey ? { headers: { Authorization: 'Bearer ' + apiKey } } : undefined,
    async fetch(target: URL | string, init: RequestInit = {}) {
      if (new URL(String(target)).href !== url.href) throw Error('MCP endpoint changed');
      if (init.method === 'POST' && typeof init.body !== 'string') throw Error('Invalid MCP POST');
      const calling = typeof init.body === 'string' && JSON.parse(init.body).method === 'tools/call';
      if (calling) {
        if (sent || action.kind !== 'call') throw Error('MCP dispatch already attempted');
        sent = true;
        await authorize();
      }
      const response = await fetch(target, { ...init, redirect: 'error' });
      // Do not attribute a reconnect or a separate event stream's failure to a prior write.
      if (init.method === 'POST' && (calling || !sent) && (response.status === 401 || response.status === 403)) {
        denied = true;
        await response.body?.cancel();
        throw Error('MCP access denied');
      }
      return response;
    },
  });
  try {
    await server.connect();
    if (action.kind === 'lookup') return deliver({ result: await lookup(server, action.operationId) });
    const tools = z.array(serverTool).max(128).parse(await server.listTools());
    if (action.kind === 'list') return deliver({ tools });
    const live = new Map(tools.map(t => [t.name, t]));
    if (live.size !== tools.length || (action.pinned && live.size !== action.directory.length) ||
        !live.has(action.name) || action.directory.some(t => {
          const current = live.get(t.name);
          return !current || !isDeepStrictEqual(t.inputSchema, current.inputSchema) ||
            t.description.trim().replace(/\s+/g, ' ') !== current.description.trim().replace(/\s+/g, ' ');
        })) throw Error('MCP directory changed');
    const reply = await server.callToolResult(action.name, action.arguments, {
      'centaeris.dev/operationId': action.operationId,
    });
    if (!sent) throw Error('MCP dispatch not authorized');
    if (reply.isError) return { failure: 'failed' };
    const result = reply.structuredContent !== undefined
      ? JSON.stringify(reply.structuredContent)
      : reply.content.filter(c => c.type === 'text').map(c => c.text).join('\n');
    return deliver({ result });
  } catch (error) {
    if (denied) return { failure: 'denied' };
    if (rejectedRequest.safeParse(error).success) return { failure: 'failed' };
    throw error;
  } finally {
    await server.close();
  }
}
