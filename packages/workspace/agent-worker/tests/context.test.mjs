import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { test } from 'node:test';
import { runInput } from '../dist/protocol.js';
import { runAgent } from '../dist/runner.js';
import { chat, responses, messages, frames, sse, upstream } from './upstream.mjs';

const user = content => ({ role: 'user', content });
const assistant = content => ({ role: 'assistant', content });
const current = user('x'.repeat(70_000));
const history = [user('a'.repeat(35_000)), assistant('ok')];
const hash = text => createHash('sha256').update(text).digest('hex');
const rejection = { error: { code: 'context_length_exceeded', message: 'Too many tokens' } };

function answer(api = chat, text = 'public') {
  const events = structuredClone(frames(api));
  if (api === chat) events[1].choices[0].delta.content = text;
  if (api === responses) {
    events[1].delta = text;
    events[2].response.output[0].content[0].text = text;
  }
  if (api === messages) events[2].delta.text = text;
  return events;
}

async function run(options, replies, { fail, supplement, result, deny } = {}) {
  const log = [], requests = [];
  const events = op => log.filter(m => m.op === op);
  const server = await upstream((_req, res, raw) => {
    const frame = replies[requests.length];
    requests.push(JSON.parse(raw));
    if (Array.isArray(frame)) sse(res, frame);
    else {
      res.writeHead(frame?.status ?? 400);
      res.end(JSON.stringify(frame?.body ?? frame));
    }
  });
  try {
    const input = runInput.parse({
      id: 'test', op: 'run', api: chat, model: 'fixture', baseUrl: server.direct + '/v1',
      headers: {}, tools: false, thinkingMode: '', instructions: '', replay: [], maxOutputTokens: 512,
      messages: [...history, current], context: { turnEnds: [2], window: 30_512 }, ...options,
    });
    const work = runAgent(input, async message => {
      log.push(JSON.parse(JSON.stringify(message)));
      if (message.op === deny) throw Error('denied');
      if (message.op === 'reserve') return { apiKey: 'local-only' };
      if (message.op === 'beginTool') return { result };
      if (message.op === 'continue' && events('continue').length === 1 && supplement) return { messages: [supplement] };
      return {};
    }, new AbortController().signal);
    if (fail) await assert.rejects(work);
    else await work;
    assert.equal(requests.length, replies.length);
    assert.equal(events('reserve').length, requests.length);
    assert.equal(events('settle').length, requests.length);
    assert.ok(!JSON.stringify(log).includes('local-only'));
    return { requests, events, input };
  } finally {
    server.close();
  }
}

test('a full window sends the original once, one token over summarizes the older turn privately', async () => {
  for (const window of [30_514, 30_513]) {
    const { requests, events } = await run({ context: { window, turnEnds: [2] } }, [answer()]);
    assert.deepEqual(requests[0].messages.map(m => m.content[0].text), [...history, current].map(m => m.content));
    assert.deepEqual(Object.keys(events('reserve')[0]), ['op', 'fingerprint']);
  }
  const { requests, events, input } = await run({}, [answer(chat, 'private'), answer()]);
  assert.deepEqual(events('reserve').map(m => m.summaryThrough), [2, undefined]);
  assert.deepEqual(events('text').map(m => m.text), ['public']);
  assert.equal(events('settle')[0].response.output[0].content[0].text, 'private');
  assert.equal(requests[0].tools, undefined);
  const [system, task] = requests[0].messages;
  assert.equal(hash(system.content), 'c464889dcfa60441e642f291445b49523f263e6fb2725d0c25075543a2ec3f8f');
  const prefix = '<conversation>\n[User]: ' + history[0].content + '\n\n[Assistant]: ok\n</conversation>\n\n';
  assert.ok(task.content[0].text.startsWith(prefix));
  assert.equal(hash(task.content[0].text.slice(prefix.length)), '9b00aa68df1a64279bc36e9093367f638701d48ec82e3d08436f65092a515f9b');
  assert.equal(requests[1].messages.length, 2);
  assert.match(requests[1].messages[0].content[0].text, /<summary>\nprivate\n<\/summary>/);
  assert.equal(requests[1].messages[1].content[0].text, current.content);
  assert.deepEqual(input.messages, [...history, current]);
});

