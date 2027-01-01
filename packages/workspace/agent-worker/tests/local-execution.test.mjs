import assert from 'node:assert/strict';
import test from 'node:test';
import { localClient, localGrant } from '../dist/local-client.js';

const limits = { cpuMillis: 1000, memoryBytes: 536870912, pidsLimit: 256, workspaceBytes: 33554432 };
const action = { kind: 'command', cmd: 'echo data > output.txt', outputFile: 'output.txt' };
const program = code => ({ program: 'python3', args: ['-I', '-c', code], timeoutMs: 5000 });
const allow = async () => true;
const invoke = (execution, options, authorize = allow) =>
  execution.perform(localGrant.parse({ limits, inputs: [], hooks: [], action, ...options }), authorize);

test('local grants cannot choose a host toolchain or bypass authorization', async t => {
  const execution = await localClient(new AbortController().signal).create();
  t.after(() => execution.close());
  for (const override of [{ image: 'sha256:' + '0'.repeat(64) }, { root: '/opt/tools' }]) {
    assert.throws(() => localGrant.parse({ action, limits, inputs: [], hooks: [], ...override }));
  }
  const result = await invoke(execution, {}, async () => false);
  assert.equal(result.status, 'denied');
});

const mcp = `
import json, os, sys
for line in sys.stdin:
    msg=json.loads(line)
    if 'id' not in msg: continue
    method=msg["method"]
    if method=="initialize":
        result={"protocolVersion":msg["params"]["protocolVersion"],"capabilities":{"tools":{}},"serverInfo":{"name":"local","version":"1"}}
    elif method=="tools/list":
        result={"tools":[{"name":"identity","description":"Identity","inputSchema":{"type":"object","properties":{}}}]}
    elif method=="tools/call":
        assert msg["params"]["_meta"]["centaeris.dev/operationId"]=="a"*64
        assert os.getcwd()=="/tmp/workspace"
        open("called", "w").close()
        result={"content":[{"type":"text","text":str(os.getuid())}]}
    else:
        raise RuntimeError(method)
    print(json.dumps({"jsonrpc":"2.0","id":msg["id"],"result":result}),flush=True)
`;

if (process.env.WORKSPACE_LOCAL_ROOT) {
  test('commands, hooks and SDK stdio stay inside the guest and return checked outputs', async t => {
    const execution = await localClient(AbortSignal.timeout(30_000)).create();
    t.after(() => execution.close());
    const hooks = ['PreToolUse', 'PostToolUse'].map(event => ({
      ...program('import json,sys,os; obj=json.load(sys.stdin); assert os.getuid()==' + process.getuid() + '; assert obj["event"]=="' + event + '"'),
      event, stdin: JSON.stringify({ event, payload: {} }),
    }));
    const blocked = { ...hooks[0], ...program('print(\'{"schema":"lifecycle_hook_result_v1","permissionDecision":"deny"}\')') };
    const denied = await invoke(execution, { hooks: [blocked] });
    assert.equal(denied.status, 'denied');
    let calls = 0;
    assert.equal((await invoke(execution, {}, async () => ++calls === 1)).status, 'denied');
    const cmd = 'test ! -e output.txt && echo data > output.txt';
    const file = await invoke(execution, { action: { ...action, cmd }, hooks });
    assert.equal(file.status, 'success');
    assert.equal(Buffer.from(file.output, 'base64').toString(), 'data\n');
    const stale = await invoke(execution, { action: { ...action, cmd: 'true' } });
    assert.equal(stale.status, 'failed');
    const marker = { ...hooks[0], ...program('open("pre-ran","w").close()') };
    calls = 0;
    const noFile = { ...action, cmd: 'true', outputFile: '' };
    assert.equal((await invoke(execution, { hooks: [marker], action: noFile }, async () => ++calls === 1)).status, 'denied');
    calls = 0;
    const post = { ...hooks[1], ...program('open("post-ran","w").close()') };
    assert.equal((await invoke(execution, { hooks: [post], action: noFile }, async () => ++calls < 3)).status, 'unknown');
    assert.equal((await invoke(execution, { action: { ...noFile, cmd: 'test ! -e pre-ran && test ! -e post-ran' } })).status, 'success');
    const stdio = { kind: 'stdio', ...program(mcp), name: 'identity', description: 'Identity',
      inputSchema: { type: 'object', properties: {} }, operationId: 'a'.repeat(64), arguments: {} };
    assert.equal((await invoke(execution, { action: { ...stdio, description: 'Changed' } })).status, 'denied');
    calls = 0;
    assert.equal((await invoke(execution, { action: stdio }, async () => ++calls < 3)).status, 'denied');
    assert.equal((await invoke(execution, { action: { ...noFile, cmd: 'test ! -e called' } })).status, 'success');
    assert.deepEqual(await invoke(execution, { action: stdio, hooks }), { status: 'success', text: String(process.getuid()) });
    assert.equal((await invoke(execution, { action: { ...noFile, cmd: 'test -f called' } })).status, 'success');
  });
}
