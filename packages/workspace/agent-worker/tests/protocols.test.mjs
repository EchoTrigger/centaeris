import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { after, test } from 'node:test';
import { execute } from '../dist/runner.js';
import { chat, responses, messages, frames, native, paths, sse, upstream } from './upstream.mjs';

let respond;
const server = await upstream((...args) => respond(...args));
after(() => server.close());

async function run(api, send, { gateway, replay = [], abort, fail, cached } = {}) {
  const forwarded = server.forwarded;
  const log = [], requests = [];
  const events = op => log.filter(item => item.op === op);
  const handle = (req, res, raw) => {
    assert.equal(req.url, paths[api]);
    assert.equal(req.headers['commandcode-session-id'], 'synthetic');
    if (api === messages) {
      assert.equal(req.headers['x-api-key'], 'local-only');
      assert.equal(req.headers.authorization, undefined);
      assert.equal(req.headers['anthropic-version'], '2023-06-01');
    } else assert.equal(req.headers.authorization, 'Bearer local-only');
    assert.equal(createHash('sha256').update(raw).digest('hex'), events('reserve').at(-1).fingerprint);
    const body = JSON.parse(raw);
    assert.equal(body.model, 'fixture');
    requests.push(body);
    send(res, requests.length, controller);
  };
  let handlerError;
  respond = (...args) => {
    try { handle(...args); }
    catch (error) {
      handlerError = error;
      args[1].destroy();
    }
  };
  const controller = new AbortController();
  const exchange = async msg => {
    log.push(JSON.parse(JSON.stringify(msg)));
    if (msg.op === 'reserve') return { apiKey: 'local-only' };
    if (msg.op === 'beginTool' && cached?.[msg.callId]) return { result: cached[msg.callId] };
    if (msg.op === abort) controller.abort();
    return {};
  };
  const input = {
    id: 'test', op: 'run', api, model: 'fixture', thinkingMode: 'high', instructions: 'Be helpful.',
    baseUrl: (gateway ? server.gateway : server.direct) + (gateway && api === messages ? '' : '/v1'),
    headers: { 'CommandCode-Session-Id': 'synthetic' }, tools: true, maxOutputTokens: 512, replay,
    messages: [{ role: 'user', content: 'first' }, { role: 'assistant', content: 'prior' },
      { role: 'user', content: 'count', images: ['data:image/png;base64,YQ=='] }],
  };
  const result = execute(input, exchange, controller.signal);
  try {
    if (fail || abort) await assert.rejects(result);
    else await result;
  } finally {
    assert.ifError(handlerError);
  }
  assert.equal(server.forwarded - forwarded, gateway ? requests.length : 0);
  assert.equal(events('reserve').length, requests.length);
  assert.equal(events('settle').length, requests.length);
  assert.ok(!JSON.stringify(log).includes('local-only'));
  return { requests, events, log };
}

