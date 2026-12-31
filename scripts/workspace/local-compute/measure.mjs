// Run on the isolated Linux host after building @centaeris/agent-worker.
import { strict as assert } from 'node:assert';
import { readFile, stat } from 'node:fs/promises';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { createHash, randomUUID } from 'node:crypto';
import { localClient } from '../../../packages/workspace/agent-worker/dist/local-client.js';
import { RunscBackend } from '../../../packages/workspace/agent-worker/dist/runsc.js';
import { calculateCommand, createWorkbook, verifyResult } from './workload.mjs';

const limits = { cpuMillis: 1000, memoryBytes: 512 * 1024 ** 2, pidsLimit: 256, workspaceBytes: 32 * 1024 ** 2 };
const [image, source, count = '30'] = process.argv.slice(2);
const input = source ? await readFile(source) : createWorkbook();
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const sample = { input: sha(input), limits, image };
const now = () => performance.now();
const put = (session, path, content) => session.materializeEntry({ path, entry: { type: 'file', content } });
const get = (session, path) => session.readFile({ path });
const backends = { runsc: () => new RunscBackend(image, limits) };
if (process.env.LOCAL_SRT_ROOT) {
  const { SrtBackend } = await import('./srt.mjs');
  backends.srt = () => new SrtBackend(limits);
}
const names = Object.keys(backends);
assert.ok(Number.isInteger(+count) && +count > 0 && +count <= 1000);
console.log(JSON.stringify({ ...sample, names, count: +count }));

// Isolate the storage handoff from provider time. Real Workspace delivery is verified separately.
const published = new Map();
const server = createServer((request, response) => {
  const entry = published.get(request.url);
  if (!entry || request.headers.authorization !== entry.token) return response.writeHead(403).end();
  response.end(entry.bytes);
});
server.listen(0, '127.0.0.1');
await once(server, 'listening');
server.unref();

async function download(bytes) {
  const path = '/' + randomUUID();
  const token = randomUUID();
  published.set(path, { bytes, token });
  try {
    const result = await fetch('http://127.0.0.1:' + server.address().port + path, { headers: { authorization: token } });
    assert.equal(result.status, 200);
    return Buffer.from(await result.arrayBuffer());
  } finally {
    published.delete(path);
  }
}

async function measure(name, pair) {
  const signal = AbortSignal.timeout(60_000);
  let backend;
  let timings = {};
  const client = localClient(() => {
    assert.equal(backend, undefined);
    return backend = backends[name]();
  }, signal, (key, elapsed) => { timings[key] = elapsed; });
  const begin = now();
  const session = await client.create();
  timings.session = now() - begin;
  const rows = [];
  let group;
  try {
    await put(session, 'input.xlsx', input);
    assert.equal(sha(await get(session, 'input.xlsx')), sample.input);
    assert.equal((await session.listDir({ path: '.' })).length, 1);
    assert.equal(backend, undefined);
    for (const temperature of ['cold', 'warm']) {
      if (temperature === 'warm') timings = {};
      const row = { name, pair, temperature, timings };
      rows.push(row);
      const start = now();
      const result = await session.exec({ cmd: calculateCommand });
      timings.firstCommand = now() - start;
      assert.equal(result.exitCode, 0, result.stderr.slice(0, 200));
      const transfer = now();
      const csv = await download(await get(session, 'report.csv'));
      assert.equal(Buffer.from(csv).toString().trim(), '类别,金额\n材料费,435\n交通费,613');
      timings.delivery = now() - transfer;
      timings.firstDownload = now() - start;
      const output = await download(await get(session, 'result.bin'));
      const expected = verifyResult(input, csv, output);
      assert.deepEqual(JSON.parse(result.stdout), expected);
      timings.endToEnd = now() - start;
      group = backend.cgroupPath;
      row.peakBytes = Number(await readFile(group + '/memory.peak', 'utf8'));
      assert.ok(row.peakBytes > 0);
    }
  } finally {
    await session.close();
  }
  if (group) {
    await assert.rejects(stat(group), { code: 'ENOENT' });
  }
  for (const row of rows) console.log(JSON.stringify(row));
}

let failed = false;
for (let pair = 0; pair < Number(count); pair++) {
  for (const name of pair % 2 ? [...names].reverse() : names) {
    try { await measure(name, pair); }
    catch (error) {
      failed = true;
      console.log(JSON.stringify({ name, pair, error: String(error).slice(0, 400) }));
    }
  }
  if (failed) break;
}
server.close();
if (failed) process.exitCode = 1;
