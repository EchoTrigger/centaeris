import OpenAI from 'openai';
import { Stream } from 'openai/core/streaming';
import { z } from 'zod';
import type { RunInput, Turn, Usage } from './protocol.js';

type Chunk = OpenAI.Chat.Completions.ChatCompletionChunk;

export type ErrorFrame = { id?: string; usage?: unknown; error?: { usage?: unknown } };

export class ProviderFailure extends Error {
  constructor(readonly frame: ErrorFrame) {
    super('Provider stream failed');
  }
}

// Observe the SDK's parsed SSE frames before Agents can reject or normalize
// an invalid output. Even a malformed terminal response may report usage.
class ObservedStream<Item> extends Stream<Item> {
  static override fromSSEResponse<T>(...args: Parameters<typeof Stream.fromSSEResponse>) {
    // The default error conversion drops counters next to the error object.
    const stream = Stream.fromSSEResponse<{ event: string | null; data: T }>(
      args[0], args[1], args[2], true, 'events',
    );
    const observe = args[2] instanceof ObservedOpenAIClient ? args[2].observe : undefined;
    return new Stream<T>(async function* () {
      for await (const { event, data: chunk } of stream) {
        const frame = chunk as ErrorFrame;
        if (event === 'error' || frame.error != null) throw new ProviderFailure(frame);
        const choices = (chunk as Chunk).choices;
        if (choices?.length === 1 && choices[0].index === undefined) choices[0].index = 0;
        observe?.(chunk);
        yield chunk;
      }
    }, stream.controller);
  }
}

export class ObservedOpenAIClient extends OpenAI {
  observe?: (frame: unknown) => void;

  protected override async prepareOptions(options: Parameters<OpenAI['buildRequest']>[0]) {
    await super.prepareOptions(options);
    options.__streamClass = ObservedStream;
  }
}

const count = z.int().nonnegative().nullish();
const counts = z.object({
  prompt_tokens: count,
  completion_tokens: count,
  total_tokens: count,
  prompt_cache_hit_tokens: count,
  prompt_cache_miss_tokens: count,
  cache_creation_input_tokens: count,
  reasoning_tokens: count,
  prompt_tokens_details: z.object({ cached_tokens: count }).nullish(),
  completion_tokens_details: z.object({ reasoning_tokens: count }).nullish(),
});

const nativeCounts = z.object({
  input_tokens: count, output_tokens: count, total_tokens: count,
  cache_creation_input_tokens: count, cache_read_input_tokens: count,
  input_tokens_details: z.object({ cached_tokens: count }).nullish(),
  output_tokens_details: z.object({ reasoning_tokens: count }).nullish(),
});

function usage(raw: unknown) {
  const { prompt_tokens_details, completion_tokens_details, ...fields } = counts.parse(raw);
  fields.prompt_cache_hit_tokens ??= prompt_tokens_details?.cached_tokens;
  fields.reasoning_tokens ??= completion_tokens_details?.reasoning_tokens;
  const result: Record<string, number> = {};
  for (const [name, value] of Object.entries(fields)) {
    if (value != null) result[name] = value;
  }
  return result;
}

const callId = z.string().regex(/^[\p{L}\p{M}\p{N}\p{P}\p{S} ]+$/u)
  .refine(id => id.trim().length > 0 && Buffer.byteLength(id) <= 192);

// Runner may execute several calls concurrently. Reject the entire batch
// before publishing the first intent, including on a recovered turn.
export function validateTurn(turn: Turn, schemas: ReadonlyMap<string, z.ZodType>) {
  if (!turn.id || typeof turn.id !== 'string') throw Error('Invalid response ID');
  const ids = new Set<string>();
  let text = '';
  for (const item of turn.output) {
    if (item.type === 'reasoning') continue;
    if (item.type === 'message' && item.role === 'assistant' && item.status === 'completed') {
      for (const part of item.content) {
        if (part.type !== 'output_text' || typeof part.text !== 'string') throw Error('Invalid text');
        text += part.text;
      }
    } else if (item.type === 'function_call' &&
        !item.namespace && (!item.status || item.status === 'completed') &&
        callId.safeParse(item.callId).success && !ids.has(item.callId)) {
      ids.add(item.callId);
      const schema = schemas.get(item.name);
      if (!schema) throw Error('Unknown tool');
      schema.parse(JSON.parse(item.arguments));
    } else throw Error('Invalid output');
  }
  if (!text.trim() && !ids.size) throw Error('Empty response');
  return text;
}

// Keep reading a malformed tool batch for the provider's final usage. Never
// expose a response_done to Runner until every call in the batch is valid.
export class CompletionObserver {
  usage: Usage = null;
  truncated = false;
  private id?: string;
  private finish?: string;
  private invalid = false;
  private calls = new Map<number, string>();
  private names = new Map<number, string>();

