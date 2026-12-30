import assert from 'node:assert/strict';
import test from 'node:test';
import { mcp, mcpRequest } from '../dist/mcp.js';

const operationId = 'd'.repeat(64);
const tool = { name: 'write', description: 'Add a note.', inputSchema: { type: 'object' } };
const request = {
  operation: 'mcp', baseUrl: 'https://service.invalid/mcp', timeout: 2000, apiKey: 'synthetic',
  action: { kind: 'call', operationId, pinned: true, name: 'write', arguments: {}, directory: [tool] },
};

function peer(t, { tools = [tool], loseReply = false, text = 'saved', status, rpcCode, isError } = {}) {
  const writes = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(String(url), request.baseUrl);
    assert.equal(init.redirect, 'error');
    assert.equal(new Headers(init.headers).get('authorization'), 'Bearer synthetic');
    if (init.method !== 'POST') return new Response(null, { status: 405 });
    const { method, id, params } = JSON.parse(init.body);
    let result;
    if (method === 'server/discover') return new Response(null, { status: 405 });
    if (method === 'initialize') {
      result = { protocolVersion: params.protocolVersion, capabilities: { tools: {}, resources: {} },
        serverInfo: { name: 'notes', version: '1' } };
    } else if (method === 'notifications/initialized') return new Response(null, { status: 202 });
    else if (method === 'tools/list') result = { tools };
    else if (method === 'tools/call') {
      writes.push(params._meta['centaeris.dev/operationId']);
      if (loseReply) throw Error('connection lost');
      if (status) return new Response(text, { status, headers: { 'WWW-Authenticate': 'Bearer realm="notes"' } });
      if (rpcCode) return Response.json({ jsonrpc: '2.0', id, error: { code: rpcCode, message: text } });
      result = { content: [{ type: 'text', text }], isError };
    } else if (method === 'resources/templates/list') {
      result = { resourceTemplates: [{ name: 'operations', uriTemplate: 'centaeris://operations/{operationId}' }] };
    } else if (method === 'resources/read') {
      result = { contents: [{ uri: params.uri, text: 'saved' }] };
    } else assert.fail(method);
    return Response.json({ jsonrpc: '2.0', id, result });
  });
  return writes;
}

test('MCP uses authenticated Streamable HTTP and rechecks dispatch before a single write', async t => {
  const writes = peer(t);
  let checks = 0;
  const result = await mcp(mcpRequest.parse(request), async () => {
    assert.deepEqual(writes, []);
    checks++;
  });
  assert.deepEqual(result, { result: 'saved' });
  assert.equal(checks, 1);
  assert.deepEqual(writes, [operationId]);
});

test('MCP refuses a changed pinned tool before asking for a dispatch', async t => {
  const writes = peer(t, { tools: [{ ...tool, description: 'Different action' }] });
  await assert.rejects(mcp(request, assert.fail), /directory changed/);
  assert.deepEqual(writes, []);
});

for (const status of [401, 403]) {
  test('MCP returns only a denial for HTTP ' + status + ' and never repeats the write', async t => {
    const writes = peer(t, { status, text: 'private ' + request.apiKey });
    let checks = 0;
    assert.deepEqual(await mcp(request, async () => { checks++; }), { failure: 'denied' });
    assert.equal(checks, 1);
    assert.deepEqual(writes, [operationId]);
  });
}

for (const reason of [{ isError: true }, { rpcCode: -32601 }, { rpcCode: -32602 }]) {
  test('MCP reports a definitive tool failure without the remote error ' + JSON.stringify(reason), async t => {
    const writes = peer(t, { ...reason, text: 'private ' + request.apiKey });
    assert.deepEqual(await mcp(request, async () => {}), { failure: 'failed' });
    assert.deepEqual(writes, [operationId]);
  });
}

for (const reason of [{ status: 500 }, { rpcCode: -32603 }]) {
  test('MCP leaves the outcome unknown after a server error ' + JSON.stringify(reason), async t => {
    const writes = peer(t, reason);
    await assert.rejects(mcp(request, async () => {}));
    assert.deepEqual(writes, [operationId]);
  });
}

test('a lost reply only permits reading the matching operation resource', async t => {
  const writes = peer(t, { loseReply: true });
  await assert.rejects(mcp(request, async () => {}));
  const result = await mcp({ ...request, action: { kind: 'lookup', operationId } }, assert.fail);
  assert.deepEqual(result, { result: 'saved' });
  assert.deepEqual(writes, [operationId]);
});

test('a refused last dispatch check makes zero writes', async t => {
  const writes = peer(t);
  await assert.rejects(mcp(request, async () => { throw Error('denied'); }));
  assert.deepEqual(writes, []);
});

test('a remote server cannot echo its bearer credential into the session', async t => {
  const writes = peer(t, { text: 'Bearer ' + request.apiKey });
  await assert.rejects(mcp(request, async () => {}), /contained credentials/);
  assert.deepEqual(writes, [operationId]);
});
