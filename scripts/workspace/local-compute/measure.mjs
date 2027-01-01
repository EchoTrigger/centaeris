// Run on the isolated Linux host after building @centaeris/agent-worker.
import { strict as assert } from 'node:assert';
import { spawn } from 'node:child_process';
import { readFile, stat } from 'node:fs/promises';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { createHash, randomUUID } from 'node:crypto';
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import { capacity, measureCapacity } from './capacity.mjs';
import { calculateCommand, createWorkbook, verifyResult } from './workload.mjs';

const limits = { cpuMillis: 1000, memoryBytes: 512 * 1024 ** 2, pidsLimit: 256, workspaceBytes: 32 * 1024 ** 2 };
const names = ['runsc', 'srt'];
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const now = () => performance.now();
const get = (session, path) => session.readFile({ path });
const lines = input => createInterface({ input })[Symbol.asyncIterator]();

// Isolate the storage handoff from provider time. Real Workspace delivery is verified separately.
const published = new Map();
const server = createServer((request, response) => {
  const entry = published.get(request.url);
  if (!entry || request.headers.authorization !== entry.token) return response.writeHead(403).end();
  response.end(entry.bytes);
});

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

async function measureSession({ localClient, createBackend }, input, sessions, capacityRun) {
  const signal = AbortSignal.timeout(60_000);
  let backend;
  let timings = {};
  const client = localClient(signal, () => {
    assert.equal(backend, undefined);
    return backend = createBackend();
  }, (key, elapsed) => { timings[key] = elapsed; });
  const begin = now();
  const session = await client.create();
  timings.session = now() - begin;
  let group;
  sessions.push(async () => {
    await session.close();
    if (group) await assert.rejects(stat(group), { code: 'ENOENT' });
  });
  const inputs = [{ name: 'input.xlsx', data: input.toString('base64') }];
  assert.deepEqual(await session.listDir({ path: '.' }), []);
  assert.equal(backend, undefined);
  const rows = [];
  for (const temperature of ['cold', 'warm']) {
    if (temperature === 'warm') timings = {};
    const start = now();
    const outcome = await session.perform({
      limits, inputs: temperature === 'cold' ? inputs : [], hooks: [],
      action: { kind: 'command', cmd: calculateCommand(temperature), outputFile: '' },
    }, async () => true);
    timings.firstCommand = now() - start;
    assert.equal(outcome.status, 'success', outcome.text.slice(0, 200));
    const result = JSON.parse(outcome.text);
    assert.equal(result.exitCode, 0, result.stderr.slice(0, 200));
    const transfer = now();
    const csv = await download(await get(session, 'report-' + temperature + '.csv'));
    assert.equal(Buffer.from(csv).toString().trim(), '类别,金额\n材料费,435\n交通费,613');
    timings.delivery = now() - transfer;
    timings.firstDownload = now() - start;
    const output = await download(await get(session, 'result-' + temperature + '.bin'));
    const expected = verifyResult(input, csv, output);
    assert.deepEqual(JSON.parse(result.stdout), expected);
    timings.endToEnd = now() - start;
    assert.equal(sha(await get(session, 'input.xlsx')), sha(input));
    const files = await session.listDir({ path: '.' });
    assert.equal(files.filter(entry => entry.name === 'input.xlsx').length, 1);
    group = backend.cgroupPath;
    if (capacityRun) break;
    const cgroupPeakBytes = Number(await readFile(group + '/memory.peak', 'utf8'));
    assert.ok(cgroupPeakBytes > 0);
    rows.push({ temperature, timings, cgroupPeakBytes });
  }
  return rows;
}

async function settle(tasks) {
  const results = await Promise.allSettled(tasks);
  const error = results.find(r => r.status === 'rejected');
  if (error) throw error.reason;
  return results.map(r => r.value);
}

