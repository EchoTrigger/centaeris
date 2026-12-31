import assert from 'node:assert/strict';
import test from 'node:test';
import { localClient } from '../dist/local-client.js';

function setup() {
  let allocations = 0;
  let closes = 0;
  const files = new Map();
  const client = localClient(() => ({
    async start() { allocations++; },
    async put(name, data) { files.set(name, data); },
    async get(name) { return files.get(name); },
    async list() { return [...files.keys()]; },
    async exec(cmd) { return { stdout: cmd, stderr: '', exitCode: 0 }; },
    async close() { closes++; },
  }), new AbortController().signal);
  return { client, counts: () => [allocations, closes] };
}

test('session, authorized bytes and resume do not allocate or revive compute', async () => {
  const { client, counts } = setup();
  const session = await client.create();
  const bytes = Uint8Array.of(0, 255);
  await session.materializeEntry({ path: 'book.xlsx', entry: { type: 'file', content: bytes } });
  bytes.fill(9);
  assert.deepEqual(await session.readFile({ path: session.state.manifest.root + '/book.xlsx' }), Uint8Array.of(0, 255));
  const resumed = await client.resume(session.state);
  assert.deepEqual(await resumed.listDir({ path: '.' }), []);
  await resumed.close();
  assert.deepEqual(counts(), [0, 0]);
  await Promise.all([session.exec({ cmd: 'one' }), session.execCommand({ cmd: 'two' })]);
  assert.deepEqual(await session.readFile({ path: 'book.xlsx' }), Uint8Array.of(0, 255));
  await session.close();
  await session.close();
  await assert.rejects(session.exec({ cmd: 'late' }));
  assert.deepEqual(counts(), [1, 1]);
});

test('unsupported host file references, workspace escapes and user switches fail before allocation', async () => {
  const { client, counts } = setup();
  const session = await client.create();
  await assert.rejects(session.materializeEntry({ path: 'x', entry: { type: 'local_file', src: 'host' } }));
  await assert.rejects(session.readFile({ path: session.state.manifest.root + '/../x' }));
  await assert.rejects(session.exec({ cmd: 'test', runAs: 'other' }));
  assert.deepEqual(counts(), [0, 0]);
});
