import OpenAI from 'openai';
import { Stream } from 'openai/core/streaming';
import { z } from 'zod';
import { countArgs, type Usage } from './protocol.js';

type Chunk = OpenAI.Chat.Completions.ChatCompletionChunk;

type ErrorFrame = { id?: string; usage?: unknown; error?: { usage?: unknown } };

export class ProviderFailure extends Error {
  constructor(readonly frame: ErrorFrame) {
    super('Provider stream failed');
  }
}

// Agents selects index 0 before yielding its raw model event. Normalize a
// single implicit choice in the OpenAI stream, before the converter sees it.
class SingleChoiceStream<Item> extends Stream<Item> {
  static override fromSSEResponse<T>(...args: Parameters<typeof Stream.fromSSEResponse>) {
    // The default error conversion drops counters next to the error object.
    const stream = Stream.fromSSEResponse<{ event: string | null; data: T }>(
      args[0], args[1], args[2], true, 'events',
    );
    return new Stream<T>(async function* () {
      for await (const { event, data: chunk } of stream) {
        const frame = chunk as ErrorFrame;
        if (event === 'error' || frame.error != null) throw new ProviderFailure(frame);
        const choices = (chunk as Chunk).choices;
        if (choices?.length === 1 && choices[0].index === undefined) choices[0].index = 0;
        yield chunk;
      }
    }, stream.controller);
  }
}

export class ChatClient extends OpenAI {
  protected override async prepareOptions(options: Parameters<OpenAI['buildRequest']>[0]) {
    await super.prepareOptions(options);
    options.__streamClass = SingleChoiceStream;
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

function usage(raw: unknown): Usage {
  if (raw == null) return null;
  const { prompt_tokens_details, completion_tokens_details, ...fields } = counts.parse(raw);
  fields.prompt_cache_hit_tokens ??= prompt_tokens_details?.cached_tokens;
  fields.reasoning_tokens ??= completion_tokens_details?.reasoning_tokens;
  const result: Record<string, number> = {};
  for (const [name, value] of Object.entries(fields)) {
    if (value != null) result[name] = value;
  }
  return result;
}

// Keep reading a malformed tool batch for the provider's final usage. Never
// expose a response_done to Runner until every call in the batch is valid.
export class Completion {
  usage: Usage = null;
  private id?: string;
  private finish?: string;
  private invalid = false;
  private calls = new Map<number, string>();
  private hasText = false;

  observeUsage(raw: unknown) {
    const incoming = usage(raw);
    if (!incoming) return;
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
    if (delta.role != null && delta.role !== 'assistant') this.invalid = true;
    if (delta.content != null && typeof delta.content !== 'string') this.invalid = true;
    if (delta.content?.trim()) this.hasText = true;
    const seen = new Set<number>();
    for (const call of delta.tool_calls ?? []) {
      if (!Number.isSafeInteger(call.index) || call.index < 0 || seen.has(call.index)
          || (call.type != null && call.type !== 'function')
          || (call.function?.name && call.function.name !== 'count_words')) this.invalid = true;
      seen.add(call.index);
      if (call.id != null) {
        if (typeof call.id !== 'string' || !call.id.trim() || Buffer.byteLength(call.id) > 192
            || /[^\p{L}\p{M}\p{N}\p{P}\p{S} ]/u.test(call.id)) this.invalid = true;
        if (this.calls.has(call.index) && this.calls.get(call.index) !== call.id) this.invalid = true;
        this.calls.set(call.index, call.id);
      }
    }
  }

  validate(calls: { callId: string; name: string; arguments: string }[], tools: boolean) {
    if (this.invalid || this.finish !== (calls.length ? 'tool_calls' : 'stop')
        || this.calls.size !== calls.length || new Set(this.calls.values()).size !== calls.length
        || (calls.length ? !tools : !this.hasText)) throw Error('Invalid completion');
    for (const [index, call] of calls.entries()) {
      if (this.calls.get(index) !== call.callId || call.name !== 'count_words') throw Error('Invalid call');
      const { text } = countArgs.parse(JSON.parse(call.arguments));
      if (/[\0\p{Cs}]/u.test(text)) throw Error('Invalid tool input');
    }
  }
}