async function serve(name, image) {
  const { localClient } = await import('../../../packages/workspace/agent-worker/dist/local-client.js');
  let createBackend;
  if (name === 'srt') {
    assert.equal(process.getuid(), 1000);
    const { SrtBackend } = await import('../../../packages/workspace/agent-worker/dist/srt.js');
    createBackend = () => new SrtBackend(limits);
  } else {
    const { RunscBackend } = await import(pathToFileURL(process.env.RUNSC_MODULE));
    createBackend = () => new RunscBackend(image, limits);
  }
  const jobs = lines(process.stdin);
  const input = Buffer.from((await jobs.next()).value, 'base64');
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  console.log(sha(input));
  try {
    for await (const kind of jobs) {
      const sessions = [];
      const close = () => settle(sessions.map(fn => fn()));
      if (kind === 'capacity') {
        const run = () => settle(Array.from({ length: capacity.jobs }, () => measureSession({ localClient, createBackend }, input, sessions, true)));
        console.log(JSON.stringify([await measureCapacity(run, close)]));
      } else {
        let rows;
        try { rows = await measureSession({ localClient, createBackend }, input, sessions, false); }
        finally { await close(); }
        console.log(JSON.stringify(rows));
      }
    }
  } finally {
    server.close();
  }
}

function start(name, image, input) {
  const args = [process.execPath, process.argv[1], '--serve', name, image];
  const env = { PATH: '/usr/bin:/bin', LANG: 'C.UTF-8' };
  if (name === 'srt') {
    args.unshift('/usr/bin/setpriv', '--reuid=1000', '--regid=1000', '--clear-groups');
    Object.assign(env, { XDG_RUNTIME_DIR: '/run/user/1000', HOME: '/run/user/1000', WORKSPACE_LOCAL_ROOT: process.env.WORKSPACE_LOCAL_ROOT });
  } else {
    env.RUNSC_MODULE = process.env.RUNSC_MODULE;
  }
  const child = spawn(args[0], args.slice(1), { env, stdio: ['pipe', 'pipe', 'inherit'] });
  const replies = lines(child.stdout);
  const exited = once(child, 'close');
  child.stdin.write(input.toString('base64') + '\n');
  return {
    ready: async () => assert.equal((await replies.next()).value, sha(input)),
    async trial(kind) {
      child.stdin.write(kind + '\n');
      const reply = await replies.next();
      assert.ok(!reply.done, name + ' stopped before completing ' + kind);
      return JSON.parse(reply.value);
    },
    async close() {
      child.stdin.end();
      assert.deepEqual(await exited, [0, null]);
    },
  };
}

async function compare(image, source, count = '30', capacityPairs = '30') {
  assert.ok(process.env.RUNSC_MODULE && process.env.WORKSPACE_LOCAL_ROOT);
  assert.match(image, /^sha256:[0-9a-f]{64}$/);
  for (const n of [count, capacityPairs]) assert.ok(Number.isInteger(+n) && +n > 0 && +n <= 1000);
  const input = source ? await readFile(source) : createWorkbook();
  console.log(JSON.stringify({ input: sha(input), limits, image, names, count: +count, capacityPairs: +capacityPairs, capacity }));
  const arms = Object.fromEntries(names.map(name => [name, start(name, image, input)]));
  try {
    await Promise.all(names.map(name => arms[name].ready()));
    for (const [kind, repeats] of [['latency', +count], ['capacity', +capacityPairs]]) {
      for (let pair = 0; pair < repeats; pair++) {
        for (const name of pair % 2 ? [...names].reverse() : names) {
          try {
            for (const row of await arms[name].trial(kind)) console.log(JSON.stringify({ name, kind, pair, ...row }));
          } catch (error) {
            console.log(JSON.stringify({ name, kind, pair, error: String(error).slice(0, 400) }));
            throw error;
          }
        }
      }
    }
  } finally {
    await settle(names.map(name => arms[name].close()));
  }
}

if (process.argv[2] === '--serve') await serve(...process.argv.slice(3));
else await compare(...process.argv.slice(2));
