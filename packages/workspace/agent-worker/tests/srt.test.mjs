import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { existsSync } from 'node:fs';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, test } from 'node:test';
import { SrtBackend } from '../dist/srt.js';

const limits = { cpuMillis: 1000, memoryBytes: 512 * 1024 ** 2, pidsLimit: 256, workspaceBytes: 32 * 1024 ** 2 };

test('local compute requires explicit resource bounds and a fixed network policy', () => {
  for (const key of Object.keys(limits)) {
    assert.throws(() => new SrtBackend({ ...limits, [key]: -1 }));
  }
  assert.throws(() => new SrtBackend({ ...limits, network: 'host' }));
});

test('a cancelled allocation neither starts a guest nor enables host execution', async () => {
  const guest = new SrtBackend(limits);
  await assert.rejects(guest.start(AbortSignal.abort()), { name: 'AbortError' });
  assert.throws(() => guest.cgroupPath);
  await assert.rejects(guest.exec('pwd', new AbortController().signal));
  await guest.close();
  await assert.rejects(guest.start(new AbortController().signal));
});

const root = process.env.WORKSPACE_LOCAL_ROOT;
async function withSocket(t) {
  const dir = await mkdtemp(join(tmpdir(), 'local-'));
  const socket = join(dir, 'worker.sock');
  const previous = process.env.WORKSPACE_LOCAL_SOCKET;
  delete process.env.WORKSPACE_LOCAL_ROOT;
  process.env.WORKSPACE_LOCAL_SOCKET = socket;
  t.after(async () => {
    if (root) process.env.WORKSPACE_LOCAL_ROOT = root;
    if (previous) process.env.WORKSPACE_LOCAL_SOCKET = previous;
    else delete process.env.WORKSPACE_LOCAL_SOCKET;
    await rm(dir, { recursive: true, force: true });
  });
  return socket;
}

test('an unavailable host never falls back to execution in the Worker', async t => {
  await withSocket(t);
  const guest = new SrtBackend(limits);
  await assert.rejects(guest.start(AbortSignal.timeout(3000)));
  await guest.close();
  await assert.rejects(guest.list());
});

