import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import { runInput, reply } from '../dist/protocol.js';
import { runAgent } from '../dist/runner.js';
import { chat, responses, messages, frames, sse, upstream } from './upstream.mjs';

const write = {
  name: 'notes_write', description: 'Save a note',
  inputSchema: { type: 'object', properties: { title: { type: 'string' } }, required: ['title'] },
};
const save = { name: write.name, id: 'provider_42', arguments: '{"title":"draft"}' };
let send;
const server = await upstream((req, res, raw) => send(res, JSON.parse(raw)));
after(() => server.close());

async function run(api, { calls = [], replay = [], additions = [], controls = {}, onTool, replyFrames,
  workspaceTools = [write], tools = true, failed = false } = {}) {
  const requests = [], log = [];
  send = (res, body) => {
    requests.push(body);
    sse(res, replyFrames ?? frames(api, calls.shift()));
  };
  const input = runInput.parse({
    op: 'run', id: 'example', api, model: 'fixture', headers: {}, baseUrl: server.direct + '/v1',
    thinkingMode: 'high', instructions: '', messages: [{ role: 'user', content: 'start' }],
    replay, tools, workspaceTools, maxOutputTokens: 512,
  });
  const exchange = async (request, signal, session) => {
    log.push(request);
    const response = { op: 'reply', id: input.id, ok: true };
    if (request.op === 'reserve') response.apiKey = 'local-only';
    if (request.op === 'beginTool') {
      if (onTool) await onTool(request, signal, session);
      Object.assign(response, controls[request.name] ?? { result: 'saved' });
    }
    if (request.op === 'continue') response.messages = additions.shift();
    return reply.parse(response);
  };
  const execution = runAgent(input, exchange, new AbortController().signal);
  if (failed) await assert.rejects(execution);
  else await execution;
  const events = op => log.filter(item => item.op === op);
  const accepted = events('settle').filter(item => item.status === 'success').map(({ response }) => ({ response }));
  return { events, requests, accepted };
}

const command = {
  name: 'exec_command', description: 'Execute an authorized command',
  inputSchema: {
    type: 'object', required: ['cmd', 'input_ref', 'output_file'],
    properties: { cmd: { type: 'string' }, input_ref: { type: 'string' }, output_file: { type: 'string' } },
    additionalProperties: false,
  },
};
const args = { cmd: 'test', input_ref: 'selected', output_file: '' };
const local = { name: command.name, id: 'run_first', arguments: JSON.stringify(args) };

for (const api of [chat, responses, messages]) {
  test(api + ' binds one local directory across supplements and restores the same call on replay', async () => {
    const workspaceTools = [write, command];
    const sessions = [];
    const extra = [{ role: 'user', content: 'second' }];
    const next = { ...local, id: 'run_second' };
    const original = await run(api, {
      calls: [[local], false, [next]], workspaceTools, additions: [extra],
      async onTool(request, signal, session) {
        sessions.push(session);
        if (request.callId === local.id) {
          await session.materializeEntry({ path: 'a', entry: { type: 'file', content: 'abc' } });
        } else {
          assert.equal(Buffer.from(await session.readFile({ path: 'a' })).toString(), 'abc');
        }
      },
    });
    assert.equal(sessions.length, 2);
    assert.equal(sessions[0], sessions[1]);
    await assert.rejects(sessions[0].readFile({ path: 'a' }));
    const plain = await run(api, { workspaceTools: [write] });
    const { tools, ...request } = original.requests[0];
    const { tools: plainTools, ...expected } = plain.requests[0];
    assert.deepEqual(request, expected);
    assert.deepEqual(tools.slice(0, -1), plainTools);
    assert.equal((tools.at(-1).function ?? tools.at(-1)).name, command.name);
    assert.deepEqual(original.events('beginTool'), [local, next].map(call => ({
      op: 'beginTool', name: call.name, callId: call.id, arguments: args,
    })));
    const replay = await run(api, { workspaceTools, replay: original.accepted, additions: [extra],
      async onTool(request, signal, session) {
        assert.notEqual(session, sessions[0]);
        assert.deepEqual(await session.listDir({ path: '.' }), []);
      },
    });
    assert.deepEqual(replay.events('beginTool'), original.events('beginTool'));
    assert.equal(replay.requests.length, 0);
  });

  test(api + ' releases the local session if a tool response fails', async () => {
    let bound;
    await run(api, {
      calls: [[local]], workspaceTools: [command], failed: true,
      async onTool(request, signal, session) {
        bound = session;
        throw Error('interrupted grant');
      },
    });
    assert.ok(bound);
    await assert.rejects(bound.listDir({ path: '.' }));
  });

  test(api + ' delivers a selected attachment by reference, never a path or replacement bytes', async () => {
    const call = { name: 'publish_artifact', id: 'file_copy', arguments: '{"input_ref":"selected"}' };
    const { events } = await run(api, { calls: [[call]] });
    assert.deepEqual(events('beginTool'), [
      { op: 'beginTool', name: call.name, callId: call.id, arguments: { input_ref: 'selected' } },
    ]);
    const invalid = await run(api, {
      calls: [[{ ...call, arguments: '{"input_ref":"selected","path":"elsewhere"}' }]], failed: true,
    });
    assert.equal(invalid.events('beginTool').length, 0);
  });

  test(api + ' sends remote calls straight to Workspace and reuses their identity on replay', async () => {
    const original = await run(api, { calls: [[save]] });
    const intent = { op: 'beginTool', callId: save.id, name: save.name, arguments: { title: 'draft' } };
    assert.deepEqual(original.events('beginTool'), [intent]);
    assert.equal(original.requests.length, 2);
    assert.match(JSON.stringify(original.requests[1]), /saved/);

    const replay = original.accepted.slice(0, 1);
    const resumed = await run(api, { replay });
    assert.deepEqual(resumed.events('beginTool'), [intent]);
    assert.deepEqual(resumed.requests, original.requests.slice(1));

    const revoked = await run(api, { replay, workspaceTools: [], failed: true });
    assert.equal(revoked.events('beginTool').length, 0);
    assert.equal(revoked.requests.length, 0);
  });

  test(api + ' resumes a question and includes a supplement once, also during replay', async () => {
    const question = { name: 'request_user_input', id: 'choose', arguments: '{"question":"Which?","options":["A","B"]}' };
    const waiting = await run(api, { calls: [[question]], controls: { request_user_input: { waiting: true } }, failed: true });
    assert.equal(waiting.requests.length, 1);
    assert.equal(waiting.events('continue').length, 0);
    const extra = [{ role: 'user', content: 'addendum' }];
    const controls = { request_user_input: { result: 'chosen A' } };
    const answered = await run(api, { replay: waiting.accepted, controls, additions: [extra] });
    assert.equal(answered.requests.length, 2);
    assert.match(JSON.stringify(answered.requests[0]), /chosen A/);
    assert.equal(JSON.stringify(answered.requests[1]).split('addendum').length, 2);
    const resumed = await run(api, { replay: [...waiting.accepted, ...answered.accepted], controls, additions: [extra] });
    assert.equal(resumed.requests.length, 0);
    assert.equal(resumed.events('reserve').length, 0);
  });
}

