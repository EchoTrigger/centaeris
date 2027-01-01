import assert from 'node:assert/strict';
import { existsSync, statSync } from 'node:fs';
import { SrtBackend } from '/app/packages/workspace/agent-worker/dist/srt.js';

const socket = '/run/centaeris-local/worker.sock';
assert.equal(process.env.WORKSPACE_LOCAL_SOCKET, socket);
assert.ok(statSync(socket).isSocket());
assert.ok(!existsSync('/var/run/docker.sock'));
const guest = new SrtBackend({
  cpuMillis: 1000, memoryBytes: 512 * 1024 ** 2, pidsLimit: 256, workspaceBytes: 32 * 1024 ** 2,
});
const signal = AbortSignal.timeout(30_000);
try {
  await guest.start(signal);
  const result = await guest.exec(
    'python3 -c "from openpyxl import Workbook, load_workbook; w=Workbook(); w.active[\'A1\']=12; w.save(\'test.xlsx\'); print(load_workbook(\'test.xlsx\').active[\'A1\'].value)"',
    signal,
  );
  assert.equal(result.exitCode, 0);
  assert.equal(result.stdout.trim(), '12');
} finally {
  await guest.close();
}
console.log('verified');
