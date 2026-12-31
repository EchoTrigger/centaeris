import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import { RunscBackend } from '../dist/runsc.js';

const limits = { cpuMillis: 1000, memoryBytes: 512 * 1024 ** 2, pidsLimit: 256, workspaceBytes: 32 * 1024 ** 2 };
const image = 'sha256:' + 'a'.repeat(64);

test('local compute requires an immutable image and explicit resource bounds', () => {
  for (const ref of ['latest', '--privileged', 'sha256:abcd']) {
    assert.throws(() => new RunscBackend(ref, limits));
  }
  for (const key of Object.keys(limits)) {
    assert.throws(() => new RunscBackend(image, { ...limits, [key]: -1 }));
  }
  assert.throws(() => new RunscBackend(image, { ...limits, network: 'host' }));
});

test('a cancelled allocation neither starts a guest nor enables host execution', async () => {
  const guest = new RunscBackend(image, limits);
  await assert.rejects(guest.start(AbortSignal.abort()), { name: 'AbortError' });
  assert.throws(() => guest.cgroupPath, /inactive/);
  await assert.rejects(guest.exec('pwd', new AbortController().signal), /inactive/);
  await guest.close();
  await assert.rejects(guest.start(new AbortController().signal), /inactive/);
});

const runscImage = process.env.CENTAERIS_RUNSC_TEST_IMAGE;
if (runscImage) {
  async function allocate(t, limitsOverride = {}) {
    const bounds = { ...limits, ...limitsOverride };
    const guest = new RunscBackend(runscImage, bounds);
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

  test('runsc confines files, limits the guest, and reaps all children on cancellation', async t => {
    const guest = await allocate(t);
    const control = new AbortController();
    const { signal } = control;
    const cgroup = guest.cgroupPath;
    assert.equal(existsSync(cgroup), true);
    const input = Buffer.from([0, 255, 127, 10, 0]);
    await guest.put('one file.bin', input);
    assert.deepEqual(await guest.get('one file.bin'), input);
    assert.deepEqual(await guest.list(), ['one file.bin']);
    for (const name of ['..', '../other', '/other', 'sub/file', 'x\\file', 'x\n']) {
      await assert.rejects(guest.put(name, input));
      await assert.rejects(guest.get(name));
    }
    const result = await guest.exec('id -u; pwd; ln -s /etc/hosts bad; echo msg >&2; exit 7', signal);
    assert.deepEqual(result, { stdout: '1000\n/workspace\n', stderr: 'msg\n', exitCode: 7 });
    await assert.rejects(guest.get('bad'));
    await assert.rejects(guest.put('bad', input));
    assert.deepEqual(await guest.list(), ['one file.bin']);
    const abort = () => control.abort();
    await assert.rejects(guest.exec('sleep 120 & echo ready; wait', AbortSignal.any([
      signal, AbortSignal.timeout(10_000),
    ]), abort), { name: 'AbortError' });
    assert.equal(signal.aborted, true);
    await guest.close();
    assert.equal(existsSync(cgroup), false);
  });

  test('concurrent runsc guests have private files, no network and bounded workspace storage', async t => {
    const [a, b] = await Promise.all([allocate(t), allocate(t)]);
    const groups = [a.cgroupPath, b.cgroupPath];
    assert.notEqual(groups[0], groups[1]);
    const one = Buffer.from([12, 0, 27, 32]);
    const two = Buffer.from([0, 6, 8, 255]);
    await Promise.all([a.put('data.bin', one), b.put('data.bin', two), a.put('private.bin', two)]);
    assert.deepEqual(await Promise.all([a.get('data.bin'), b.get('data.bin')]), [one, two]);
    await assert.rejects(b.get('private.bin'));
    const check = `python3 -IS - <<'PY'
import errno, os, socket
assert os.geteuid() == 1000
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
    assert.deepEqual(await b.list(), ['data.bin']);
    await Promise.all([a.close(), b.close()]);
    for (const group of groups) assert.equal(existsSync(group), false);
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
    test('runsc reclaims a guest exceeding its ' + resource + ' budget', async t => {
      const guest = await allocate(t, budget);
      const group = guest.cgroupPath;
      const command = `python3 -IS -c '${code}'`;
      const result = await guest.exec(command, AbortSignal.timeout(15_000));
      assert.notEqual(result.exitCode, 0);
      await guest.close();
      assert.equal(existsSync(group), false);
    });
  }
}