  private native: z.infer<typeof nativeCounts> = {};
  reasoning = '';

  constructor(private api: RunInput['api']) {}

  observeUsage(raw: unknown) {
    if (raw == null) return;
    if (this.api === 'anthropic-messages') {
      // Messages deltas report cumulative counts. A null or omitted component
      // leaves the earlier snapshot intact, while an explicit zero replaces it.
      const delta = nativeCounts.parse(raw);
      for (const key of ['input_tokens', 'output_tokens', 'cache_read_input_tokens',
        'cache_creation_input_tokens', 'total_tokens'] as const) {
        if (delta[key] != null) this.native[key] = delta[key];
      }
      const { input_tokens: input, output_tokens: output, cache_read_input_tokens: hit,
        cache_creation_input_tokens: write, total_tokens: total } = this.native;
      const prompt = input == null ? null : input + (write ?? 0) + (hit ?? 0);
      this.usage = usage({
        prompt_tokens: prompt, completion_tokens: output, total_tokens: total,
        prompt_cache_hit_tokens: hit, cache_creation_input_tokens: write,
        prompt_cache_miss_tokens: input != null && (hit != null || write != null) ? input + (write ?? 0) : null,
      });
      return;
    }
    if (this.api === 'openai-responses') {
      const fields = nativeCounts.parse(raw);
      raw = {
        prompt_tokens: fields.input_tokens, completion_tokens: fields.output_tokens,
        total_tokens: fields.total_tokens, prompt_tokens_details: fields.input_tokens_details,
        completion_tokens_details: fields.output_tokens_details,
      };
    }
    const incoming = usage(raw);
    if (this.usage && Object.entries(incoming).some(([field, n]) =>
        this.usage?.[field] != null && this.usage[field] !== n)) {
      this.usage = null;
      throw Error('Conflicting usage');
    }
    this.usage = { ...this.usage, ...incoming };
  }

  observeFailure(frame: ErrorFrame) {
    if (frame.id != null && (typeof frame.id !== 'string' || !frame.id || (this.id && frame.id !== this.id))) return;
    this.observeUsage(frame.usage);
    this.observeUsage(frame.error?.usage);
  }

  observe(chunk: Chunk): void {
    if (chunk.id != null) {
      if (typeof chunk.id !== 'string' || !chunk.id || (this.id && this.id !== chunk.id)) {
        this.invalid = true;
        return;
      }
      this.id = chunk.id;
    }
    this.observeUsage(chunk.usage);
    if (chunk.choices?.length === 0 && chunk.usage != null) return;
    if (this.finish != null || chunk.choices?.length !== 1 || chunk.choices[0].index !== 0) {
      this.invalid = true;
      return;
    }
    const { delta, finish_reason } = chunk.choices[0];
    this.finish = finish_reason ?? undefined;
    if (finish_reason === 'length') this.truncated = true;
    if ('reasoning_content' in delta && typeof delta.reasoning_content === 'string') {
      this.reasoning += delta.reasoning_content;
    }
    if (delta.role != null && delta.role !== 'assistant') this.invalid = true;
    if (delta.content != null && typeof delta.content !== 'string') this.invalid = true;
    const seen = new Set<number>();
    for (const call of delta.tool_calls ?? []) {
      // Some relays coalesce several argument fragments for the same call
      // into one delta. Only the SDK assembles them. A repeated declaration
      // is still ambiguous, even when both declarations use the same ID.
      const continuation = call.id == null && call.type == null && call.function?.name == null
        && typeof call.function?.arguments === 'string';
      if (!Number.isSafeInteger(call.index) || call.index < 0 || (seen.has(call.index) && !continuation)
          || (call.type != null && call.type !== 'function')) this.invalid = true;
      const name = call.function?.name;
      if (name) {
        if (this.names.has(call.index) && this.names.get(call.index) !== name) this.invalid = true;
        this.names.set(call.index, name);
      }
      seen.add(call.index);
      if (call.id != null) {
        if (!callId.safeParse(call.id).success) this.invalid = true;
        if (this.calls.has(call.index) && this.calls.get(call.index) !== call.id) this.invalid = true;
        this.calls.set(call.index, call.id);
      }
    }
  }

  validateChat(turn: Turn) {
    const calls = turn.output.filter(i => i.type === 'function_call');
    if (this.invalid || this.finish !== (calls.length ? 'tool_calls' : 'stop')
        || this.calls.size !== calls.length
        || calls.some((call, index) => this.calls.get(index) !== call.callId || this.names.get(index) !== call.name)) {
      throw Error('Invalid completion');
    }
    if (calls.length && this.reasoning) {
      turn.providerData = { reasoningContent: this.reasoning };
    }
  }
}