test('the recent target counts the entire current task and never splits a supplemented turn', async () => {
  const turn = [user('initial'), user('additional'), assistant('completed')];
  for (const [chars, through] of [[69_996, 2], [70_000, 5]]) {
    const { events, requests } = await run({
      messages: [...history, ...turn, user('x'.repeat(chars))],
      context: { turnEnds: [2, 5], window: 25_000 },
    }, [answer(), answer()]);
    assert.equal(events('reserve')[0].summaryThrough, through);
    assert.deepEqual(requests[1].messages.slice(1, -1).map(m => m.content[0].text),
      through === 2 ? turn.map(m => m.content) : []);
  }
});

test('updates cover only new turns and restore unique references once, including across supplements', async () => {
  const older = [user('rack9.hall-42 note and X-9'), assistant('authorized original')];
  const later = [user('X-9 repeats ' + history[0].content), assistant('correction')];
  const { requests, events } = await run({
    messages: [...older, ...later, user('find rack9.hall-42 and X-9 ' + current.content)],
    context: { turnEnds: [2, 4], window: 24_000, summary: { through: 2, text: 'previous' } },
    workspaceTools: [],
  }, [answer(chat, 'updated'), answer(), answer()], { supplement: user('repeat rack9.hall-42') });
  assert.deepEqual(events('reserve').map(m => m.summaryThrough), [4, undefined, undefined]);
  const prompt = requests[0].messages[1].content[0].text;
  const prefix = '<conversation>\n[User]: ' + later[0].content +
    '\n\n[Assistant]: correction\n</conversation>\n\n<previous-summary>\nprevious\n</previous-summary>\n\n';
  assert.ok(prompt.startsWith(prefix));
  assert.equal(hash(prompt.slice(prefix.length)), '240c52982209146eae47d73c7172f6ba1dab60f44520bcb6a6ec1a883fef2ec7');
  for (const body of requests.slice(1)) {
    const content = JSON.stringify(body.messages);
    assert.equal(content.match(/authorized original/g)?.length, 1);
    assert.equal(content.match(/updated/g)?.length, 1);
    assert.doesNotMatch(content, /X-9 repeats|previous/);
  }
  assert.equal(requests[2].messages.at(-1).content[0].text, 'repeat rack9.hall-42');
});

