import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { createInterface } from 'node:readline';
import { after, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const usage = { prompt_tokens: 8, completion_tokens: 2, total_tokens: 12 };
const chunk = (delta, finish_reason = null, usage) => ({
  id: 'r', object: 'chat.completion.chunk', model: 'chat', created: 1,
  choices: [{ index: 0, delta, finish_reason }], usage,
});
const call = {
  index: 0, id: 'call_a', type: 'function',
  function: { name: 'count_words', arguments: '{"text":"one  two"}' },
};
const tools = (...calls) => chunk({ role: 'assistant', tool_calls: calls });
const first = tools(call);
const finish = chunk({}, 'tool_calls');
const tail = { id: 'r', choices: [], usage };
const text = (content, usage) => chunk({ role: 'assistant', content }, 'stop', usage);
const split = [
  tools({ index: 0, id: call.id }),
  chunk({ tool_calls: [{ index: 0, function: call.function }] }),
  finish,
];

const provider = createServer(async (req, res) => {
  let raw = '';
  for await (const data of req) raw += data;
  const body = JSON.parse(raw);
  const run = runs.get(body.model);
  const index = run.received.length;
  run.received.push(body);
  assert.equal(req.headers.authorization, 'Bearer local-only');
  assert.equal(req.url, '/v1/chat/completions');
  assert.equal(body.stream_options.include_usage, true);
  assert.equal(createHash('sha256').update(raw).digest('hex'), run.reserves[index]);
  if (run.reject && !index) {
    res.writeHead(run.reject.status, run.reject.headers);
    res.end(JSON.stringify(run.reject.body));
    return;
  }
  const frames = index ? [text('follow-up', usage)] : run.frames;
  res.writeHead(200, { 'Content-Type': 'text/event-stream' });
  for (const frame of frames) res.write('data: ' + JSON.stringify(frame) + '\n\n');
  if (!run.cancel) res.end(run.eof ? '' : 'data: [DONE]\n\n');
});
const runs = new Map();
provider.listen(0, '127.0.0.1');
await once(provider, 'listening');
const baseUrl = 'http://127.0.0.1:' + provider.address().port + '/v1';
const child = spawn(process.execPath, [fileURLToPath(new URL('../dist/index.js', import.meta.url))]);
let diagnostics = '';
child.stderr.setEncoding('utf8').on('data', data => diagnostics += data);
const send = message => child.stdin.write(JSON.stringify(message) + '\n');
createInterface({ input: child.stdout }).on('line', line => {
  assert.ok(Buffer.byteLength(line) + 1 <= 4 * 1024 * 1024, 'Frame exceeds the supervisor pipe limit');
  assert.ok(!line.includes('local-only'));
  const msg = JSON.parse(line);
  const { id, op } = msg;
  const r = runs.get(id);
  if (op === 'done') {
    r.done(msg.ok);
    runs.delete(id);
    return;
  }
  if (op === 'reserve') {
    r.reserves.push(msg.fingerprint);
    if (r.cancelBeforeSend) send({ id, op: 'abort' });
  }
  else if (op === 'settle') r.receipts.push(msg);
  else if (op === 'text') {
    r.text.push(msg.text);
    if (r.cancel) send({ id, op: 'abort' });
  } else if (op === 'beginTool') {
    r.begun.push(msg);
    if (r.cancelTool) send({ id, op: 'abort' });
  }
  else assert.fail('Unexpected event: ' + op);
  const ok = !(r.rejectSettlement && op === 'settle') && !(op === 'reserve' && r.revoke && r.reserves.length === 2);
  send({ id, op: 'reply', ok, result: op === 'beginTool' ? (r.toolResult ?? '2') : undefined, apiKey: ok && op === 'reserve' ? 'local-only' : undefined });
});
after(async () => {
  child.stdin.end();
  provider.closeAllConnections();
  provider.close();
  assert.equal(diagnostics.includes('local-only'), false);
  assert.deepEqual(await once(child, 'exit'), [0, null]);
});

async function run(id, frames, settings = {}) {
  const { promise, resolve } = Promise.withResolvers();
  const r = { id, frames, received: [], reserves: [], receipts: [], begun: [], text: [], done: resolve, ...settings };
  runs.set(id, r);
  send({ id, op: 'run', baseUrl, api: 'openai-completions', thinkingMode: '', headers: {}, replay: [], model: id, instructions: 'Answer.', tools: true,
    maxOutputTokens: 512, messages: [{ role: 'user', content: 'count' }] });
  r.ok = await promise;
  assert.equal(r.receipts.length, r.cancelBeforeSend ? 1 : r.received.length);
  return r;
}

for (const [name, frames] of Object.entries({
  valid: [first, finish],
  missingRole: [chunk({ tool_calls: [call] }), finish],
  missingType: [tools({ ...call, type: undefined }), finish],
  missingChoiceIndex: [{ ...first, choices: [{ ...first.choices[0], index: undefined }] }, finish],
  splitId: split,
  batchedArgumentFragments: [
    tools({ ...call, function: { name: 'count_words' } }),
    chunk({ tool_calls: [
      { index: 0, function: { arguments: '{"text":"one' } },
      { index: 0, function: { arguments: '  two"}' } },
    ] }),
    finish,
  ],
  continue: split,
  lateUsage: [first, finish, tail],
  lateUsageWithoutId: [first, finish, { ...tail, id: undefined }],
})) {
  test(name, async () => {
    const r = await run(name, frames);
    assert.equal(r.ok, true);
    assert.deepEqual(r.begun, [{ id: name, op: 'beginTool', name: 'count_words', arguments: { text: 'one  two' },
      callId: 'call_a' }]);
    assert.equal(r.received[1].messages.at(-1).content, '2');
    assert.equal(r.received.length, 2);
    assert.equal(r.received[1].messages.at(-1).tool_call_id, 'call_a');
    assert.deepEqual(r.receipts.map(m => m.usage), [name.startsWith('late') ? usage : null, usage]);
    assert.deepEqual(r.text, ['follow-up']);
  });
}

const missingId = tools({ ...call, id: undefined });
for (const [name, frames] of Object.entries({
  missingFinish: [first],
  missingId: [missingId, finish],
  changedId: [first, tools({ index: 0, id: 'changed' }), finish],
  changedName: [first, tools({ index: 0, function: { name: 'other' } }), finish],
  malformedArguments: [tools({ ...call, function: { ...call.function, arguments: '{' } }), finish],
  missingToolIndex: [tools({ ...call, index: undefined }), finish],
  afterFinish: [text('first'), chunk({ content: 'second' })],
  badBatch: [tools(call, { ...call, id: 'b', index: 1, function: { ...call.function, arguments: '{' } }), finish],
  invalidSchema: [tools(call, { ...call, id: 'b', index: 1, function: { ...call.function, arguments: '{}' } }), finish],
  longId: [tools(call, { ...call, index: 1, id: '字'.repeat(65) }), finish],
  controlId: [tools(call, { ...call, index: 1, id: 'bad\nid' }), finish],
  nulArgument: [tools(call, { ...call, index: 1, id: 'b',
    function: { ...call.function, arguments: JSON.stringify({ text: 'a\0b' }) } }), finish],
  duplicateIndex: [tools(call, { index: 0, id: call.id }), finish],
  duplicateId: [tools(call, { ...call, index: 1 }), finish],
  changedResponse: [first, { ...finish, id: 'different' }],
  foreignUsage: [first, finish, { ...tail, id: 'different' }],
  multipleChoices: [{ ...first, choices: [...first.choices, { delta: {} }] }, finish],
  unsafeCount: [first, finish, { ...tail, usage: { total_tokens: 2 ** 53 + 2 } }],
  length: [first, chunk({}, 'length')],
  duplicateFinish: [first, finish, finish],
  conflictingUsage: [first, finish, tail, { ...tail, usage: { total_tokens: 11 } }],
  conflictingPartialUsage: [first, finish, { ...tail, usage: { total_tokens: 12 } },
    { ...tail, usage: { completion_tokens: 2 } }, { ...tail, usage: { total_tokens: 2 } }],
})) {
  test(name, async () => {
    const r = await run(name, frames);
    assert.equal(r.ok, false);
    assert.equal(r.begun.length, 0);
    assert.equal(r.received.length, 1);
    assert.equal(r.receipts[0].status, 'error');
    assert.equal(r.receipts[0].usage, null);
  });
}

test('usage from a failed SSE stream stays bound to the response', async () => {
  const error = { message: 'provider failed' };
  for (const id of ['r', 'other']) {
    const r = await run('error-' + id, [chunk({ content: 'partial' }), { id, error, usage }]);
    assert.equal(r.ok, false);
    assert.equal(r.received.length, 1);
    assert.equal(r.receipts[0].status, 'error');
    assert.deepEqual(r.receipts[0].usage, id === 'r' ? usage : null);
  }
});

test('failedUsage', async () => {
  const r = await run('failed', [missingId, chunk({}, 'tool_calls', { prompt_tokens: 8 }),
    { choices: [], usage: { total_tokens: 12 } }]);
  assert.equal(r.ok, false);
  assert.deepEqual(r.receipts[0].usage, { prompt_tokens: 8, total_tokens: 12 });
  assert.equal(r.begun.length, 0);
});

test('parallel runs retain partial, zero and reasoning counts', async () => {
  const zero = { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 };
  const [a, b, c] = await Promise.all([
    run('zero', [text('zero', zero)]),
    run('partial', [text('partial', { prompt_tokens: 8 })]),
    run('reasoning', [chunk({ reasoning_content: 'private' }), chunk({ reasoning_content: 'more' }),
      text('first', { completion_tokens_details: { reasoning_tokens: 1 } })]),
  ]);
  assert.ok(a.ok && b.ok && c.ok);
  assert.deepEqual(a.receipts[0].usage, zero);
  assert.deepEqual(b.receipts[0].usage, { prompt_tokens: 8 });
  assert.deepEqual(c.receipts[0].usage, { reasoning_tokens: 1 });
  assert.deepEqual(c.text, ['first']);
});

test('revoke before continuation', async () => {
  const r = await run('revoke', split, { revoke: true });
  assert.equal(r.ok, false);
  assert.equal(r.begun.length, 1);
  assert.equal(r.reserves.length, 2);
  assert.equal(r.received.length, 1);
});

test('cancel after observed usage', async () => {
  const r = await run('cancel', [chunk({ content: 'partial' }, null, usage)], { cancel: true });
  assert.equal(r.ok, false);
  assert.equal(r.receipts[0].status, 'cancelled');
  assert.deepEqual(r.receipts[0].usage, usage);
});

test('busy with usage is charged exactly once', async () => {
  const r = await run('busy', [], { reject: { status: 429, body: { error: { message: 'local-only', usage } } } });
  assert.equal(r.ok, false);
  assert.equal(r.received.length, 1);
  assert.deepEqual(r.receipts[0].usage, usage);
});

test('only an explicit unmetered rate limit can trigger fresh admission', async () => {
  const r = await run('limited', [], { reject: { status: 429, body: { error: { message: 'limit' } } } });
  assert.equal(r.ok, true);
  assert.deepEqual(r.receipts.map(m => m.status), ['unmetered_rejection', 'success']);
  assert.equal(r.reserves[0], r.reserves[1]);
});

test('redirects are not followed', async () => {
  const r = await run('redirect', [], { reject: { status: 307, headers: { location: baseUrl + '/chat/completions' } } });
  assert.equal(r.ok, false);
  assert.equal(r.received.length, 1);
});

test('coalesces streamed deltas', async () => {
  const r = await run('coalesce', [chunk({ content: 'a' }), ...Array(25).fill(chunk({ content: 'b' })), text('c')]);
  assert.equal(r.ok, true);
  assert.equal(r.text[0], 'a');
  assert.equal(r.text.join(''), 'a' + 'b'.repeat(25) + 'c');
  assert.ok(r.text.length < 27);
});

test('orderly EOF needs an explicit completion', async () => {
  const valid = await run('eof', [first, finish], { eof: true });
  assert.equal(valid.ok, true);
  const truncated = await run('truncated', [first], { eof: true });
  assert.equal(truncated.ok, false);
  assert.equal(truncated.begun.length, 0);
});

test('cancellation at reservation releases without a send', async () => {
  const r = await run('cancel-before-send', [], { cancelBeforeSend: true });
  assert.equal(r.ok, false);
  assert.equal(r.receipts[0].status, 'not_sent');
  assert.equal(r.received.length, 0);
});

test('denied settlement prevents tools and continuation', async () => {
  const r = await run('denied', [first, finish, tail], { rejectSettlement: true });
  assert.equal(r.ok, false);
  assert.equal(r.received.length, 1);
  assert.equal(r.begun.length, 0);
});

test('ambiguous 429 bodies are never replayed', async () => {
  for (const [index, body] of [
    { error: { message: 'limit', choices: [first] } },
    { error: { message: 'limit' }, output: 'started', usage },
    { error: { message: 'limit', extra: {} } },
    { error: { message: 'limit', usage: { total_tokens: '12' } } },
    { error: {} },
  ].entries()) {
    const r = await run('ambiguous-' + index, [], { reject: { status: 429, body } });
    assert.equal(r.ok, false);
    assert.equal(r.received.length, 1);
    assert.equal(r.receipts[0].status, 'error');
    if (body.usage) assert.deepEqual(r.receipts[0].usage, usage);
  }
});

test('oversized tool settlement and text fail locally without disrupting a concurrent run', async () => {
  // The serialized frame exceeds 4 MiB in UTF-8 but not in JS code units.
  const large = '字'.repeat(1_400_000);
  const batch = tools({ ...call, function: { ...call.function, arguments: JSON.stringify({ text: large }) } });
  const [oversized, ordinary] = await Promise.all([
    run('large-batch', [batch, finish, tail]),
    run('unrelated', [text('normal', usage)]),
  ]);
  assert.equal(ordinary.ok, true);
  assert.deepEqual(ordinary.text, ['normal']);
  const giantText = await run('large-text', [text(large), tail]);
  for (const r of [oversized, giantText]) {
    assert.equal(r.ok, false);
    assert.equal(r.begun.length, 0);
    assert.equal(r.text.length, 0);
    assert.deepEqual(r.receipts, [{ id: r.id, op: 'settle', status: 'error', usage, error: 'provider_response_invalid' }]);
  }
});

test('concurrent runs with the same tool ID use their own reply channels', async () => {
  const second = tools({ ...call, function: { ...call.function, arguments: '{"text":"only"}' } });
  const [a, b] = await Promise.all([
    run('first-parallel', [first, finish, tail]),
    run('second-parallel', [second, finish, tail], { toolResult: '1' }),
  ]);
  assert.ok(a.ok && b.ok);
  assert.equal(a.received[1].messages.at(-1).content, '2');
  assert.equal(b.received[1].messages.at(-1).content, '1');
});

test('cancelling a batch stops queued tools without losing the settled usage', async () => {
  const batch = tools(call, { ...call, index: 1, id: 'call_b' });
  const r = await run('abort-queued', [batch, finish, tail], { cancelTool: true });
  assert.equal(r.ok, false);
  assert.deepEqual(r.begun.map(item => item.callId), ['call_a']);
  assert.deepEqual(r.receipts.map(item => item.usage), [usage]);
  assert.equal(r.received.length, 1);
});
