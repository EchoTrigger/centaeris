import { randomUUID } from 'node:crypto';
import { createInterface } from 'node:readline';
import Anthropic from '@anthropic-ai/sdk';
import OpenAI from 'openai';
import { mcp, mcpRequest } from './mcp.js';
import { runInput } from './protocol.js';
import { z } from 'zod';
import { anthropicClient, openaiClient, thinkingOptions } from './clients.js';

const base = z.object({
  api: runInput.shape.api,
  baseUrl: z.string().url(),
  apiKey: z.string().min(1),
  timeout: z.int().positive(),
});
const generation = base.extend({
  headers: z.record(z.string(), z.string()),
  model: runInput.shape.model,
  maxOutputTokens: runInput.shape.maxOutputTokens,
});
const request = z.discriminatedUnion('operation', [
  mcpRequest,
  base.omit({ api: true }).extend({
    operation: z.literal('rerank'), issuedAtMs: z.int().positive(),
    body: z.string().min(1).refine(value => Buffer.byteLength(value) <= 96 * 1024),
  }).strict(),
  base.extend({ operation: z.literal('discover'), cursor: z.string().nullable() }).strict(),
  generation.extend({ operation: z.literal('diagnostic') }).strict(),
  generation.extend({
    operation: z.literal('title'), instructions: z.string(), prompt: z.string(), thinkingMode: z.string(),
  }).strict(),
]);
type Request = z.infer<typeof request>;
const id = z.string().min(1).max(512).refine(value => value.trim() === value && !/\p{Cc}/u.test(value));
const limit = z.int().min(0).max(2147483647).nullish();
const model = z.object({
  id, name: id.nullish(), display_name: id.nullish(),
  context_window: limit, context_length: limit, max_output_tokens: limit, max_tokens: limit,
  object: z.string().nullish(), type: z.string().nullish(), lifecycle: z.string().nullish(),
  input_modalities: z.array(z.string()).nullish(), output_modalities: z.array(z.string()).nullish(),
  capabilities: z.object({ completion_chat: z.boolean().optional() }).nullish(),
});
const nonChat = new Set(['embedding', 'embeddings', 'rerank', 'reranker', 'systemone', 'image', 'audio', 'moderation']);
const page = z.object({
  data: z.array(model).max(10000),
  has_more: z.boolean().optional(),
  last_id: id.nullish(),
  error: z.null().optional(),
});

function candidates(data: z.infer<typeof model>[], api: z.infer<typeof base>['api']) {
  return data.filter(item => !(
    item.lifecycle === 'retired' || item.capabilities?.completion_chat === false ||
    nonChat.has(item.object ?? '') || nonChat.has(item.type ?? '') ||
    item.input_modalities?.includes('text') === false || item.output_modalities?.includes('text') === false ||
    /^(text-embedding-|text-moderation-|omni-moderation-|whisper-|tts-|gpt-image-|dall-e-)/.test(item.id)
  )).map(item => ({
    modelName: item.id, displayName: item.display_name ?? item.name ?? undefined,
    contextTokens: item.context_window || item.context_length || undefined,
    maxOutputTokens: (api === 'anthropic-messages' && item.max_tokens) || item.max_output_tokens || undefined,
  }));
}

async function readBody(response: Response, limit: number) {
  const reader = response.body?.getReader();
  if (!reader) return null;
  const chunks: Uint8Array[] = [];
  let bytes = 0;
  for (;;) {
    const part = await reader.read();
    if (part.done) break;
    bytes += part.value.byteLength;
    if (bytes > limit) {
      await reader.cancel();
      return null;
    }
    chunks.push(part.value);
  }
  return Buffer.concat(chunks);
}

async function readPage(response: Response) {
  const body = await readBody(response, 16 * 1024 * 1024);
  return body && JSON.parse(body.toString('utf8'));
}

async function discover(input: Extract<Request, { operation: 'discover' }>) {
  // Never follow provider-supplied URLs with a saved credential.
  const response = await (input.api === 'anthropic-messages'
    ? anthropicClient(input).models.list(input.cursor ? { after_id: input.cursor } : {})
    : openaiClient(input).models.list(input.cursor ? { query: { after: input.cursor } } : {})
  ).asResponse();
  const parsed = page.safeParse(await readPage(response).catch(() => null));
  if (!parsed.success) return { error: 'model_discovery_invalid_response' };
  const { data, has_more, last_id } = parsed.data;
  if (has_more && !data.length) return { error: 'model_discovery_invalid_response' };
  return { models: candidates(data, input.api), cursor: has_more ? last_id ?? data.at(-1)!.id : null };
}

async function statusOnly(response: Response) {
  await response.body?.cancel();
  return { status: response.status };
}