for (const api of [chat, responses, messages]) {
  test(api + ' uses native input once, then fits an entire tool batch and its reasoning after compaction', async () => {
    const initial = structuredClone(frames(api, true));
    if (api === chat) initial.at(-1).usage.prompt_tokens = 15_000;
    if (api === responses) initial.at(-1).response.usage.input_tokens = 15_000;
    if (api === messages) initial[0].message.usage.input_tokens = 14_996;
    const options = { api, messages: [...history, user('compute')], tools: true,
      context: { turnEnds: [2], window: 34_000 } };
    const { requests, events } = await run(options, [initial, answer(api, 'private'), answer(api)], {
      result: 'r'.repeat(35_000),
    });
    assert.deepEqual(events('reserve').map(m => m.summaryThrough), [undefined, 2, undefined]);
    assert.deepEqual(events('beginTool').map(m => m.callId), ['call_1', 'call_2']);
    assert.equal(requests[1].tools?.length ?? 0, 0);
    assert.doesNotMatch(JSON.stringify(requests[1]), /compute|call_1|call_2|rrrr/);
    assert.ok(requests[2].tools.length > 0);
    const last = requests[2];
    const [first, summary, continuation] = events('settle').map(m => m.contextEstimate);
    assert.equal(summary, undefined);
    assert.ok(first.messageTokens > 10_000 && first.messageTokens < 11_000);
    assert.ok(continuation.messageTokens > 20_000 && continuation.messageTokens < 21_000);
    assert.ok(continuation.systemPromptTokens > 0);
    assert.equal(continuation.systemToolTokens, last.tools.reduce(
      (tokens, tool) => tokens + Math.ceil(JSON.stringify(tool).length / 3.5), 0));
    assert.deepEqual(continuation.workspaceTools, []);
    if (api === messages) {
      assert.equal(last.messages.at(-2).content[0].signature, 'sig');
      assert.deepEqual(last.messages.at(-1).content.map(m => m.tool_use_id), ['call_1', 'call_2']);
    } else if (api === responses) {
      assert.deepEqual(last.input.slice(-2).map(m => m.call_id), ['call_1', 'call_2']);
    } else {
      assert.equal(last.messages.at(-3).reasoning_content, 'reasoning');
      assert.deepEqual(last.messages.slice(-2).map(m => m.tool_call_id), ['call_1', 'call_2']);
    }
    assert.equal(JSON.stringify(last).match(/r{35000}/g)?.length, 2);
    const replay = [{ response: events('settle')[0].response }];
    const resumed = await run({ ...options, replay, context: { ...options.context,
      summary: { through: 2, text: 'private' } } }, [answer(api)], { result: 'r'.repeat(35_000) });
    assert.deepEqual(resumed.requests, [last]);
    replay.push({ response: events('settle')[2].response });
    await run({ ...options, replay, context: { turnEnds: [2], window: 1 } }, [], { result: 'r'.repeat(35_000) });
  });

  test(api + ' sends only estimates and bound tool names, excluding image transport bytes', async () => {
    const tool = { name: 'lookup', description: 'private schema', inputSchema: { type: 'object' } };
    const { requests, events } = await run({
      api, tools: true, workspaceTools: [tool], context: { turnEnds: [], window: 40_000 },
      messages: [{ ...user('private text'), images: ['data:image/png;base64,' + 'YWFh'.repeat(5000)] }],
    }, [answer(api)]);
    const estimate = events('settle')[0].contextEstimate;
    const sent = requests[0].tools.find(t => (t.function ?? t).name === 'lookup');
    assert.deepEqual(estimate.workspaceTools, [{ name: 'lookup', tokens: Math.ceil(JSON.stringify(sent).length / 3.5) }]);
    assert.ok(estimate.systemToolTokens > 0 && estimate.systemPromptTokens > 0);
    assert.ok(estimate.messageTokens > 1_300 && estimate.messageTokens < 1_500);
    assert.doesNotMatch(JSON.stringify(estimate), /private|YWFh/);
  });

  test(api + ' clamps only the summary output and settles explicit truncation without continuing', async () => {
    const options = { api, context: { turnEnds: [2], window: 50_000 }, maxOutputTokens: 26_000,
      messages: [user('a'.repeat(122_500)), assistant('ok'), current] };
    const partial = answer(api, 'partial');
    if (api === chat) partial.at(-1).choices[0].finish_reason = 'length';
    if (api === responses) {
      partial[2].type = 'response.incomplete';
      partial[2].response.status = 'incomplete';
      partial[2].response.incomplete_details = { reason: 'max_output_tokens' };
    }
    if (api === messages) partial.at(-2).delta.stop_reason = 'max_tokens';
    const repeated = [...partial];
    const finish = api === messages ? repeated.length - 2 : repeated.length - 1;
    repeated.splice(finish + 1, 0, answer(api)[finish]);
    const repeat = await run(options, [repeated], { fail: true });
    assert.equal(repeat.events('settle')[0].error, 'summary_truncated');
    const { requests: [body], events } = await run(options, [partial], { fail: true });
    const system = body.system ?? body.instructions ?? body.messages[0].content;
    const text = (body.input ?? body.messages).at(-1).content[0].text;
    const input = Math.ceil(system.length / 3.5) + Math.ceil(text.length / 3.5);
    assert.equal(body.max_output_tokens ?? body.max_tokens, 50_000 - input - 4096);
    const [receipt] = events('settle');
    assert.equal(receipt.status, 'error');
    assert.equal(receipt.error, 'summary_truncated');
    assert.equal(receipt.usage.completion_tokens, 2);
    assert.equal(receipt.response, undefined);
    assert.deepEqual(events('text'), []);
  });
}

test('supplements cross the limit only on the next real call and unknown settlement never repeats', async () => {
  const options = { workspaceTools: [], messages: [...history, user('first')], context: { window: 30_000, turnEnds: [2] } };
  const first = answer();
  first.at(-1).usage.prompt_tokens = 10_000;
  const { requests, events } = await run(options, [first, answer(), answer()], { supplement: current });
  assert.deepEqual(events('reserve').map(m => m.summaryThrough), [undefined, 2, undefined]);
  assert.deepEqual(requests[2].messages.slice(1).map(m => m.content[0].text), ['first', 'public', current.content]);
  await run({}, [answer()], { deny: 'settle', fail: true });
});

