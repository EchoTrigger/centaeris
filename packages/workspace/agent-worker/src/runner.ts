import { createHash } from 'node:crypto';
import { setTimeout as sleep } from 'node:timers/promises';
import {
  Agent, assistant, type Model, OpenAIChatCompletionsModel, Runner,
  setTracingDisabled, tool, user,
} from '@openai/agents';
import OpenAI from 'openai';
import { z } from 'zod';
import { ChatClient, Completion } from './completion.js';
import { countArgs, type Exchange, type RunInput, type Status } from './protocol.js';

setTracingDisabled(true);

const errors = {
  success: '',
  not_sent: 'provider_unavailable',
  unmetered_rejection: 'rate_limited',
  error: 'provider_response_invalid',
  cancelled: 'cancelled',
} satisfies Record<Status, string>;

// Any output, usage, or unknown envelope makes a retry unsafe.
const unmetered = z.strictObject({
  error: z.strictObject({
    message: z.string().min(1),
    code: z.union([z.string(), z.number()]).nullish(),
    type: z.string().nullish(),
    param: z.string().nullish(),
  }),
});

function connectionRefused(error: unknown) {
  const reason = error instanceof TypeError && error.cause;
  return !!reason && typeof reason === 'object' && 'code' in reason &&
    (reason.code === 'ECONNREFUSED' || reason.code === 'ENOTFOUND');
}

class Attempt {
  private pending = false;
  readonly completion = new Completion();

  constructor(private exchange: Exchange, private signal: AbortSignal) {}

  async settle(status: Status) {
    if (!this.pending) return;
    this.pending = false;
    await this.exchange({ op: 'settle', status, error: errors[status], usage: this.completion.usage });
  }

  async send(input: RunInput, url: string, init?: RequestInit): Promise<Response> {
    if (init?.method !== 'POST' || typeof init.body !== 'string' ||
        url !== input.baseUrl.replace(/\/$/, '') + '/chat/completions' ||
        JSON.parse(init.body).model !== input.model) throw Error('Unexpected request');
    const fingerprint = createHash('sha256').update(init.body).digest('hex');
    const headers = new Headers(init.headers);
    const signal = AbortSignal.any([this.signal, ...(init.signal ? [init.signal] : [])]);
    for (let round = 0; ; round++) {
      if (round) await sleep(250, null, { signal });
      signal.throwIfAborted();
      const { apiKey } = await this.exchange({ op: 'reserve', fingerprint });
      this.pending = true;
      if (!apiKey || signal.aborted) {
        await this.settle('not_sent');
        throw Error('Dispatch stopped');
      }
      headers.set('authorization', 'Bearer ' + apiKey);
      let response;
      try {
        response = await fetch(url, { ...init, headers, signal, redirect: 'error' });
      } catch (error) {
        if (connectionRefused(error) && !signal.aborted) {
          await this.settle('not_sent');
          if (!round) continue;
        }
        throw error;
      }
      if (response.ok) return response;
      const body = await response.json();
      this.completion.observeUsage(body?.usage);
      this.completion.observeUsage(body?.error?.usage);
      if (response.status === 429 && unmetered.safeParse(body).success) {
        await this.settle('unmetered_rejection');
        if (!round && !response.headers.has('retry-after')) continue;
      }
      throw Error('Model request failed');
    }
  }
}

function chat(input: RunInput, exchange: Exchange, signal: AbortSignal): Model {
  return {
    async getResponse() { throw Error('Streaming required'); },
    async *getStreamedResponse(request) {
      const attempt = new Attempt(exchange, signal);
      const client = new ChatClient({
        apiKey: 'pending', baseURL: input.baseUrl, maxRetries: 0, logLevel: 'off',
        fetch: (url, init) => attempt.send(input, String(url), init),
      });
      const model = new OpenAIChatCompletionsModel(client, input.model);
      let buffer = '';
      let nextFlush = 0;
      try {
        for await (const event of model.getStreamedResponse(request)) {
          if (event.type === 'model') {
            attempt.completion.observe(event.event as OpenAI.Chat.Completions.ChatCompletionChunk);
          } else if (event.type === 'output_text_delta') {
            buffer += event.delta;
          } else if (event.type === 'response_done') {
            attempt.completion.validate(event.response.output.filter(i => i.type === 'function_call'), input.tools);
            signal.throwIfAborted();
            await attempt.settle('success');
          }
          if (buffer && (event.type === 'response_done' || performance.now() >= nextFlush)) {
            await exchange({ op: 'text', text: buffer });
            buffer = '';
            nextFlush = performance.now() + 100;
          }
          signal.throwIfAborted();
          yield event;
        }
      } catch (error) {
        if (error instanceof OpenAI.APIError && error.error && 'usage' in error.error) {
          attempt.completion.observeUsage(error.error.usage);
        }
        throw error;
      } finally {
        await attempt.settle(signal.aborted ? 'cancelled' : 'error');
      }
    },
  };
}

export async function execute(input: RunInput, exchange: Exchange, signal: AbortSignal) {
  const countWords = tool({
    name: 'count_words', description: 'Count whitespace-delimited words in text.',
    parameters: countArgs, errorFunction: null,
    async execute(args, _ctx, details) {
      signal.throwIfAborted();
      if (!details?.toolCall) throw Error('Missing call');
      const result = String(args.text.match(/\S+/gu)?.length ?? 0);
      await exchange({ op: 'tool', name: 'count_words', arguments: args, callId: details.toolCall.callId, result });
      return result;
    },
  });
  const agent = new Agent({
    name: 'Workspace', instructions: input.instructions, model: chat(input, exchange, signal),
    tools: input.tools ? [countWords] : [],
    modelSettings: { maxTokens: input.maxOutputTokens, store: false, retry: { maxRetries: 0 } },
  });
  const runner = new Runner({ tracingDisabled: true, traceIncludeSensitiveData: false });
  const messages = input.messages.map(m => m.role === 'user' ? user(m.content) : assistant(m.content));
  const stream = await runner.run(agent, messages, { stream: true, signal, maxTurns: 8 });
  const results = await Promise.allSettled([
    (async () => { for await (const _ of stream) { /* drain SDK events */ } })(),
    stream.completed,
  ]);
  signal.throwIfAborted();
  for (const result of results) if (result.status === 'rejected') throw result.reason;
  if (!stream.finalOutput) throw Error('Incomplete response');
}
