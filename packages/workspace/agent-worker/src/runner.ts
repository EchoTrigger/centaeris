import { createHash } from 'node:crypto';
import { setTimeout as sleep } from 'node:timers/promises';
import {
  Agent, assistant, type Model, OpenAIChatCompletionsModel, OpenAIResponsesModel, protocol, Runner,
  setTracingDisabled, tool, user,
} from '@openai/agents';
import type OpenAI from 'openai';
import { z } from 'zod';
import { openaiClient, thinkingOptions } from './clients.js';
import { messages } from './messages.js';
import { Responses } from './responses.js';
import { Completion, ProviderFailure, validateTurn } from './completion.js';
import { countArgs, FrameTooLarge, type Exchange, type RunInput, type Status, type Turn } from './protocol.js';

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
  type: z.literal('error').optional(),
  request_id: z.string().optional(),
});

function connectionRefused(error: unknown) {
  const reason = error instanceof TypeError && error.cause;
  return !!reason && typeof reason === 'object' && 'code' in reason &&
    (reason.code === 'ECONNREFUSED' || reason.code === 'ENOTFOUND');
}

class Attempt {
  private pending = false;
  readonly completion: Completion;

  constructor(private input: RunInput, private exchange: Exchange, private signal: AbortSignal) {
    this.completion = new Completion(input.api);
  }

  async settle(status: Status, response?: Turn) {
    if (!this.pending) return;
    this.pending = false;
    try {
      await this.exchange({ op: 'settle', status, error: errors[status], usage: this.completion.usage, response });
    } catch (error) {
      // Only a local frame rejection proves no bytes were sent. The finally
      // block can then settle an error with usage but without the response.
      if (error instanceof FrameTooLarge && response) this.pending = true;
      throw error;
    }
  }

  async send(url: string, init: RequestInit | undefined, reasoning: Map<string, string>): Promise<Response> {
    const input = this.input;
    const base = input.baseUrl.replace(/\/$/, '');
    const endpoint = input.api === 'anthropic-messages' ? base.replace(/\/v1$/, '') + '/v1/messages'
      : base + (input.api === 'openai-responses' ? '/responses' : '/chat/completions');
    if (this.pending || init?.method !== 'POST' || typeof init.body !== 'string' || url !== endpoint) {
      throw Error('Unexpected request');
    }
    const payload = JSON.parse(init.body);
    if (payload.model !== input.model || !payload.stream) throw Error('Unexpected model');
    if (reasoning.size) {
      for (const message of payload.messages) {
        const content = reasoning.get(message.tool_calls?.[0]?.id);
        if (content) message.reasoning_content = content;
      }
    }
    const body = reasoning.size ? JSON.stringify(payload) : init.body;
    const fingerprint = createHash('sha256').update(body).digest('hex');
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
      if (input.api === 'anthropic-messages') headers.set('x-api-key', apiKey);
      else headers.set('authorization', 'Bearer ' + apiKey);
      let response;
      try {
        response = await fetch(url, { ...init, body, headers, signal, redirect: 'error' });
      } catch (error) {
        if (connectionRefused(error) && !signal.aborted) {
          await this.settle('not_sent');
          if (!round) continue;
        }
        throw error;
      }
      if (response.ok) return response;
      const rejection = await response.json();
      this.completion.observeUsage(rejection?.usage);
      this.completion.observeUsage(rejection?.error?.usage);
      if (response.status === 429 && unmetered.safeParse(rejection).success) {
        await this.settle('unmetered_rejection');
        if (!round && !response.headers.has('retry-after')) continue;
      }
      throw Error('Model request failed');
    }
  }
}