test('no call when the current task, summary input or summarized projection cannot fit', async () => {
  for (const [options, replies] of [
    [{ messages: [current], context: { turnEnds: [], window: 20_511 } }, []],
    [{ messages: [user('b'.repeat(120_000)), assistant('done'), current] }, []],
    [{ context: { turnEnds: [2], window: 20_525 } }, [answer()]],
  ]) {
    const { events } = await run(options, replies, { fail: true });
    assert.deepEqual(events('contextExceeded'), [{ op: 'contextExceeded' }]);
    assert.deepEqual(events('text'), []);
  }
});

test('only an explicit unmetered context refusal permits a single shorter request', async () => {
  const options = { context: { turnEnds: [2], window: 36_000 } };
  for (const deny of [{ error: { message: 'bad request' } }, { ...rejection, usage: { prompt_tokens: 1 } },
    { ...rejection, output: 'unknown' }]) {
    const { events } = await run(options, [deny], { fail: true });
    assert.equal(events('settle')[0].status, 'error');
  }
  for (const fail of [false, true]) {
    const { requests, events } = await run(options, [rejection, answer(), fail ? rejection : answer()], { fail });
    assert.equal(new Set(events('reserve').map(m => m.fingerprint)).size, 3);
    assert.ok(JSON.stringify(requests[2]).length < JSON.stringify(requests[0]).length);
    assert.deepEqual(events('settle')[0], {
      op: 'settle', status: 'unmetered_rejection', error: 'context_length_exceeded', usage: null,
    });
    assert.equal(events('contextExceeded').length, fail ? 1 : 0);
  }
  await run(options, [rejection, answer(), { status: 429, body: { error: { message: 'slow down' } } }], { fail: true });
});

test('takeover shortens once before a missing summary or resumes the persisted short input directly', async () => {
  const context = { window: 36_000, turnEnds: [2] };
  const interrupted = await run({ context: { ...context, retry: 'shorten' } }, [answer(chat, 'private'), answer()]);
  assert.deepEqual(interrupted.events('reserve').map(m => m.summaryThrough), [2, undefined]);
  const committed = { ...context, retry: 'resume', summary: { through: 2, text: 'private' } };
  const resumed = await run({ context: committed }, [answer()]);
  assert.deepEqual(resumed.requests, interrupted.requests.slice(1));
  const blocked = await run({ context: { ...committed, turnEnds: [2, 4], window: 22_000 },
    messages: [...history, ...history, current] }, [], { fail: true });
  assert.equal(blocked.events('contextExceeded').length, 1);
  const used = await run({ context: { ...committed, retry: 'used', rejectedTurn: 0 }, workspaceTools: [],
    replay: [{ response: interrupted.events('settle')[1].response }] }, [rejection], { fail: true, supplement: user('next') });
  assert.equal(used.events('contextExceeded').length, 1);
});

test('a rejected restored turn stays out of the shorter request, the tool continuation and recovery', async () => {
  const context = { window: 36_000, turnEnds: [2], summary: { through: 2, text: 'private' } };
  const options = { context, tools: true,
    messages: [user('stock.448 authorized original'), assistant('noted'), user('inspect stock.448')] };
  const first = await run(options, [rejection, frames(chat, true), answer()], { result: 'done' });
  assert.match(JSON.stringify(first.requests[0]), /authorized original/);
  assert.doesNotMatch(JSON.stringify(first.requests.slice(1)), /authorized original/);
  const resumed = await run({ ...options, context: { ...context, retry: 'used', rejectedTurn: 0 },
    replay: [{ response: first.events('settle')[1].response }] }, [answer()], { result: 'done' });
  assert.deepEqual(resumed.requests, first.requests.slice(2));
});

