import { workspace } from './local-backend.js';
import { SandboxManager } from '@anthropic-ai/sandbox-runtime';
import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { constants } from 'node:fs';
import { access, lstat, mkdir, open, readFile, readdir, rename, unlink } from 'node:fs/promises';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { isDeepStrictEqual } from 'node:util';
import { z } from 'zod';
import { bytesLimit, type processResult, type reply, request, type stdio } from './srt-protocol.js';

const root = process.env.WORKSPACE_LOCAL_ROOT;
if (!root || process.pid !== 1 || !process.getuid?.()) throw Error('Expected isolated local manager');
const status = await readFile('/proc/self/status', 'utf8');
if (!/^NoNewPrivs:\s+1$/m.test(status) || /^Cap(?:Eff|Prm|Inh|Amb):\s+0*[1-9a-f]/im.test(status)) {
  throw Error('Expected unprivileged local manager');
}
const bin = root + '/deps/usr/bin';
const lib = root + '/deps/usr/lib/x86_64-linux-gnu';
const helper = fileURLToPath(new URL('../vendor/seccomp/x64/apply-seccomp',
  import.meta.resolve('@anthropic-ai/sandbox-runtime')));
const env = {
  HOME: '/nonexistent', TMPDIR: workspace, PATH: root + '/python/bin:/usr/bin:/bin',
  LD_LIBRARY_PATH: root + '/python/lib:' + lib, LANG: 'C.UTF-8',
};

function send(event: z.infer<typeof reply>) {
  process.stdout.write(JSON.stringify(event) + '\n');
}

async function put(name: string, data: string) {
  const bytes = Buffer.from(data, 'base64');
  if (bytes.length > bytesLimit) throw Error('File too large');
  const current = await lstat(name).catch(error => {
    if (error.code !== 'ENOENT') throw error;
  });
  if (current && (!current.isFile() || current.nlink !== 1)) throw Error('Not a single file');
  const temp = '/tmp/' + randomUUID();
  const file = await open(temp, 'wx', 0o600);
  try {
    await file.writeFile(bytes);
    await rename(temp, name);
    return null;
  } catch (error) {
    await unlink(temp);
    throw error;
  } finally {
    await file.close();
  }
}

async function get(name: string) {
  const file = await open(name, constants.O_NOFOLLOW | constants.O_NONBLOCK | constants.O_RDONLY);
  try {
    const info = await file.stat();
    if (!info.isFile() || info.nlink !== 1 || info.size > bytesLimit) throw Error('File unavailable');
    return await file.readFile('base64');
  } finally {
    await file.close();
  }
}

const input = createInterface({ input: process.stdin });
// EOF must end the PID namespace even while a command is running.
input.once('close', () => process.exit(0));
// The Worker has a 120-second budget plus 15 seconds for cleanup.
setTimeout(() => process.exit(1), 135_000).unref();
const lines = input[Symbol.asyncIterator]();

async function invoke(action: z.infer<typeof stdio>, command: string, args: string[]) {
  const { MCPServerStdio } = await import('@openai/agents');
  const server = new MCPServerStdio({ command, args, env, timeout: action.timeoutMs, errorFunction: null });
  try {
    await server.connect();
    const matches = (await server.listTools()).filter(tool => tool.name === action.name);
    const denial = { status: 'denied', text: '' };
    if (matches.length !== 1 || !isDeepStrictEqual(matches[0].inputSchema, action.inputSchema)
        || matches[0].description?.trim() !== action.description.trim()) return denial;
    send({ kind: 'authorize' });
    if ((await lines.next()).value !== 'true') return denial;
    const result = await server.callToolResult(action.name, action.arguments, {
      'centaeris.dev/operationId': action.operationId,
    });
    const text = result.structuredContent !== undefined ? JSON.stringify(result.structuredContent)
      : result.content.filter(c => c.type === 'text').map(c => c.text).join('\n');
    if (Buffer.byteLength(text) > 64 * 1024) throw Error('Output limit');
    return { status: result.isError ? 'failed' : 'success', text };
  } finally {
    await server.close();
  }
}

function execute(command: string, args: string[], stdin?: string) {
  return new Promise<z.infer<typeof processResult>>((resolve, reject) => {
    const child = execFile(command, args, {
      env, maxBuffer: stdin === undefined ? 512 * 1024 : 64 * 1024,
      encoding: 'utf8', killSignal: 'SIGKILL',
    }, (error, stdout, stderr) => {
      if (error && (typeof error.code !== 'number' || error.killed)) return reject(error);
      resolve({ stdout, stderr, exitCode: Number(error?.code ?? 0) });
    });
    const first = () => {
      child.stdout?.off('data', first);
      child.stderr?.off('data', first);
      send({ kind: 'output' });
    };
    child.stdout?.once('data', first);
    child.stderr?.once('data', first);
    child.stdin?.on('error', reject);
    child.stdin?.end(stdin);
  });
}

async function dispatch(message: z.infer<typeof request>) {
  switch (message.kind) {
    case 'ready': return (await readFile('/proc/self/cgroup', 'utf8')).trim().replace(/^0::/, '');
    case 'put': return put(message.name, message.data);
    case 'get': return get(message.name);
    case 'list': {
      const names: string[] = [];
      for (const entry of await readdir(workspace, { withFileTypes: true })) {
        if (entry.isFile() && (await lstat(entry.name)).nlink === 1) names.push(entry.name);
      }
      return names.sort();
    }
  }
  const command = message.kind === 'exec' ? message.command
    : [message.program, ...message.args].map(arg => "'" + arg.replaceAll("'", "'\\''") + "'").join(' ');
  const { argv } = await SandboxManager.wrapWithSandboxArgv(command, '/bin/bash', undefined, undefined, workspace);
  try {
    return message.kind === 'stdio' ? await invoke(message, argv[0], argv.slice(1))
      : await execute(argv[0], argv.slice(1), message.kind === 'hook' ? message.stdin : undefined);
  } finally {
    SandboxManager.cleanupAfterCommand();
  }
}

for (const path of [helper, bin + '/bwrap', bin + '/socat', bin + '/rg', root + '/python/bin/python3']) {
  await access(path, constants.X_OK);
}
await mkdir(workspace, { mode: 0o700 });
process.chdir(workspace);
process.env.LD_LIBRARY_PATH = lib;
await SandboxManager.initialize({
  bwrapPath: bin + '/bwrap', socatPath: bin + '/socat',
  seccomp: { applyPath: helper }, ripgrep: { command: bin + '/rg' },
  network: { allowedDomains: [], deniedDomains: [], strictAllowlist: true, allowAllUnixSockets: false },
  filesystem: {
    denyRead: ['/'], allowRead: ['/usr/bin', '/usr/lib', '/usr/lib64', '/etc/ld.so.cache',
      helper, bin + '/socat', root + '/python', lib, workspace],
    allowWrite: [workspace], denyWrite: ['/tmp/claude'],
  },
});
for await (const line of lines) {
  try {
    send({ kind: 'result', value: await dispatch(request.parse(JSON.parse(line))) });
  } catch {
    send({ kind: 'error' });
  }
}
