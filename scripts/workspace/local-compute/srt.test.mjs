import assert from 'node:assert/strict';
import { readFile, stat } from 'node:fs/promises';
import { test } from 'node:test';
import { SrtBackend } from './srt.mjs';

const limits = { cpuMillis: 1000, memoryBytes: 512 * 1024 ** 2, pidsLimit: 256, workspaceBytes: 32 * 1024 ** 2 };
const skip = process.env.LOCAL_SRT_ROOT ? false : 'Requires the isolated Linux comparison host';

test('SRT limits the whole service, separates workspaces, and reaps a cancelled tree', { skip }, async t => {
  const signal = AbortSignal.timeout(30_000);
  const a = new SrtBackend(limits);
  const b = new SrtBackend(limits);
  t.after(async () => { await Promise.all([a.close(), b.close()]); });
  await Promise.all([a.start(signal), b.start(signal)]);
  const read = async name => (await readFile(a.cgroupPath + '/' + name, 'utf8')).trim();
  const [quota, period] = (await read('cpu.max')).split(' ').map(Number);
  assert.equal(quota / period, limits.cpuMillis / 1000);
  assert.equal(+await read('memory.max'), limits.memoryBytes);
  assert.equal(+await read('memory.swap.max'), 0);
  assert.equal(+await read('pids.max'), limits.pidsLimit);

  const input = Buffer.from([0, 255, 10, 27]);
  await a.put('source.bin', input);
  await b.put('source.bin', Buffer.from('other tenant'));
  const result = await a.exec(`python3 -I -S - <<'PY'
import errno, os
from pathlib import Path

assert os.getuid() == os.getgid() == 1000
assert os.getgroups() == []
assert not Path('/proc/net/route').read_text().splitlines()[1:]
capacity = os.statvfs('.')
assert capacity.f_blocks * capacity.f_frsize == ${limits.workspaceBytes}
Path('output.bin').write_bytes(Path('source.bin').read_bytes())
Path('link').symlink_to('output.bin')
try:
    with open('too-large', 'wb') as out:
        for _ in range(33):
            out.write(bytes(1024 * 1024))
except OSError as e:
    assert e.errno == errno.ENOSPC
    Path('too-large').unlink()
else:
    raise AssertionError('workspace limit did not apply')
PY`, signal);
  assert.equal(result.exitCode, 0, result.stderr);
  assert.deepEqual(await a.get('output.bin'), input);
  await assert.rejects(a.get('link'));
  await assert.rejects(a.get('../source.bin'));
  assert.deepEqual(await b.list(), ['source.bin']);
  await assert.rejects(b.get('output.bin'));

  const controller = new AbortController();
  await assert.rejects(
    a.exec('sleep 30 & echo ready; wait', AbortSignal.any([signal, controller.signal]), () => controller.abort()),
    { name: 'AbortError' },
  );
  await a.close();
  await assert.rejects(stat(a.cgroupPath), { code: 'ENOENT' });
  assert.equal((await b.get('source.bin')).toString(), 'other tenant');
  await b.close();
  await assert.rejects(stat(b.cgroupPath), { code: 'ENOENT' });
});