test('quoted identifiers restore only exact, unique, affordable turns', async () => {
  const old = [
    user('749251'), assistant('numeric'), user('project-winter'), assistant('slug'),
    user('7492510 project-winter-next'), assistant('longer'), user('tag'), assistant('unique'),
    user('project-winter-backup'), assistant('common'), user('common'), assistant('ambiguous'),
    user('large ' + 'z'.repeat(70_000)), assistant('unaffordable'),
  ];
  const { requests } = await run({
    context: { window: 5000, turnEnds: [2, 4, 6, 8, 10, 12, 14], summary: { through: 14, text: 'private' } },
    messages: [...old, user('check “749251” "project-winter" `tag` "common" "large"')],
  }, [answer()]);
  const restored = requests[0].messages.slice(1, -1);
  assert.deepEqual(restored.filter(m => m.role === 'assistant').map(m => m.content[0].text), ['numeric', 'slug', 'unique']);
});

test('a large cache hit is part of the native input count and hidden summary tools cannot run', async () => {
  const tools = structuredClone(frames(chat, true));
  tools.at(-1).usage.prompt_tokens = 10_000;
  tools.at(-1).usage.prompt_tokens_details.cached_tokens = 9000;
  await run({ tools: true, messages: [...history, user('compute')], context: { turnEnds: [2], window: 34_000 } },
    [tools, answer()], { result: 'r'.repeat(35_000) });
  const invalid = await run({ tools: true }, [tools], { fail: true });
  assert.deepEqual(invalid.events('beginTool'), []);
  assert.deepEqual(invalid.events('text'), []);
  assert.equal(invalid.events('settle')[0].status, 'error');
});

test('a later supplement can reference a different covered turn after an overflow', async () => {
  const options = { context: { window: 36_000, turnEnds: [2, 4], summary: { through: 4, text: 'private' } },
    tools: true, workspaceTools: [], messages: [user('receipt.123'), assistant('rejected original'),
      user('receipt.234'), assistant('new original'), user('inspect receipt.123')] };
  const controls = { supplement: user('inspect receipt.234 too'), result: 'done' };
  const { requests, events } = await run(options, [rejection, answer(), frames(chat, true), answer()], controls);
  assert.doesNotMatch(JSON.stringify(requests.slice(1)), /rejected original/);
  for (const request of requests.slice(2)) assert.match(JSON.stringify(request), /new original/);
  const replay = events('settle').slice(1, 3).map(({ response }) => ({ response }));
  const context = { ...options.context, retry: 'used', rejectedTurn: 0, replayInputTokens: 8 };
  const resumed = await run({ ...options, context, replay }, [answer()], controls);
  assert.deepEqual(resumed.requests, requests.slice(3));
});

test('the last comparable native count survives takeover with a committed summary', async () => {
  const context = { window: 26_000, turnEnds: [2, 4], summary: { through: 2, text: 'private' } };
  const options = { context, maxOutputTokens: 1024, tools: true, messages: [
    ...history, user('b'.repeat(80_000)), assistant('retained'), user('compute'),
  ] };
  const tools = structuredClone(frames(chat, [{ id: 'call_1', name: 'count_words', arguments: '{"text":"one"}' }]));
  tools.at(-1).usage.prompt_tokens = 18_000;
  const result = 'r'.repeat(12_000);
  const live = await run(options, [tools, answer()], { result });
  const replay = [{ response: live.events('settle')[0].response }];
  const unknown = await run({ ...options, replay }, [], { result, fail: true });
  assert.equal(unknown.events('contextExceeded').length, 1);
  const resumed = await run({ ...options, replay, context: { ...context, replayInputTokens: 18_000 } }, [answer()], { result });
  assert.deepEqual(resumed.requests, live.requests.slice(1));
});

test('unknown fields, unsealed boundaries and inconsistent summary recovery are rejected', async () => {
  const { input } = await run({ context: { turnEnds: [2], window: 36_000 } }, [answer()]);
  for (const update of [{ unexpected: 1 }, { retry: 'resume' }, { retry: 'force' }, { replayInputTokens: 12 },
    { retry: 'used' }, { retry: 'used', rejectedTurn: 0 }, { rejectedTurn: 0 },
    { turnEnds: [1] }, { turnEnds: [2, 2] }, { turnEnds: [2, 3] },
    { summary: { through: 1, text: 'invalid' } }, { summary: { through: 2, text: ' ' } }]) {
    assert.equal(runInput.safeParse({ ...input, context: { ...input.context, ...update } }).success, false);
  }
});
