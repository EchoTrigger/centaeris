import assert from 'node:assert/strict';
import test from 'node:test';
import { file } from '@openai/agents/sandbox';
import { localClient } from '../dist/local-client.js';

const limits = { cpuMillis: 1000, memoryBytes: 536870912, pidsLimit: 256, workspaceBytes: 33554432 };
const grant = (cmd, inputs = []) => ({
  limits, inputs, hooks: [], action: { kind: 'command', cmd, outputFile: '' },
});
const allow = async () => true;

function setup() {
  let allocations = 0;
  let closes = 0;
  const controller = new AbortController();
  const client = localClient(controller.signal, limits => ({
    limits, files: new Map(),
    async start() { allocations++; },
    async put(name, data) { this.files.set(name, data); },
    async get(name) { return this.files.get(name); },
    async list() { return [...this.files.keys()]; },
    async exec(cmd) { return { stdout: cmd, stderr: '', exitCode: 0 }; },
    async close() { closes++; },
  }));
  return { client, controller, counts: () => [allocations, closes] };
}

test('authorized inputs and fresh sessions do not allocate or revive compute', async () => {
  const { client, counts } = setup();
  const session = await client.create();
  const bytes = Uint8Array.of(0, 255);
  await session.materializeEntry({ path: 'book.xlsx', entry: file({ content: bytes }) });
  bytes.fill(9);
  assert.deepEqual(await session.readFile({ path: session.state.manifest.root + '/book.xlsx' }), Uint8Array.of(0, 255));
  const resumed = await client.create();
  assert.deepEqual(await resumed.listDir({ path: '.' }), []);
  await resumed.close();
  assert.deepEqual(counts(), [0, 0]);
  assert.equal((await session.perform(grant('denied'), async () => false)).status, 'denied');
  assert.deepEqual(counts(), [0, 0]);
  const results = await Promise.all([session.perform(grant('one'), allow), session.perform(grant('two'), allow)]);
  assert.deepEqual(results.map(result => JSON.parse(result.text).stdout), ['one', 'two']);
  assert.deepEqual(await session.readFile({ path: 'book.xlsx' }), Uint8Array.of(0, 255));
  await session.close();
  await session.close();
  await assert.rejects(session.exec({ cmd: 'late' }));
  assert.deepEqual(counts(), [1, 1]);
});

test('later grants stage fresh bytes only under the original bounds and close on cancellation', async () => {
  const { client, controller, counts } = setup();
  const session = await client.create();
  const first = grant('first', [{ name: 'input.xlsx', data: 'AQI=' }]);
  const next = grant('second', [{ name: 'input.xlsx', data: 'AwQ=' }]);
  assert.equal((await session.perform(first, allow)).status, 'success');
  const changed = { ...next, limits: { ...limits, cpuMillis: 2000 } };
  assert.equal((await session.perform(changed, allow)).status, 'denied');
  assert.deepEqual(await session.readFile({ path: 'input.xlsx' }), Uint8Array.of(1, 2));
  assert.equal((await session.perform(next, allow)).status, 'success');
  assert.deepEqual(await session.readFile({ path: 'input.xlsx' }), Uint8Array.of(3, 4));
  await assert.rejects(session.readFile({ path: 'input.xlsx', maxBytes: 1 }));
  controller.abort();
  assert.equal((await session.perform(next, allow)).status, 'failed');
  await session.close();
  assert.deepEqual(counts(), [1, 1]);
});

test('a failed allocation releases its instance and cannot silently relaunch on the same grant', async () => {
  const lifecycle = [];
  const client = localClient(new AbortController().signal, () => ({
    async start() { lifecycle.push('start'); throw Error('start failed'); },
    async close() { lifecycle.push('close'); },
  }));
  const session = await client.create();
  assert.equal((await session.perform(grant('first'), allow)).status, 'failed');
  assert.equal((await session.perform(grant('again'), allow)).status, 'failed');
  await session.close();
  assert.deepEqual(lifecycle, ['start', 'close']);
});

test('unsupported host file references, workspace escapes and user switches fail before allocation', async () => {
  const { client, counts } = setup();
  const session = await client.create();
  await assert.rejects(session.materializeEntry({ path: 'x', entry: { type: 'local_file', src: 'host' } }));
  await assert.rejects(session.readFile({ path: session.state.manifest.root + '/../x' }));
  await assert.rejects(session.exec({ cmd: 'test', runAs: 'other' }));
  assert.deepEqual(counts(), [0, 0]);
});