describe('Linux SRT', { skip: root ? false : 'Requires a Linux sandbox host and WORKSPACE_LOCAL_ROOT' }, () => {
  test('a socket-activated manager serves a single isolated Run', async t => {
    const path = await withSocket(t);
    const host = spawn('/usr/bin/systemd-socket-activate', [
      '--listen=' + path, '--inetd', '--accept', '--setenv=WORKSPACE_LOCAL_ROOT=' + root,
      process.execPath, new URL('../dist/srt-host.js', import.meta.url).pathname,
    ], { stdio: ['ignore', 'ignore', 'pipe'] });
    const guest = new SrtBackend(limits);
    try {
      await once(host.stderr, 'data');
      const signal = AbortSignal.timeout(15_000);
      await guest.start(signal);
      await guest.put('input', Buffer.from('abc'));
      const result = await guest.exec('cat input > copy', signal);
      assert.equal(result.exitCode, 0);
      assert.equal((await guest.get('copy')).toString(), 'abc');
      const abort = new AbortController();
      await assert.rejects(guest.exec('echo started; sleep 60',
        AbortSignal.any([signal, abort.signal]), () => abort.abort()), { name: 'AbortError' });
      assert.equal(signal.aborted, false);
    } finally {
      await guest.close();
      host.kill();
    }
  });

  async function allocate(t, limitsOverride = {}) {
    const bounds = { ...limits, ...limitsOverride };
    const guest = new SrtBackend(bounds);
    t.after(() => guest.close());
    await guest.start(AbortSignal.timeout(15_000));
    const group = guest.cgroupPath;
    const value = async name => (await readFile(group + '/' + name, 'utf8')).trim();
    const [quota, period] = (await value('cpu.max')).split(' ').map(Number);
    assert.equal(quota * 1000 / period, bounds.cpuMillis);
    assert.equal(Number(await value('memory.max')), bounds.memoryBytes);
    assert.equal(Number(await value('memory.swap.max')), 0);
    assert.equal(Number(await value('pids.max')), bounds.pidsLimit);
    return guest;
  }

  async function assertReleased(group, pids = []) {
    const gone = () => !existsSync(group) && pids.every(pid => !existsSync('/proc/' + pid));
    const deadline = performance.now() + 5_000;
    while (!gone() && performance.now() < deadline) await delay(50);
    assert.equal(existsSync(group), false);
    for (const pid of pids) assert.equal(existsSync('/proc/' + pid), false);
  }

  test('missing toolchains fail closed and concurrent close cancels allocation', async () => {
    process.env.WORKSPACE_LOCAL_ROOT = '/nonexistent';
    try {
      const missing = new SrtBackend(limits);
      await assert.rejects(missing.start(AbortSignal.timeout(10_000)));
      await missing.close();
      assert.throws(() => missing.cgroupPath);
    } finally {
      process.env.WORKSPACE_LOCAL_ROOT = root;
    }
    const guest = new SrtBackend(limits);
    const starting = guest.start(AbortSignal.timeout(10_000));
    await Promise.all([assert.rejects(starting), guest.close(), guest.close()]);
    assert.throws(() => guest.cgroupPath);
  });

  test('timing out a command hook also reaps its sleeping child', async t => {
    const guest = await allocate(t);
    const group = guest.cgroupPath;
    await assert.rejects(
      guest.hook('bash', ['-c', 'cat >/dev/null; sleep 120 & wait'], '{}', AbortSignal.timeout(1_000)),
      { name: 'TimeoutError' },
    );
    await assertReleased(group);
  });

  test('SIGKILL of the owning Worker reaps the guest and its command tree', async t => {
    const module = new URL('../dist/srt.js', import.meta.url);
    const script = `
      import { SrtBackend } from ${JSON.stringify(module.href)};
      const guest = new SrtBackend(${JSON.stringify(limits)});
      const signal = AbortSignal.timeout(60_000);
      await guest.start(signal);
      const check = await guest.exec('env', signal);
      if (check.exitCode !== 0 || check.stdout.includes('synthetic')) throw Error('Unexpected environment');
      await guest.exec('sleep 120 & echo running; wait', signal, () => {
        process.send({ group: guest.cgroupPath });
      });
    `;
    const worker = spawn(process.execPath, ['--input-type=module', '-e', script], {
      env: { WORKSPACE_LOCAL_ROOT: root, XDG_RUNTIME_DIR: process.env.XDG_RUNTIME_DIR,
        DBUS_SESSION_BUS_ADDRESS: process.env.DBUS_SESSION_BUS_ADDRESS,
        OPENAI_API_KEY: 'synthetic', DATABASE_URL: 'synthetic', AWS_SECRET_ACCESS_KEY: 'synthetic' },
      stdio: ['ignore', 'ignore', 'inherit', 'ipc'],
    });
    t.after(() => worker.kill('SIGKILL'));
    const [{ group }] = await once(worker, 'message', { signal: AbortSignal.timeout(15_000) });
    const pids = (await readFile(group + '/cgroup.procs', 'utf8')).match(/\d+/g) ?? [];
    assert.ok(pids.length > 0);
    const exited = once(worker, 'exit');
    worker.kill('SIGKILL');
    assert.deepEqual(await exited, [null, 'SIGKILL']);
    await assertReleased(group, pids);
  });

  test('SRT confines files, limits the guest, and reaps all children on cancellation', async t => {
    const guest = await allocate(t);
    const control = new AbortController();
    const { signal } = control;
    const cgroup = guest.cgroupPath;
    assert.equal(existsSync(cgroup), true);
    const input = Buffer.from([0, 255, 127, 10, 0]);
    await guest.put('one file.bin', input);
    assert.deepEqual(await guest.get('one file.bin'), input);
    await guest.put('one file.bin', Buffer.from('new version'));
    assert.deepEqual(await guest.get('one file.bin'), Buffer.from('new version'));
    assert.deepEqual(await guest.list(), ['one file.bin']);
    for (const name of ['..', '../other', '/other', 'sub/file', 'x\\file', 'x\n']) {
      await assert.rejects(guest.put(name, input));
      await assert.rejects(guest.get(name));
    }
    const result = await guest.exec('id -u; pwd; ln -s /etc/hosts bad; echo msg >&2; exit 7', signal);
    assert.deepEqual(result, { stdout: process.getuid() + '\n/tmp/workspace\n', stderr: 'msg\n', exitCode: 7 });
    await assert.rejects(guest.get('bad'));
    await assert.rejects(guest.put('bad', input));
    assert.deepEqual(await guest.list(), ['one file.bin']);
    const links = await guest.exec('ln "one file.bin" hard && mkfifo pipe', signal);
    assert.equal(links.exitCode, 0, links.stderr);
    for (const name of ['hard', 'pipe']) {
      await assert.rejects(guest.get(name));
      await assert.rejects(guest.put(name, input));
    }
    const abort = () => control.abort();
    await assert.rejects(guest.exec('sleep 120 & echo ready; wait', AbortSignal.any([
      signal, AbortSignal.timeout(10_000),
    ]), abort), { name: 'AbortError' });
    assert.equal(signal.aborted, true);
    await guest.close();
    await assertReleased(cgroup);
  });

  test('oversized files cannot replace an input or leave the guest', async t => {
    const guest = await allocate(t, { workspaceBytes: 64 * 1024 ** 2 });
    const input = Buffer.from('original');
    await guest.put('input', input);
    await assert.rejects(guest.put('input', Buffer.alloc(32 * 1024 ** 2 + 1)));
    assert.deepEqual(await guest.get('input'), input);
    const result = await guest.exec('truncate -s 33554433 large', AbortSignal.timeout(10_000));
    assert.equal(result.exitCode, 0, result.stderr);
    await assert.rejects(guest.get('large'));
  });

  test('concurrent guests have private files, no network and bounded workspace storage', async t => {
    const [a, b] = await Promise.all([allocate(t), allocate(t)]);
    const groups = [a.cgroupPath, b.cgroupPath];
    assert.notEqual(groups[0], groups[1]);
    const one = Buffer.from([12, 0, 27, 32]);
    const two = Buffer.from([0, 6, 8, 255]);
    await Promise.all([a.put('data.bin', one), b.put('data.bin', two)]);
    await a.put('private.bin', two);
    assert.deepEqual(await Promise.all([a.get('data.bin'), b.get('data.bin')]), [one, two]);
    await assert.rejects(b.get('private.bin'));
    const check = `python3 -IS - <<'PY'
import errno, os, socket
from pathlib import Path
assert os.geteuid() == ${process.getuid()} != 0
assert os.getegid() == ${process.getgid()} != 0
assert set(os.getgroups()) <= {65534, os.getegid()}
try:
    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).close()
except OSError as error:
    assert error.errno in (errno.EPERM, errno.EACCES)
else:
    raise RuntimeError("Unix socket policy missing")
assert not Path('/proc/net/route').read_text().splitlines()[1:]
capacity = os.statvfs('.')
assert capacity.f_blocks * capacity.f_frsize == ${limits.workspaceBytes}
Path('copy.bin').write_bytes(Path('data.bin').read_bytes())
assert not os.path.exists('/var/run/docker.sock')
assert {name for _, name in socket.if_nameindex()} <= {'lo'}
assert not set(os.environ) & {'OPENAI_API_KEY', 'OPENCODE_GO_KEY', 'DATABASE_URL', 'AWS_SECRET_ACCESS_KEY'}
try:
    with open('full', 'wb', buffering=0) as f:
        for i in range(${limits.workspaceBytes / 1024 ** 2 + 1}):
            f.write(b'x' * 1024 ** 2)
except OSError as error:
    assert error.errno == errno.ENOSPC
else:
    raise RuntimeError("no workspace limit")
assert os.path.getsize("full") <= ${limits.workspaceBytes}
PY`;
    const result = await a.exec(check, AbortSignal.timeout(15_000));
    assert.equal(result.exitCode, 0, result.stderr);
    assert.deepEqual(await a.get('copy.bin'), one);
    await assert.rejects(b.get('copy.bin'));
    await a.close();
    await assertReleased(groups[0]);
    assert.deepEqual(await b.get('data.bin'), two);
    assert.deepEqual(await b.list(), ['data.bin']);
    await b.close();
    await assertReleased(groups[1]);
  });

  test('the CPU budget throttles a busy computation', async t => {
    const guest = await allocate(t, { cpuMillis: 250 });
    const result = await guest.exec('python3 -IS -c "import time; t=time.time()+1\nwhile time.time() < t: pass"', AbortSignal.timeout(10_000));
    assert.equal(result.exitCode, 0, result.stderr);
    assert.match(await readFile(guest.cgroupPath + '/cpu.stat', 'utf8'), /^nr_throttled [1-9]/m);
  });

  for (const [resource, budget, code] of [
    ['memory', { memoryBytes: 128 * 1024 ** 2 }, 'bytes = bytearray(160 * 1024 ** 2)'],
    ['pids', { pidsLimit: 96 }, 'import subprocess; children=[subprocess.Popen(["sleep","10"]) for _ in range(96)]'],
  ]) {
    test('SRT reclaims a guest exceeding its ' + resource + ' budget', async t => {
      const guest = await allocate(t, budget);
      const group = guest.cgroupPath;
      const command = `python3 -IS -c 'print("ready", flush=True); ${code}'`;
      const signal = AbortSignal.timeout(15_000);
      let started = false;
      const result = await guest.exec(command, signal, () => { started = true; }).catch(error => {
        if (signal.aborted || existsSync(group)) throw error;
      });
      assert.equal(started, true);
      if (result) {
        assert.notEqual(result.exitCode, 0);
        const events = await readFile(group + '/' + resource + '.events', 'utf8');
        assert.match(events, resource === 'memory' ? /^oom_kill [1-9]/m : /^max [1-9]/m);
      }
      await guest.close();
      await assertReleased(group);
    });
  }
});