function provider(input: RunInput, exchange: Exchange, signal: AbortSignal): Model {
  let turn = 0;
  // Reuse the SDK client within this run. Every turn still needs its own
  // reservation, credential and usage observer, including tool continuations.
  let active: Attempt | undefined;
  const route = {
    ...input, apiKey: 'pending',
    fetch: (url: Parameters<typeof fetch>[0], init?: RequestInit) => {
      if (!active) throw Error('Missing model turn');
      return active.send(String(url), init, reasoning);
    },
  };
  const client = input.api === 'anthropic-messages' ? undefined : openaiClient(route);
  const model = !client ? undefined : input.api === 'openai-responses'
    ? new OpenAIResponsesModel(client, input.model) : new OpenAIChatCompletionsModel(client, input.model);
  const reasoning = new Map<string, string>();
  function remember(response: Turn) {
    const first = response.output.find(i => i.type === 'function_call');
    const content = response.providerData?.reasoningContent;
    if (input.api === 'openai-completions' && first && content) reasoning.set(first.callId, content);
  }

  return {
    async getResponse() { throw Error('Streaming required'); },
    async *getStreamedResponse(request) {
      signal.throwIfAborted();
      const replay = input.replay[turn++];
      if (replay) {
        const response = protocol.StreamEventResponseCompleted.shape.response.parse(replay.response);
        validateTurn(response, input.tools);
        remember(response);
        yield { type: 'response_done', response };
        return;
      }

      if (active) throw Error('Overlapping model turns');
      const attempt = active = new Attempt(input, exchange, signal);
      const responses = input.api === 'openai-responses' ? new Responses() : undefined;
      if (client) {
        client.observe = responses
          ? frame => responses.observe(frame as OpenAI.Responses.ResponseStreamEvent, attempt.completion)
          : frame => attempt.completion.observe(frame as OpenAI.Chat.Completions.ChatCompletionChunk);
      }
      const stream = model ? model.getStreamedResponse(request) : messages(route, request, attempt.completion);
      let response: Turn | undefined;
      let text = '';
      let sent = 0;
      let nextFlush = 0;
      let oversized = false;
      async function flush() {
        if (oversized || sent === text.length) return;
        try {
          await exchange({ op: 'text', text: text.slice(sent) });
        } catch (error) {
          if (!(error instanceof FrameTooLarge)) throw error;
          // Drain the stream for final counters, without publishing more text.
          oversized = true;
          return;
        }
        sent = text.length;
        nextFlush = performance.now() + 100;
      }
      try {
        for await (const event of stream) {
          if (event.type === 'output_text_delta') {
            text += event.delta;
            if (performance.now() >= nextFlush) await flush();
          } else if (event.type === 'response_done') {
            if (response) throw Error('Multiple responses');
            // Drop request metadata (instructions, tools, etc.) from the replay.
            response = { id: event.response.id, output: event.response.output, usage: event.response.usage };
            continue;
          }
          signal.throwIfAborted();
          yield event;
        }
        if (!response || responses && !responses.complete) throw Error('Missing response');
        if (input.api === 'openai-completions') attempt.completion.validateChat(response);
        const final = validateTurn(response, input.tools);
        if (!final.startsWith(text)) throw Error('Inconsistent output');
        text = final;
        await flush();
        if (oversized) throw new FrameTooLarge();
        signal.throwIfAborted();
        await attempt.settle('success', response);
        signal.throwIfAborted();
        remember(response);
        yield { type: 'response_done', response };
      } catch (error) {
        if (error instanceof ProviderFailure) attempt.completion.observeFailure(error.frame);
        throw error;
      } finally {
        active = undefined;
        if (client) client.observe = undefined;
        await attempt.settle(signal.aborted ? 'cancelled' : 'error');
      }
    },
  };
}

// The tool schema and runner configuration are constant. The model, signal
// and pipe reply channel belong to a single run, even for identical call IDs.
type Context = { exchange: Exchange; signal: AbortSignal };
const runner = new Runner({ tracingDisabled: true, traceIncludeSensitiveData: false });
const countWords = tool<typeof countArgs, Context>({
  name: 'count_words', description: 'Count whitespace-delimited words in text.',
  parameters: countArgs, errorFunction: null,
  async execute(args, ctx, details) {
    if (!ctx || !details?.toolCall) throw Error('Missing call');
    const { signal, exchange } = ctx.context;
    signal.throwIfAborted();
    const intent = { name: 'count_words' as const, arguments: args, callId: details.toolCall.callId };
    const prior = await exchange({ op: 'beginTool', ...intent });
    signal.throwIfAborted();
    if (prior.result !== undefined) return prior.result;
    const result = String(args.text.match(/\S+/gu)?.length ?? 0);
    await exchange({ op: 'tool', ...intent, result });
    return result;
  },
});

export async function execute(input: RunInput, exchange: Exchange, signal: AbortSignal) {
  const agent = new Agent<Context>({
    name: 'Workspace', instructions: input.instructions, model: provider(input, exchange, signal),
    tools: input.tools ? [countWords] : [],
    modelSettings: {
      maxTokens: input.maxOutputTokens, store: false, retry: { maxRetries: 0 },
      providerData: {
        ...thinkingOptions(input.api, input.thinkingMode),
        ...(input.api === 'openai-responses' && { include: ['reasoning.encrypted_content'] }),
      },
    },
  });
  const messages = input.messages.map(m => m.role === 'assistant' ? assistant(m.content)
    : !m.images?.length ? user(m.content) : user([
      { type: 'input_text', text: m.content },
      ...m.images.map(image => ({ type: 'input_image' as const, image })),
    ]));
  const stream = await runner.run(agent, messages, {
    stream: true, signal, maxTurns: 8, context: { exchange, signal },
  });
  const results = await Promise.allSettled([
    (async () => { for await (const _ of stream) { /* drain SDK events */ } })(),
    stream.completed,
  ]);
  signal.throwIfAborted();
  for (const result of results) if (result.status === 'rejected') throw result.reason;
  if (!stream.finalOutput) throw Error('Incomplete response');
}