for (const api of [chat, responses, messages]) {
  const expected = { prompt_tokens: 8, completion_tokens: 2, prompt_cache_hit_tokens: 3,
    ...(api === messages ? { total_tokens: 10, cache_creation_input_tokens: 1, prompt_cache_miss_tokens: 5 }
      : { total_tokens: 12, reasoning_tokens: 1 }) };
  const turns = (res, n) => sse(res, frames(api, n === 1));

  for (const gateway of [false, true]) {
    test(api + (gateway ? ' proxy' : ' direct') + ' tool batch and continuation', async () => {
      const { events, requests, log } = await run(api, turns, { gateway });
      assert.deepEqual(events('settle').map(item => item.usage), [expected, expected]);
      assert.deepEqual(events('tool').map(item => [item.callId, item.result]), [['call_1', '1'], ['call_2', '2']]);
      assert.deepEqual(events('text').map(item => item.text), ['final']);
      assert.deepEqual(log.slice(-2).map(item => item.op), ['text', 'settle']);
      const body = requests[1];
      assert.ok(JSON.stringify(body).includes('YQ=='));
      assert.ok(JSON.stringify(body).includes('prior'));
      if (api === messages) {
        assert.equal(body.output_config.effort, 'high');
        assert.deepEqual(body.messages.at(-2).content[0], { type: 'thinking', thinking: 'plan', signature: 'sig' });
        assert.deepEqual(body.messages.at(-1).content.map(item => item.tool_use_id), ['call_1', 'call_2']);
      } else if (api === responses) {
        assert.equal(body.reasoning.effort, 'high');
        assert.equal(body.store, false);
        assert.deepEqual(body.input.slice(-2).map(item => item.call_id), ['call_1', 'call_2']);
      } else {
        assert.equal(body.reasoning_effort, 'high');
        assert.equal(body.messages.at(-3).reasoning_content, 'reasoning');
        assert.deepEqual(body.messages.slice(-2).map(item => item.tool_call_id), ['call_1', 'call_2']);
      }
    });
  }

  test(api + ' replay continues only missing work', async () => {
    const original = await run(api, turns);
    const replay = original.events('settle').map(({ response }) => ({
      response: JSON.parse(JSON.stringify(response), (_, value) =>
        value && typeof value === 'object' && !Array.isArray(value)
          ? Object.fromEntries(Object.entries(value).sort(([a], [b]) => a.length - b.length || a.localeCompare(b)))
          : value),
    }));
    const resumed = await run(api, res => sse(res, frames(api)), {
      replay: replay.slice(0, 1), cached: { call_1: '1' },
    });
    assert.deepEqual(resumed.requests, original.requests.slice(1));
    assert.equal(resumed.events('reserve')[0].fingerprint, original.events('reserve')[1].fingerprint);
    assert.deepEqual(resumed.events('tool').map(t => t.callId), ['call_2']);
    const completed = await run(api, assert.fail, { replay, cached: { call_1: '1', call_2: '2' } });
    assert.deepEqual(completed.log.map(item => item.op), ['beginTool', 'beginTool']);
  });

  test(api + ' partial response and identity changes never release tools', async () => {
    const partial = frames(api, true).slice(0, -1);
    const invalid = frames(api, true);
    if (api === chat) invalid[1].choices[0].delta.tool_calls[1].id = 'call_1';
    if (api === responses) invalid.at(-1).response.id = 'foreign';
    if (api === messages) invalid[7].content_block.id = 'call_1';
    for (const batch of [partial, invalid]) {
      const r = await run(api, res => sse(res, batch), { fail: true });
      assert.equal(r.requests.length, 1);
      assert.equal(r.events('settle')[0].status, 'error');
      assert.equal(r.events('beginTool').length, 0);
    }
  });

  test(api + ' invalid second tool argument prevents the entire batch', async () => {
    const batch = frames(api, true);
    if (api === chat) batch[1].choices[0].delta.tool_calls[1].function.arguments = '{"text":"ok"';
    if (api === responses) batch.at(-1).response.output[1].arguments = '{"text":"ok"';
    if (api === messages) batch[8].delta.partial_json = '{"text":"ok"';
    const r = await run(api, res => sse(res, batch), { fail: true });
    assert.equal(r.events('beginTool').length, 0);
    assert.deepEqual(r.events('settle')[0].usage, expected);
  });

  test(api + ' stops in-flight output on cancellation', async () => {
    const r = await run(api, res => sse(res, frames(api).slice(0, -1), true), { abort: 'text' });
    assert.equal(r.requests.length, 1);
    assert.equal(r.events('settle')[0].status, 'cancelled');
    assert.equal(r.events('beginTool').length, 0);
  });

  test(api + ' aborts a silent upstream at the deadline without retry', async () => {
    const r = await run(api, (res, _, controller) => {
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.flushHeaders();
      AbortSignal.timeout(10).addEventListener('abort', event => controller.abort(event.target.reason));
    }, { fail: true });
    assert.equal(r.requests.length, 1);
    assert.equal(r.events('settle')[0].status, 'cancelled');
  });

  test(api + ' preserves failed usage and never replays a billed rejection', async () => {
    const metered = await run(api, res => {
      res.writeHead(429);
      res.end(JSON.stringify({ error: { message: 'local-only', usage: native[api] } }));
    }, { fail: true });
    assert.deepEqual(metered.events('settle').map(item => item.usage), [expected]);
    const failure = { type: 'error', error: { message: 'local-only', usage: native[api] } };
    const failed = await run(api, res => sse(res, [failure]), { fail: true });
    assert.deepEqual(failed.events('settle').map(item => item.usage), [expected]);
  });

  test(api + ' fresh admission only for explicit unmetered limits', async () => {
    const limited = await run(api, (res, n) => {
      if (n > 1) return sse(res, frames(api));
      res.writeHead(429);
      res.end(JSON.stringify({ error: { message: 'slow down' } }));
    });
    assert.deepEqual(limited.events('settle').map(s => s.status), ['unmetered_rejection', 'success']);
    const [first, second] = limited.events('reserve');
    assert.equal(first.fingerprint, second.fingerprint);
  });
}

test('failed and incomplete Responses retain their native counters', async () => {
  for (const status of ['failed', 'incomplete']) {
    const events = frames(responses);
    const terminal = events.at(-1);
    terminal.type = 'response.' + status;
    terminal.response.status = status;
    const r = await run(responses, res => sse(res, events), { fail: true });
    assert.equal(r.requests.length, 1);
    assert.equal(r.events('settle')[0].usage.total_tokens, 12);
  }
});

test('Responses refuses changed tool identity in the completed snapshot', async () => {
  const events = structuredClone(frames(responses, true));
  const terminal = events.at(-1);
  terminal.response.output[0] = { ...terminal.response.output[0], call_id: 'different' };
  const r = await run(responses, res => sse(res, events), { fail: true });
  assert.equal(r.requests.length, 1);
  assert.equal(r.events('settle')[0].usage.total_tokens, 12);
  assert.equal(r.events('beginTool').length, 0);
});

test('Responses preserves native usage even if the SDK rejects malformed content', async () => {
  const events = frames(responses);
  events.at(-1).response.output[0].content = null;
  const r = await run(responses, res => sse(res, events), { fail: true });
  assert.equal(r.events('settle')[0].usage.total_tokens, 12);
});

test('Messages partial and cancelled streams retain input without settling provisional output', async () => {
  const input = { prompt_tokens: 8, prompt_cache_hit_tokens: 3, prompt_cache_miss_tokens: 5,
    cache_creation_input_tokens: 1 };
  const partial = frames(messages).slice(0, -2);
  const truncated = await run(messages, res => sse(res, partial), { fail: true });
  const cancelled = await run(messages, res => sse(res, partial, true), { abort: 'text' });
  const missing = frames(messages);
  missing.at(-2).usage = {};
  const noOutputCount = await run(messages, res => sse(res, missing));
  for (const run of [truncated, cancelled, noOutputCount]) {
    assert.deepEqual(run.events('settle').map(item => item.usage), [input]);
  }
  assert.equal(cancelled.events('settle')[0].status, 'cancelled');
  const failed = await run(messages, res => sse(res, [...partial,
    { type: 'error', error: { message: 'stop', usage: { output_tokens: 0 } } },
  ]), { fail: true });
  assert.deepEqual(failed.events('settle')[0].usage, { ...input, completion_tokens: 0, total_tokens: 8 });
});
