import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import { runInput, reply } from '../dist/protocol.js';
import { execute } from '../dist/runner.js';
import { chat, responses, messages, frames, sse, upstream } from './upstream.mjs';

const write = {
  name: 'notes_write', description: 'Save a note',
  inputSchema: { type: 'object', properties: { title: { type: 'string' } }, required: ['title'] },
};
const save = { name: write.name, id: 'provider_42', arguments: '{"title":"draft"}' };
let send;
const server = await upstream((req, res, raw) => send(res, JSON.parse(raw)));
after(() => server.close());

async function run(api, { calls = [], replay = [], additions = [], controls = {},
  workspaceTools = [write], tools = true, failed = false } = {}) {
  const requests = [], log = [];
  send = (res, body) => {
    requests.push(body);
    sse(res, frames(api, calls.shift()));
  };
  const input = runInput.parse({
    op: 'run', id: 'example', api, model: 'fixture', headers: {}, baseUrl: server.direct + '/v1',
    thinkingMode: 'high', instructions: '', messages: [{ role: 'user', content: 'start' }],
    replay, tools, workspaceTools, maxOutputTokens: 512,
  });
  const exchange = async request => {
    log.push(request);
    const response = { op: 'reply', id: input.id, ok: true };
    if (request.op === 'reserve') response.apiKey = 'local-only';
    if (request.op === 'beginTool') Object.assign(response, controls[request.name] ?? { result: 'saved' });
    if (request.op === 'continue') response.messages = additions.shift();
    return reply.parse(response);
  };
  const execution = execute(input, exchange, new AbortController().signal);
  if (failed) await assert.rejects(execution);
  else await execution;
  const events = op => log.filter(item => item.op === op);
  const accepted = events('settle').filter(item => item.status === 'success').map(({ response }) => ({ response }));
  return { events, requests, accepted };
}

for (const api of [chat, responses, messages]) {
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