async function rerank(input: Extract<Request, { operation: 'rerank' }>) {
  const endpoint = new URL(input.baseUrl);
  const age = Date.now() - input.issuedAtMs;
  if (endpoint.protocol !== 'https:' || endpoint.username || endpoint.password || endpoint.search ||
      endpoint.hash || age < 0 || age > 200 || input.timeout > 8000) {
    return { error: 'provider_request_rejected' };
  }
  const response = await fetch(endpoint, {
    method: 'POST', redirect: 'error', body: input.body, signal: AbortSignal.timeout(input.timeout),
    headers: {
      Authorization: 'Bearer ' + input.apiKey, 'Content-Type': 'application/json',
      'Accept-Encoding': 'identity', 'X-Request-Id': randomUUID(),
    },
  });
  if (response.status !== 200 || !response.body ||
      (response.headers.get('content-encoding') ?? 'identity').toLowerCase() !== 'identity') {
    await response.body?.cancel();
    return { error: 'provider_unavailable' };
  }
  // Keep the raw JSON intact. Django rejects duplicate keys and checks every
  // answer against the exact candidate set before it applies any score.
  const bytes = await readBody(response, 32 * 1024);
  if (!bytes) return { error: 'provider_unavailable' };
  return { body: new TextDecoder('utf-8', { fatal: true }).decode(bytes) };
}

async function dispatchBackgroundRequest(input: Request) {
  if (input.operation === 'mcp') return mcp(input, async () => {
    // A server may spend seconds initializing. Ask the supervisor to recheck
    // authority just before a write, after validating the live directory.
    process.stdout.write('dispatch\n');
    if ((await lines.next()).value !== 'authorized') throw Error('MCP dispatch denied');
  });
  if (input.operation === 'rerank') return rerank(input);
  if (input.operation === 'discover') return discover(input);
  const { api, model, maxOutputTokens } = input;
  const diagnostic = input.operation === 'diagnostic';
  const instructions = diagnostic ? undefined : input.instructions;
  const prompt = diagnostic ? 'Reply OK.' : input.prompt;
  const options = thinkingOptions(api, diagnostic ? undefined : input.thinkingMode);
  const incomplete = { error: 'title_incomplete' };
  if (api === 'anthropic-messages') {
    const resource = anthropicClient(input).messages;
    const body = { model, max_tokens: maxOutputTokens, system: instructions,
      messages: [{ role: 'user' as const, content: prompt }], ...options };
    if (diagnostic) return statusOnly(await resource.create({ ...body, stream: true }).asResponse());
    const result = await resource.create(body);
    return result.stop_reason === 'end_turn'
      ? { title: result.content.flatMap(block => block.type === 'text' ? [block.text] : []).join('') }
      : incomplete;
  }
  const client = openaiClient(input);
  if (api === 'openai-responses') {
    const body = { model, instructions, input: prompt, max_output_tokens: maxOutputTokens, store: false, ...options };
    if (diagnostic) return statusOnly(await client.responses.create({ ...body, stream: true }).asResponse());
    const result = await client.responses.create(body);
    return result.status === 'completed' && result.output_text ? { title: result.output_text } : incomplete;
  }
  const tokenLimitField = new URL(client.baseURL).origin === 'https://api.openai.com'
    ? 'max_completion_tokens' : 'max_tokens';
  const body = { model, [tokenLimitField]: maxOutputTokens, messages: [
    ...(instructions ? [{ role: 'system' as const, content: instructions }] : []),
    { role: 'user' as const, content: prompt },
  ], ...options };
  if (diagnostic) return statusOnly(await client.chat.completions.create({ ...body, stream: true }).asResponse());
  const result = await client.chat.completions.create(body);
  const choice = result.choices[0];
  return choice?.finish_reason === 'stop' ? { title: choice.message.content } : incomplete;
}

async function reply(line: string) {
  const input = request.safeParse(JSON.parse(line));
  if (!input.success) return { error: 'provider_request_rejected' };
  try {
    return await dispatchBackgroundRequest(input.data);
  } catch (cause) {
    const status = cause instanceof OpenAI.APIError || cause instanceof Anthropic.APIError ? cause.status : undefined;
    const denied = status === 401 || status === 403;
    if (input.data.operation === 'discover') {
      if (denied) return { error: 'model_discovery_unauthorized' };
      if (status === 404 || status === 405) return { error: 'model_discovery_unsupported' };
      return { error: 'model_discovery_unavailable' };
    }
    if (denied) return { error: 'provider_authentication_failed', status };
    if (status === 429) return { error: 'provider_rate_limited', status };
    if (status === 408 || cause instanceof OpenAI.APIConnectionTimeoutError ||
        cause instanceof Anthropic.APIConnectionTimeoutError || (cause instanceof DOMException && cause.name === 'TimeoutError')) {
      return { error: 'provider_timeout', status };
    }
    return { error: status && status < 500 ? 'provider_request_rejected' : 'provider_unavailable', status };
  }
}

// Let the caller recheck mutable authority after cold-start SDK imports.
process.stdout.write('ready\n');
const lines = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
for await (const line of lines) {
  const result = await reply(line).catch(() => ({ error: 'provider_request_rejected' }));
  process.stdout.write(JSON.stringify(result) + '\n');
}