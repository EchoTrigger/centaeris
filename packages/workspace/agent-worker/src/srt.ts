import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { existsSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { createConnection, type Socket } from 'node:net';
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
  return { stdin: child.stdin, exited, lines, cancel: () => { child.stdin.end(); } };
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
    const socket = process.env.WORKSPACE_LOCAL_SOCKET;
    if (socket) {
      if (process.env.WORKSPACE_LOCAL_ROOT) throw Error('Ambiguous local backend');
      const peer = createConnection({ path: socket });
      const exited = new Promise<void>(resolve => {
        peer.on('error', () => peer.destroy());
        peer.once('close', () => resolve());
      });
      const lines = createInterface({ input: peer });
      lines.on('error', () => lines.close());
      peer.once('close', () => lines.close());
      this.channel = { stdin: peer, exited, lines: lines[Symbol.asyncIterator](), cancel: () => { peer.destroy(); } };
      try {
        peer.write(JSON.stringify(this.limits) + '\n');
        await this.exchange({ kind: 'ready' }, z.null(), {
          signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
        });
        return;
      } catch (error) {
        peer.destroy();
        await this.close();
        throw error;
      }
    }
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
    const { stdin, lines, cancel } = this.channel;
    signal?.addEventListener('abort', cancel, { once: true });
    try {
      stdin.write(JSON.stringify(message) + '\n');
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
            stdin.write(JSON.stringify(allowed === true) + '\n');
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

  // systemd passes one private socket per Run. Only the resource bounds and
  // the existing manager protocol cross this connection, never provider keys.
  static async serve(peer: Socket) {
    if (!process.env.WORKSPACE_LOCAL_ROOT || process.env.WORKSPACE_LOCAL_SOCKET) {
      throw Error('Expected a host toolchain');
    }
    const owner = new AbortController();
    const input = createInterface({ input: peer });
    input.on('error', () => input.close());
    peer.once('close', () => input.close());
    const lines = input[Symbol.asyncIterator]();
    const disconnect = () => owner.abort();
    input.once('close', disconnect);
    const timer = setTimeout(() => peer.destroy(), 30_000);
    let guest: SrtBackend | undefined;
    try {
      const header = await lines.next();
      const ready = await lines.next();
      if (header.done || ready.done || request.parse(JSON.parse(ready.value)).kind !== 'ready') {
        throw Error('Invalid local handshake');
      }
      guest = new SrtBackend(resources.parse(JSON.parse(header.value)));
      await guest.start(owner.signal);
      clearTimeout(timer);
      const channel = guest.channel!;
      owner.signal.addEventListener('abort', () => channel.stdin.end(), { once: true });
      peer.write(JSON.stringify({ kind: 'result', value: null }) + '\n');
      const pump = async () => {
        for await (const line of lines) {
          if (!channel.stdin.write(line + '\n')) await once(channel.stdin, 'drain', { signal: owner.signal });
        }
      };
      void pump().catch(() => peer.destroy());
      for await (const line of channel.lines) {
        if (!peer.write(line + '\n')) await once(peer, 'drain', { signal: owner.signal });
      }
    } finally {
      clearTimeout(timer);
      input.close();
      await guest?.close();
      peer.end();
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
    this.channel.stdin.end();
    await this.channel.exited;
    const deadline = performance.now() + 2_000;
    while (this.group && existsSync(this.group)) {
      if (performance.now() > deadline) throw Error('Local scope not reclaimed');
      await delay(10);
    }
  }
}
