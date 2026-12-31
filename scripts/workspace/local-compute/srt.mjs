// Linux-only comparison adapter. Each session gets its own SRT manager, IPC pipes,
// private tmpfs and cgroup. The benchmark host supplies trusted, unpacked dependencies.
import { spawn, execFile } from 'node:child_process';
import { once } from 'node:events';
import { constants as fs } from 'node:fs';
import { mkdir, open, readdir, readFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const run = promisify(execFile);
const filename = fileURLToPath(import.meta.url);
const root = process.env.LOCAL_SRT_ROOT;
const workspace = '/tmp/workspace';

export class SrtBackend {
  #unit = 'local-srt-' + randomUUID() + '.service';
  cgroupPath = '/sys/fs/cgroup/system.slice/' + this.#unit;
  #process;
  #lines;
  #exit;
  #closing;
  #busy = false;

  constructor(limits) {
    this.limits = limits;
  }

  async start(signal) {
    signal.throwIfAborted();
    if (!root || !/^\/[a-zA-Z0-9_./-]+$/.test(root) || this.#process) throw Error('invalid SRT launch');
    const { cpuMillis, memoryBytes, pidsLimit, workspaceBytes } = this.limits;
    if (![cpuMillis, memoryBytes, pidsLimit, workspaceBytes].every(n => Number.isSafeInteger(n) && n > 0)) {
      throw Error('invalid SRT limits');
    }
    this.#process = spawn('/usr/bin/systemd-run', [
      '--pipe', '--wait', '--collect', '--quiet', '--unit=' + this.#unit,
      '-p', 'CPUQuota=' + cpuMillis / 10 + '%', '-p', 'MemoryMax=' + memoryBytes,
      '-p', 'MemorySwapMax=0', '-p', 'TasksMax=' + pidsLimit, '-p', 'KillMode=control-group',
      '-p', 'RuntimeMaxSec=300', '-p', 'TimeoutStopSec=2',
      '-p', 'PrivateNetwork=true', '-p', 'NoNewPrivileges=true',
      '-p', 'TemporaryFileSystem=/tmp:mode=1777,size=' + workspaceBytes,
      '/usr/bin/setpriv', '--reuid=1000', '--regid=1000', '--clear-groups',
      '/usr/bin/env', '-i', 'HOME=/tmp', 'TMPDIR=/tmp', 'LOCAL_SRT_ROOT=' + root,
      'PATH=/usr/bin:/bin', 'LD_LIBRARY_PATH=' + root + '/deps/usr/lib/x86_64-linux-gnu',
      root + '/deps/usr/bin/node', filename, '--serve',
    ], { stdio: ['pipe', 'pipe', 'inherit'] });
    this.#exit = once(this.#process, 'close');
    this.#lines = createInterface({input: this.#process.stdout})[Symbol.asyncIterator]();
    try {
      await this.#request({ method: 'ready' }, signal);
    } catch (e) {
      await this.close();
      throw e;
    }
  }

  async #request(message, signal, onOutput) {
    signal?.throwIfAborted();
    if (!this.#process || this.#closing || this.#busy) throw Error('SRT unavailable');
    this.#busy = true;
    const cancel = () => { void this.close(); };
    signal?.addEventListener('abort', cancel, { once: true });
    try {
      this.#process.stdin.write(JSON.stringify(message) + '\n');
      for (;;) {
        const line = await this.#lines.next();
        signal?.throwIfAborted();
        if (line.done) throw Error('SRT worker stopped');
        const reply = JSON.parse(line.value);
        if (reply.error) throw Error(reply.error);
        if (!reply.firstByte) return reply.value;
        onOutput?.();
      }
    } finally {
      this.#busy = false;
      signal?.removeEventListener('abort', cancel);
    }
  }

  put(name, data) { return this.#request({ method: 'put', name, data: Buffer.from(data).toString('base64') }); }
  async get(name) { return Buffer.from(await this.#request({ method: 'get', name }), 'base64'); }
  list() { return this.#request({ method: 'list' }); }
  exec(command, signal, onOutput) { return this.#request({ method: 'exec', command }, signal, onOutput); }

  close() {
    return this.#closing ??= this.#shutdown();
  }

  async #shutdown() {
    if (!this.#process) return;
    this.#process.stdin.end();
    if (this.#busy) await run('/usr/bin/systemctl', ['stop', this.#unit]).catch(() => {});
    await this.#exit;
    const remaining = await readFile(join(this.cgroupPath, 'cgroup.events'), 'utf8')
      .catch(e => { if (e.code !== 'ENOENT') throw e; });
    if (remaining?.includes('populated 1')) throw Error('SRT process tree survived shutdown');
  }
}

function send(value) {
  process.stdout.write(JSON.stringify(value) + '\n');
}

async function execute(manager, command) {
  const { argv } = await manager.wrapWithSandboxArgv(command, '/bin/bash', undefined, undefined, workspace);
  try {
    const child = spawn(argv[0], argv.slice(1), {
      cwd: workspace, stdio: ['ignore', 'pipe', 'pipe'],
      env: {
        HOME: workspace, TMPDIR: workspace, PATH: root + '/python/bin:/usr/bin:/bin',
        LD_LIBRARY_PATH: root + '/python/lib:' + process.env.LD_LIBRARY_PATH,
        LANG: 'C.UTF-8',
      },
    });
    let size = 0;
    const capture = stream => {
      const chunks = [];
      stream.on('data', chunk => {
        if (size === 0) send({ firstByte: true });
        size += chunk.length;
        if (size > 1024 * 1024) child.kill('SIGKILL');
        else chunks.push(chunk);
      });
      return () => Buffer.concat(chunks).toString('utf8');
    };
    const stdout = capture(child.stdout);
    const stderr = capture(child.stderr);
    const [exitCode] = await once(child, 'close');
    if (exitCode === null || size > 1024 * 1024) throw Error('SRT command terminated');
    return { exitCode, stdout: stdout(), stderr: stderr() };
  } finally {
    manager.cleanupAfterCommand();
  }
}

async function dispatch(manager, { method, name, data, command }) {
  if (method === 'ready') return;
  if (method === 'exec') return execute(manager, command);
  if (method === 'list') {
    return (await readdir(workspace, { withFileTypes: true })).filter(e => e.isFile()).map(e => e.name).sort();
  }
  if (!['get', 'put'].includes(method) || !name || /[\/\\\0]/.test(name) || name === '.' || name === '..') {
    throw Error('invalid file');
  }
  const flags = method === 'put' ? fs.O_CREAT | fs.O_EXCL | fs.O_WRONLY : fs.O_RDONLY;
  const file = await open(join(workspace, name), flags | fs.O_NOFOLLOW | fs.O_NONBLOCK, 0o600);
  try {
    const info = await file.stat();
    if (!info.isFile() || info.nlink !== 1) throw Error('not a regular file');
    if (method === 'put') await file.writeFile(Buffer.from(data, 'base64'));
    else return await file.readFile('base64');
  } finally {
    await file.close();
  }
}

async function serve() {
  if (process.getuid() !== 1000 || process.getgroups().some(id => id !== 1000)) throw Error('unexpected SRT identity');
  await mkdir(workspace, { mode: 0o700 });
  process.chdir(workspace);
  const lib = root + '/node_modules/@anthropic-ai/sandbox-runtime';
  if (JSON.parse(await readFile(lib + '/package.json', 'utf8')).version !== '0.0.84') throw Error('unexpected SRT version');
  const { SandboxManager: manager } = await import(lib + '/dist/index.js');
  const bin = root + '/deps/usr/bin';
  const helper = lib + '/vendor/seccomp/x64/apply-seccomp';
  const config = {
    bwrapPath: bin + '/bwrap', socatPath: bin + '/socat',
    seccomp: { applyPath: helper }, ripgrep: { command: bin + '/rg' },
    network: { allowedDomains: [], deniedDomains: [], strictAllowlist: true, allowAllUnixSockets: false },
    filesystem: {
      denyRead: ['/'], allowRead: ['/usr/bin', '/usr/lib', '/usr/lib64', '/etc/ld.so.cache',
        helper, bin + '/socat', root + '/python', process.env.LD_LIBRARY_PATH, workspace],
      allowWrite: [workspace], denyWrite: ['/tmp/claude'],
    },
  };
  await manager.initialize(config);
  try {
    for await (const line of createInterface({ input: process.stdin })) {
      try { send({ value: await dispatch(manager, JSON.parse(line)) }); }
      catch (error) { send({ error: error.message }); }
    }
  } finally {
    await manager.reset();
  }
}

if (process.argv[1] === filename && process.argv[2] === '--serve') await serve();
