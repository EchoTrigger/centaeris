import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { createInterface } from 'node:readline';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { z } from 'zod';
import { resources, type ComputeLimits, type LocalBackend } from './local-backend.js';
import { bytesLimit, processResult, reply, request, stdio, toolResult } from './srt-protocol.js';

const manager = fileURLToPath(new URL('./srt-manager.js', import.meta.url));
const launch = `
mount -t tmpfs -o "nosuid,nodev,mode=1777,size=$1" tmpfs /tmp
exec /usr/bin/setpriv --no-new-privs --inh-caps=-all --ambient-caps=-all "$2" "$3"
`;

function openManager(unit: string, { memoryBytes, workspaceBytes, cpuMillis, pidsLimit }: ComputeLimits) {
  const root = z.string().regex(/^\/[a-zA-Z0-9_./-]+$/).parse(process.env.WORKSPACE_LOCAL_ROOT);
  if (process.platform !== 'linux' || !process.getuid?.()) throw Error('Expected unprivileged Linux Worker');
  const child = spawn('/usr/bin/systemd-run', [
    '--user', '--scope', '--quiet', '--collect', '--unit=' + unit,
    '-p', 'CPUQuota=' + cpuMillis / 10 + '%', '-p', 'MemoryMax=' + memoryBytes,
    '-p', 'MemorySwapMax=0', '-p', 'TasksMax=' + pidsLimit,
    '/usr/bin/unshare', '--map-current-user', '--mount', '--keep-caps', '--net', '--pid',
    '--fork', '--kill-child', '--mount-proc', '/bin/bash', '--noprofile', '--norc', '-ec', launch, 'worker',
    String(workspaceBytes), process.execPath, manager,
  ], {
    env: { XDG_RUNTIME_DIR: '/run/user/' + process.getuid(), WORKSPACE_LOCAL_ROOT: root,
      HOME: '/nonexistent', TMPDIR: '/tmp', PATH: '/usr/bin:/bin' },
    stdio: ['pipe', 'pipe', 'ignore'],
  });
  const exited = new Promise<void>(resolve => {
    child.on('error', () => child.stdin.destroy());
    child.stdin.on('error', () => child.stdin.destroy());
    child.once('close', () => resolve());
  });
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  return { child, exited, lines };
}

// SandboxManager owns process-global state. Each Run has one private manager.
// Its stdin is the ownership lease, including when the Worker is killed.
export class SrtBackend implements LocalBackend {
  readonly limits: ComputeLimits;
  private channel?: ReturnType<typeof openManager>;
  private group?: string;
  private closing?: Promise<void>;
  private busy = false;

  constructor(limits: ComputeLimits) {
    this.limits = resources.parse(limits);
  }

  get cgroupPath() {
    if (!this.group || this.closing) throw Error('local_session_inactive');
    return this.group;
  }

  async start(signal: AbortSignal) {
    signal.throwIfAborted();
    if (this.channel || this.closing) throw Error('local_session_inactive');
    const unit = 'centaeris-local-' + randomUUID() + '.scope';
    this.channel = openManager(unit, this.limits);
    try {
      const group = await this.exchange({ kind: 'ready' }, z.string(), {
        signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
      });
      if (!group.endsWith('/' + unit)) throw Error('Missing local scope');
      const path = '/sys/fs/cgroup' + group;
      const read = async (name: string) => (await readFile(path + '/' + name, 'utf8')).trim();
      const [quota, period] = (await read('cpu.max')).split(' ').map(Number);
      if (!(quota / period <= this.limits.cpuMillis / 1000)
          || Number(await read('memory.max')) !== this.limits.memoryBytes
          || await read('memory.swap.max') !== '0'
          || Number(await read('pids.max')) !== this.limits.pidsLimit) throw Error('Missing local limits');
      signal.throwIfAborted();
      if (this.closing) throw Error('local_session_inactive');
      this.group = path;
    } catch (error) {
      await this.close();
      throw error;
    }
  }

  private async exchange<T>(message: z.infer<typeof request>, result: z.ZodType<T>, {
    signal, onOutput, authorize,
  }: { signal?: AbortSignal; onOutput?: () => void; authorize?: () => Promise<boolean> } = {}): Promise<T> {
    signal?.throwIfAborted();
    if (!this.channel || this.closing || this.busy) throw Error('local_session_inactive');
    this.busy = true;
    const { child, lines } = this.channel;
    const cancel = () => { child.stdin.end(); };
    signal?.addEventListener('abort', cancel, { once: true });
    try {
      child.stdin.write(JSON.stringify(message) + '\n');
      for (;;) {
        const line = await lines.next();
        signal?.throwIfAborted();
        if (line.done || this.closing) throw Error('local_session_inactive');
        const event = reply.parse(JSON.parse(line.value));
        switch (event.kind) {
          case 'result': return result.parse(event.value);
          case 'error': throw Error('local_operation_failed');
          case 'output': onOutput?.(); break;
          case 'authorize': {
            const allowed = await authorize?.();
            signal?.throwIfAborted();
            child.stdin.write(JSON.stringify(allowed === true) + '\n');
            break;
          }
        }
      }
    } catch (error) {
      if (signal?.aborted || this.closing || ['exec', 'hook', 'stdio'].includes(message.kind)) await this.close();
      throw error;
    } finally {
      signal?.removeEventListener('abort', cancel);
      this.busy = false;
    }
  }

  async put(name: string, data: Uint8Array) {
    if (data.byteLength > bytesLimit) throw Error('local_file_too_large');
    await this.exchange({ kind: 'put', name, data: Buffer.from(data).toString('base64') }, z.null());
  }

  async get(name: string) {
    return Buffer.from(await this.exchange({ kind: 'get', name }, z.base64()), 'base64');
  }

  list() {
    return this.exchange({ kind: 'list' }, z.array(z.string()));
  }

  exec(command: string, signal: AbortSignal, onOutput?: () => void) {
    return this.exchange({ kind: 'exec', command }, processResult, { signal, onOutput });
  }

  hook(program: 'python3' | 'bash', args: string[], stdin: string, signal: AbortSignal) {
    return this.exchange({ kind: 'hook', program, args, stdin }, processResult, { signal });
  }

  invoke(action: z.infer<typeof stdio>, authorize: () => Promise<boolean>, signal: AbortSignal) {
    return this.exchange(action, toolResult, {
      authorize, signal: AbortSignal.any([signal, AbortSignal.timeout(action.timeoutMs)]),
    });
  }

  close() {
    return this.closing ??= this.shutdown();
  }

  private async shutdown() {
    if (!this.channel) return;
    this.channel.child.stdin.end();
    await this.channel.exited;
    const deadline = performance.now() + 2_000;
    while (this.group && existsSync(this.group)) {
      if (performance.now() > deadline) throw Error('Local scope not reclaimed');
      await delay(10);
    }
  }
}
