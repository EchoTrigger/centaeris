import { once } from 'node:events';
import { createServer, request } from 'node:http';

export const chat = 'openai-completions';
export const responses = 'openai-responses';
export const messages = 'anthropic-messages';
export const paths = { [chat]: '/v1/chat/completions', [responses]: '/v1/responses', [messages]: '/v1/messages' };
export const native = {
  [chat]: { prompt_tokens: 8, completion_tokens: 2, total_tokens: 12,
    prompt_tokens_details: { cached_tokens: 3 }, completion_tokens_details: { reasoning_tokens: 1 } },
  [responses]: { input_tokens: 8, output_tokens: 2, total_tokens: 12,
    input_tokens_details: { cached_tokens: 3 }, output_tokens_details: { reasoning_tokens: 1 } },
  [messages]: { input_tokens: 4, cache_read_input_tokens: 3, cache_creation_input_tokens: 1, output_tokens: 2 },
};
const ids = ['call_1', 'call_2'];
export function frames(api, tools = false) {
  const usage = native[api];
  const calls = Array.isArray(tools) ? tools : ids.map((id, index) => ({
    id, name: 'count_words', arguments: JSON.stringify({ text: index ? 'two words' : 'one' }),
  }));
  if (api === chat) {
    const chunk = (delta, finish_reason = null, usage) => ({
      id: 'chat', model: 'upstream', object: 'chat.completion.chunk', created: 1,
      choices: [{ index: 0, delta, finish_reason }], usage,
    });
    return [
      chunk({ role: 'assistant', reasoning_content: 'reasoning' }),
      chunk(tools ? { tool_calls: calls.map(({ id, ...fn }, index) => ({ index, type: 'function', id, function: fn })) }
        : { content: 'final' }),
      chunk({}, tools ? 'tool_calls' : 'stop', usage),
    ];
  }
  if (api === responses) {
    const output = tools ? calls.map(({ id, ...fn }) => ({
      id: 'fc_' + id, type: 'function_call', call_id: id, ...fn, status: 'completed',
    })) : [{ id: 'msg', type: 'message', role: 'assistant', status: 'completed',
      content: [{ type: 'output_text', text: 'final', annotations: [] }] }];
    return [
      { type: 'response.created', response: { id: 'resp', status: 'in_progress', output: [] } },
      ...(tools ? output.map((item, output_index) => ({ type: 'response.output_item.done', item, output_index }))
        : [{ type: 'response.output_text.delta', item_id: 'msg', output_index: 0, content_index: 0, delta: 'final' }]),
      { type: 'response.completed', response: { id: 'resp', status: 'completed', output, usage } },
    ];
  }
  const block = (index, content_block, delta) => [
    { type: 'content_block_start', index, content_block },
    { type: 'content_block_delta', index, delta },
    { type: 'content_block_stop', index },
  ];
  return [
    { type: 'message_start', message: { id: 'msg', type: 'message', role: 'assistant', content: [],
      usage: { ...usage, output_tokens: 1 } } },
    ...(tools ? [
      ...block(0, { type: 'thinking', thinking: 'plan', signature: '' }, { type: 'signature_delta', signature: 'sig' }),
      ...calls.flatMap((call, index) => block(index + 1,
        { type: 'tool_use', id: call.id, name: call.name, input: {} },
        { type: 'input_json_delta', partial_json: call.arguments })),
    ] : block(0, { type: 'text', text: '' }, { type: 'text_delta', text: 'final' })),
    { type: 'message_delta', delta: { stop_reason: tools ? 'tool_use' : 'end_turn' }, usage: { output_tokens: 2 } },
    { type: 'message_stop' },
  ];
}

export function sse(res, events, open = false) {
  res.writeHead(200, { 'Content-Type': 'text/event-stream' });
  for (const item of events) {
    if (item.type) res.write('event: ' + item.type + '\n');
    res.write('data: ' + JSON.stringify(item) + '\n\n');
  }
  if (!open) res.end();
}

export async function upstream(handler) {
  const server = createServer(async (req, res) => {
    let raw = '';
    for await (const data of req) raw += data;
    handler(req, res, raw);
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const direct = 'http://127.0.0.1:' + server.address().port;
  let forwarded = 0;
  const proxy = createServer((req, res) => {
    ++forwarded;
    const out = request(direct + req.url.slice('/customer'.length), {
      method: req.method, headers: req.headers,
    }, response => {
      res.writeHead(response.statusCode, response.headers);
      response.pipe(res);
    });
    req.pipe(out);
  });
  proxy.listen(0, '127.0.0.1');
  await once(proxy, 'listening');
  return {
    direct, gateway: 'http://127.0.0.1:' + proxy.address().port + '/customer',
    get forwarded() { return forwarded; },
    close() { for (const s of [proxy, server]) { s.closeAllConnections(); s.close(); } },
  };
}
