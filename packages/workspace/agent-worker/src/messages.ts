import Anthropic from '@anthropic-ai/sdk';
import type { ModelRequest, protocol } from '@openai/agents';
import { anthropicClient, thinkingOptions } from './clients.js';
import { ProviderFailure, type CompletionObserver, type ErrorFrame } from './completion.js';
import type { RunInput, Turn } from './protocol.js';

function conversation(input: ModelRequest['input']): Anthropic.MessageParam[] {
  if (typeof input === 'string') return [{ role: 'user', content: input }];
  const result: Anthropic.MessageParam[] = [];
  function append(role: 'user' | 'assistant', part: Anthropic.ContentBlockParam) {
    const last = result.at(-1);
    if (last?.role === role && Array.isArray(last.content)) last.content.push(part);
    else result.push({ role, content: [part] });
  }
  for (const item of input) {
    if (item.type === 'function_call') {
      append('assistant', { type: 'tool_use', name: item.name, id: item.callId, input: JSON.parse(item.arguments) });
    } else if (item.type === 'function_call_result') {
      const content = typeof item.output === 'string' ? item.output
        : !Array.isArray(item.output) && item.output.type === 'text' ? item.output.text : undefined;
      if (content == null) throw Error('Invalid tool result');
      append('user', { type: 'tool_result', tool_use_id: item.callId, content });
    } else if (item.type === 'reasoning' && item.providerData?.thinkingBlock) {
      append('assistant', item.providerData.thinkingBlock);
    } else if ('role' in item && (item.role === 'user' || item.role === 'assistant')) {
      if (typeof item.content === 'string') append(item.role, { type: 'text', text: item.content });
      else for (const part of item.content) {
        if (part.type === 'input_text' || part.type === 'output_text') {
          if (part.text) append(item.role, { type: 'text', text: part.text });
        } else if (part.type === 'input_image' && typeof part.image === 'string') {
          const [prefix, data] = part.image.split(',');
          const media_type = prefix.slice(5, -7) as Anthropic.Base64ImageSource['media_type'];
          append('user', { type: 'image', source: { type: 'base64', media_type, data } });
        } else throw Error('Unsupported message part');
      }
    } else throw Error('Unsupported history');
  }
  return result;
}

// Keep the native, signed thinking blocks on the assistant turn. Messages
// requires those exact blocks to accompany the tool results on continuation.
function outputOf(message: Anthropic.Message, args: Map<number, string>): Turn['output'] {
  const output: Turn['output'] = [];
  for (const [index, block] of message.content.entries()) {
    switch (block.type) {
      case 'thinking':
      case 'redacted_thinking':
        output.push({ type: 'reasoning', content: [], providerData: { thinkingBlock: block } });
        break;
      case 'text': {
        const last = output.at(-1);
        const part = { type: 'output_text' as const, text: block.text };
        if (last?.type === 'message' && last.role === 'assistant') last.content.push(part);
        else output.push({ type: 'message', role: 'assistant', status: 'completed', content: [part] });
        break;
      }
      case 'tool_use':
        // The SDK tolerates partial JSON during streaming. Verify the original
        // argument bytes as a complete document before releasing any call.
        output.push({ type: 'function_call', callId: block.id, name: block.name,
          arguments: args.get(index) || JSON.stringify(block.input), status: 'completed' });
        break;
      default: throw Error('Unsupported output block');
    }
  }
  const calls = output.some(item => item.type === 'function_call');
  if (calls ? message.stop_reason !== 'tool_use'
      : message.stop_reason !== 'end_turn' && message.stop_reason !== 'stop_sequence') {
    throw Error('Invalid stop reason');
  }
  return output;
}

export async function* messages(
  route: RunInput & Parameters<typeof anthropicClient>[0],
  request: ModelRequest,
  completion: CompletionObserver,
): AsyncGenerator<protocol.StreamEvent> {
  const client = anthropicClient(route);
  const tools = request.tools.map(tool => {
    if (tool.type !== 'function') throw Error('Unsupported tool');
    return { name: tool.name, description: tool.description, input_schema: { ...tool.parameters, required: tool.parameters.required.map(String) } };
  });
  const stream = client.messages.stream({
    model: route.model, max_tokens: request.modelSettings.maxTokens ?? route.maxOutputTokens,
    messages: conversation(request.input), system: request.systemInstructions || undefined,
    tools: tools.length ? tools : undefined,
    ...thinkingOptions(route.api, route.thinkingMode),
  }, { signal: request.signal });

  let started = false, open = false, finished = false, stopped = false;
  let index = -1;
  const args = new Map<number, string>();
  try {
    for await (const event of stream) {
      if (stopped || (!started && event.type !== 'message_start')) throw Error('Unexpected message');
      if (event.type === 'message_start') {
        const { role, id, usage } = event.message;
        if (started || role !== 'assistant' || !id || typeof id !== 'string') throw Error('Invalid message');
        started = true;
        // message_start output is provisional. Only carry the known input
        // components forward until a final or failed report supplies output.
        if (usage) {
          const { input_tokens, cache_read_input_tokens, cache_creation_input_tokens } = usage;
          completion.observeUsage({ input_tokens, cache_read_input_tokens, cache_creation_input_tokens });
        }
        yield { type: 'response_started' };
      } else if (event.type === 'message_delta') {
        completion.observeUsage(event.usage);
        if (event.delta.stop_reason === 'max_tokens') completion.truncated = true;
        if (open || finished) throw Error('Invalid final delta');
        finished = event.delta.stop_reason != null;
      } else if (event.type === 'message_stop') {
        if (!finished) throw Error('Missing final delta');
        stopped = true;
      } else if (event.type === 'content_block_start') {
        if (open || finished || event.index !== ++index) throw Error('Invalid block start');
        open = true;
      } else if (event.type === 'content_block_stop') {
        if (!open || event.index !== index) throw Error('Invalid block end');
        open = false;
      } else if (event.type === 'content_block_delta') {
        if (!open || event.index !== index) throw Error('Invalid block delta');
        if (event.delta.type === 'text_delta') yield { type: 'output_text_delta', delta: event.delta.text };
        if (event.delta.type === 'input_json_delta') {
          args.set(index, (args.get(index) ?? '') + event.delta.partial_json);
        }
      } else throw Error('Unexpected event');
    }
    if (!stopped) throw Error('Incomplete message');
    const message = await stream.finalMessage();
    yield {
      type: 'response_done',
      response: {
        id: message.id, output: outputOf(message, args),
        usage: {
          inputTokens: completion.usage?.prompt_tokens ?? 0,
          outputTokens: completion.usage?.completion_tokens ?? 0,
          totalTokens: completion.usage?.total_tokens ?? 0,
        },
      },
    };
  } catch (error) {
    stream.abort();
    if (error instanceof Anthropic.APIError && error.error) throw new ProviderFailure(error.error as ErrorFrame);
    throw error;
  }
}
