import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { createInterface } from 'node:readline';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const script = fileURLToPath(new URL('../dist/background.js', import.meta.url));

async function fixture(t, { localTransport = false } = {}) {
  const calls = [];
  const server = createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    calls.push({ path: request.url, headers: request.headers, body: body && JSON.parse(body) });
    response.setHeader('Content-Type', 'application/json');
    if (request.url.startsWith('/denied/')) {
      response.writeHead(401).end('{"error":{"message":"private-key"}}');
    } else if (request.url.startsWith('/redirect/')) {
      response.writeHead(307, { location: '/v1/models' }).end();
    } else if (request.url.startsWith('/bad/')) {
      response.end('{"data":[],"has_more":true}');
    } else if (request.url.startsWith('/timeout/')) {
      response.writeHead(408).end('{}');
    } else if (request.url.startsWith('/busy/')) {
      response.writeHead(429).end('{}');
    } else if (request.method === 'GET') {
      response.end(JSON.stringify({ data: [
        { id: 'model-a', display_name: 'Model A', context_window: 65536, max_output_tokens: 8192 },
        { id: 'retired', lifecycle: 'retired' }, { id: 'vector', type: 'embedding' },
        { id: 'speech', output_modalities: ['audio'] },
      ], last_id: 'next', has_more: !request.url.includes('?') }));
    } else if (calls.at(-1).body.stream) {
      response.writeHead(200, { 'Content-Type': 'text/event-stream' });
      response.flushHeaders(); // Health probes must not wait for generated text.
    } else if (request.url.endsWith('/messages')) {
      response.end(JSON.stringify({ stop_reason: 'end_turn', content: [{ type: 'text', text: '标题' }] }));
    } else if (request.url.endsWith('/responses')) {
      response.end(JSON.stringify({ object: 'response', status: 'completed', output: [
        { type: 'message', content: [{ type: 'output_text', text: '标题', annotations: [] }] },
      ] }));
    } else {
      response.end(JSON.stringify({ choices: [{ finish_reason: 'stop', message: { content: '标题' } }] }));
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const origin = 'http://127.0.0.1:' + server.address().port;
  // Exercise endpoint selection in the SDK client, then deliver every request to the local fixture.
  const preload = `const send = globalThis.fetch;
    globalThis.fetch = (url, init) => send('${origin}' + new URL(url).pathname, init);`;
  const args = localTransport ? ['--import', 'data:text/javascript,' + encodeURIComponent(preload), script] : [script];
  const child = spawn(process.execPath, args, { stdio: ['pipe', 'pipe', 'pipe'] });
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  let errors = '';
  child.stderr.on('data', data => { errors += data; });
  t.after(() => {
    child.kill();
    server.close();
    server.closeAllConnections();
    assert.doesNotMatch(errors, /private-key/);
  });
  async function send(request) {
    child.stdin.write(JSON.stringify({ apiKey: 'private-key', baseUrl: origin + '/v1', timeout: 3000, ...request }) + '\n');
    const { value } = await lines.next();
    assert.doesNotMatch(value, /private-key/);
    return JSON.parse(value);
  }
  assert.equal((await lines.next()).value, 'ready');
  return { send, calls, origin };
}

test('Jev refuses insecure routes, stale dispatch and oversized bodies before network I/O', async t => {
  const { send, calls } = await fixture(t);
  for (const options of [
    {}, { baseUrl: 'https://user@127.0.0.1' },
    { baseUrl: 'https://127.0.0.1', issuedAtMs: Date.now() - 1000 },
    { baseUrl: 'https://127.0.0.1', body: '大'.repeat(33 * 1024) },
  ]) {
    const result = await send({ operation: 'rerank', issuedAtMs: Date.now(), body: '{}', ...options });
    assert.deepEqual(result, { error: 'provider_request_rejected' });
  }
  assert.equal(calls.length, 0);
});

test('SDK listing, diagnosis and title requests remain separate for each API', { timeout: 20000 }, async t => {
  const { send, calls } = await fixture(t);
  for (const api of ['openai-completions', 'openai-responses', 'anthropic-messages']) {
    const listing = { operation: 'discover', api };
    assert.deepEqual(await send({ ...listing, cursor: null }), { models: [{ modelName: 'model-a', displayName: 'Model A', contextTokens: 65536, maxOutputTokens: 8192 }], cursor: 'next' });
    assert.deepEqual(await send({ ...listing, cursor: 'next' }), { models: [{ modelName: 'model-a', displayName: 'Model A', contextTokens: 65536, maxOutputTokens: 8192 }], cursor: null });
    const anthropic = api === 'anthropic-messages';
    assert.equal(calls.at(-1).path, anthropic ? '/v1/models?after_id=next' : '/v1/models?after=next');
    assert.equal(calls.at(-1).headers[anthropic ? 'x-api-key' : 'authorization'], anthropic ? 'private-key' : 'Bearer private-key');
    const model = { api, model: 'model-a', maxOutputTokens: 32, headers: { 'CommandCode-Session-Id': 'model-test:1' } };
    assert.deepEqual(await send({ ...model, operation: 'diagnostic' }), { status: 200 });
    assert.equal(calls.at(-1).headers['commandcode-session-id'], 'model-test:1');
    assert.deepEqual(await send({ ...model, operation: 'title', prompt: 'hello', thinkingMode: 'low',
      instructions: 'Summarize', headers: { 'CommandCode-Session-Id': 'session-a' } }), { title: '标题' });
    assert.equal(calls.at(-1).headers['commandcode-session-id'], 'session-a');
    assert.equal(calls.at(-1).body.tools, undefined);
    assert.equal(calls.at(-1).body.model, 'model-a');
  }
  assert.equal(calls.length, 12);
});

test('Chat title and diagnostic output limits follow the SDK endpoint contract', async t => {
  const { send, calls } = await fixture(t, { localTransport: true });
  for (const [baseUrl, official] of [
    ['https://api.openai.com/v1', true],
    ['https://api.openai.com:8443/v1', false],
    ['https://api.openai.com.example/v1', false],
  ]) {
    const model = { api: 'openai-completions', baseUrl, model: 'o3', maxOutputTokens: 1024, headers: {} };
    assert.deepEqual(await send({ ...model, operation: 'diagnostic' }), { status: 200 });
    assert.deepEqual(await send({ ...model, operation: 'title', prompt: 'hello', instructions: 'Summarize',
      thinkingMode: official ? 'high' : 'vendor-high' }), { title: '标题' });
    for (const { body } of calls.slice(-2)) {
      assert.equal(body.max_completion_tokens, official ? 1024 : undefined);
      assert.equal(body.max_tokens, official ? undefined : 1024);
    }
    assert.equal(calls.at(-1).body.reasoning_effort, official ? 'high' : 'vendor-high');
  }
});

test('model listing rejects redirects and malformed pages without retry or raw errors', async t => {
  const { send, calls, origin } = await fixture(t);
  for (const [path, error] of [['denied', 'unauthorized'], ['bad', 'invalid_response'],
    ['redirect', 'unavailable'], ['busy', 'unavailable']]) {
    const result = await send({ api: 'openai-responses', operation: 'discover', cursor: null, baseUrl: origin + '/' + path });
    assert.deepEqual(result, { error: 'model_discovery_' + error });
  }
  assert.equal(calls.length, 4);
});
test('diagnostics map SDK failures without retry or raw errors', async t => {
  const { send, calls, origin } = await fixture(t);
  for (const api of ['openai-completions', 'anthropic-messages']) {
    for (const [path, status, error] of [['denied', 401, 'provider_authentication_failed'],
      ['timeout', 408, 'provider_timeout'], ['busy', 429, 'provider_rate_limited']]) {
      const result = await send({ api, operation: 'diagnostic', headers: {}, model: 'model-a',
        maxOutputTokens: 32, baseUrl: origin + '/' + path });
      assert.deepEqual(result, { error, status });
    }
  }
  assert.equal(calls.length, 6);
});