test('same-name remote calls keep their own Workspace identities', async () => {
  const calls = [[save, { ...save, id: 'provider_43' }]];
  const result = await run(chat, { calls });
  assert.deepEqual(result.events('beginTool').map(item => item.callId), ['provider_42', 'provider_43']);
});

test('child tasks use the original arguments and invalid siblings prevent the whole batch', async () => {
  const args = { description: 'Summarize', prompt: 'Summarize the input.' };
  const spawn = { name: 'spawn_agent', id: 'launch', arguments: JSON.stringify(args) };
  const good = await run(chat, { calls: [[spawn]], workspaceTools: [] });
  assert.deepEqual(good.events('beginTool'), [{ op: 'beginTool', name: spawn.name, callId: spawn.id, arguments: args }]);
  const bad = { name: 'wait_agent', id: 'wait', arguments: '{"task_id":"typo"}' };
  for (const invalid of [bad, save]) {
    const denied = await run(chat, { calls: [[spawn, invalid]], workspaceTools: [], failed: true });
    assert.equal(denied.events('beginTool').length, 0);
    assert.equal(denied.events('settle')[0].status, 'error');
  }
  const child = await run(chat, { calls: [[spawn]], tools: false, failed: true });
  assert.equal(child.events('beginTool').length, 0);
  const collision = await run(chat, { workspaceTools: [{ ...write, name: 'list_agents' }], failed: true });
  assert.equal(collision.requests.length, 0);
});

test('a tools-disabled parent still consumes queued input once', async () => {
  const extra = [{ role: 'user', content: 'addendum' }];
  const result = await run(chat, { tools: false, workspaceTools: [], additions: [extra] });
  assert.equal(result.requests.length, 2);
  assert.equal(JSON.stringify(result.requests[1]).split('addendum').length, 2);
});

test('Messages keeps adjacent text blocks together in the final answer and on replay', async () => {
  const replyFrames = frames(messages);
  replyFrames.splice(-2, 0,
    { type: 'content_block_start', index: 1, content_block: { type: 'text', text: '' } },
    { type: 'content_block_delta', index: 1, delta: { type: 'text_delta', text: ' answer' } },
    { type: 'content_block_stop', index: 1 },
  );
  const original = await run(messages, { replyFrames });
  const resumed = await run(messages, { replay: original.accepted });
  assert.equal(resumed.requests.length, 0);
  for (const turn of [original, resumed]) {
    assert.deepEqual(turn.events('continue'), [{ op: 'continue', finalOutput: 'final answer' }]);
  }
});

test('a transport failure cancels sibling dispatch without a run-level abort', { timeout: 5000 }, async () => {
  const pending = Promise.withResolvers();
  let sibling;
  const result = await run(chat, {
    calls: [[save, { ...save, id: 'queued' }]], failed: true,
    async onTool(call, signal) {
      if (call.callId === save.id) {
        await pending.promise;
        throw Error('Host channel closed');
      }
      sibling = signal;
      pending.resolve();
      await new Promise(resolve => setImmediate(resolve));
    },
  });
  assert.equal(sibling.aborted, true);
  assert.equal(result.requests.length, 1);
  assert.equal(result.events('settle').length, 1);
});
