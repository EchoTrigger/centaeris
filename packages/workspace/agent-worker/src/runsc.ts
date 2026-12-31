import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { z } from 'zod';
import type { ComputeLimits, LocalBackend } from './local-backend.js';

const containerId = z.string().regex(/^[0-9a-f]{64}$/);
const bytesLimit = 32 * 1024 * 1024;
const fileName = z.string().regex(/^[^/\\\p{Cc}]+$/u)
  .refine(name => name !== '.' && name !== '..' && Buffer.byteLength(name) <= 255);
const resources = z.strictObject({
  cpuMillis: z.int().positive(), memoryBytes: z.int().positive(),
  pidsLimit: z.int().positive(), workspaceBytes: z.int().positive(),
});

// Only the guest opens user files. Check the actual descriptor, including for a
// file replaced between listing and retrieval, without following a final link.
const transfer = `
import os, shutil, stat, sys
op, name = sys.argv[1:]
if op == "put":
    mode = os.O_WRONLY | os.O_CREAT | os.O_EXCL
else:
    mode = os.O_RDONLY | os.O_NONBLOCK
fd = os.open(name, mode | os.O_NOFOLLOW, 0o600)
info = os.fstat(fd)
if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
    sys.exit(1)
if op == "put":
    with os.fdopen(fd, "wb") as f:
        shutil.copyfileobj(sys.stdin.buffer, f)
else:
    with os.fdopen(fd, "rb") as f:
        shutil.copyfileobj(f, sys.stdout.buffer)
`;
const listing = `
import json, os
print(json.dumps(sorted(f.name for f in os.scandir(".")
    if f.is_file(follow_symlinks=False) and f.stat(follow_symlinks=False).st_nlink == 1)))
`;

type Invocation = {
  input?: Uint8Array;
  signal?: AbortSignal;
  onOutput?: () => void;
  maxBuffer?: number;
  command?: boolean;
};

function docker(args: string[], options: Invocation = {}) {
  return new Promise<{ stdout: Buffer; stderr: Buffer; exitCode: number }>((resolve, reject) => {
    const child = execFile('/usr/bin/docker', args, {
      env: { PATH: '/usr/bin:/bin', HOME: '/nonexistent' }, encoding: 'buffer', signal: options.signal,
      killSignal: 'SIGKILL', timeout: options.command ? 0 : 30_000,
      maxBuffer: options.maxBuffer ?? 512 * 1024,
    }, (error, stdout, stderr) => {
      if (options.signal?.aborted) return reject(options.signal.reason);
      if (error && (!options.command || typeof error.code !== 'number' || error.killed)) {
        return reject(new Error('local_execution_failed'));
      }
      resolve({ stdout, stderr, exitCode: Number(error?.code ?? 0) });
    });
    if (options.onOutput) {
      let notified = false;
      const notify = () => {
        if (notified) return;
        notified = true;
        options.onOutput?.();
      };
      child.stdout!.once('data', notify);
      child.stderr!.once('data', notify);
    }
    child.stdin!.on('error', () => reject(new Error('local_input_failed')));
    child.stdin!.end(options.input);
  });
}

export class RunscBackend implements LocalBackend {
  readonly name = 'workspace-' + randomUUID();
  private readonly limits: ComputeLimits;
  private starting?: Promise<string>;
  private releasing?: Promise<void>;
  private id?: string;

  constructor(private readonly image: string, limits: ComputeLimits) {
    z.string().regex(/^sha256:[0-9a-f]{64}$/).parse(image);
    this.limits = resources.parse(limits);
  }

  get cgroupPath() {
    return '/sys/fs/cgroup/system.slice/docker-' + this.container() + '.scope';
  }

  private container() {
    if (!this.id || this.releasing) throw new Error('local_session_inactive');
    return this.id;
  }

  async start(signal: AbortSignal) {
    signal.throwIfAborted();
    if (this.starting || this.releasing) throw new Error('local_session_inactive');
    const { memoryBytes, workspaceBytes, cpuMillis, pidsLimit } = this.limits;
    // A detached lifetime cap also reaps the guest if the Worker disappears.
    this.starting = docker([
      'run', '--name', this.name, '--label', 'centaeris.session=' + this.name,
      '--detach', '--pull=never', '--rm', '--init', '--log-driver', 'none',
      '--runtime', 'runsc', '--network', 'none', '--ipc', 'none', '--read-only',
      '--user', '1000:1000', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
      '--memory', String(memoryBytes), '--memory-swap', String(memoryBytes),
      '--cpus', String(cpuMillis / 1000), '--pids-limit', String(pidsLimit),
      '--ulimit', `nproc=${pidsLimit}:${pidsLimit}`,
      '--tmpfs', `/workspace:rw,nosuid,nodev,size=${workspaceBytes},uid=1000,gid=1000,mode=0700`,
      '--workdir', '/workspace', '--env', 'HOME=/workspace', '--env', 'TMPDIR=/workspace',
      '--entrypoint', '/bin/sleep', this.image, '3600',
    ]).then(({ stdout }) => containerId.parse(stdout.toString().trim()));
    try {
      this.id = await this.starting;
    } catch (error) {
      await this.close();
      throw error;
    }
    if (signal.aborted || this.releasing) {
      await this.close();
      signal.throwIfAborted();
      throw new Error('local_session_inactive');
    }
  }

  async put(name: string, data: Uint8Array) {
    if (data.byteLength > bytesLimit) throw new Error('local_file_too_large');
    await docker(['exec', '-i', this.container(), 'python3', '-IS', '-c', transfer, 'put', fileName.parse(name)],
      { input: data });
  }

  async get(name: string) {
    const { stdout } = await docker(['exec', this.container(), 'python3', '-IS', '-c', transfer,
      'get', fileName.parse(name)], { maxBuffer: bytesLimit });
    return stdout;
  }

  async list() {
    const { stdout } = await docker(['exec', this.container(), 'python3', '-IS', '-c', listing]);
    return z.array(fileName).parse(JSON.parse(stdout.toString()));
  }

  async exec(command: string, signal: AbortSignal, onOutput?: () => void) {
    signal.throwIfAborted();
    try {
      const { stdout, stderr, exitCode } = await docker(
        ['exec', this.container(), '/bin/bash', '--noprofile', '--norc', '-c', command],
        { command: true, signal, onOutput },
      );
      return { stdout: stdout.toString(), stderr: stderr.toString(), exitCode };
    } catch (error) {
      await this.close();
      throw error;
    }
  }

  close() {
    return this.releasing ??= this.release();
  }

  private async release() {
    if (!this.starting) return;
    const id = await this.starting.catch(async () => {
      // If the CLI lost the create reply, the daemon may still own a guest.
      const { stdout } = await docker(['ps', '-aq', '--no-trunc', '--filter', 'label=centaeris.session=' + this.name]);
      return stdout.length ? containerId.parse(stdout.toString().trim()) : undefined;
    });
    if (!id) return;
    try {
      await docker(['rm', '--force', id]);
    } catch (error) {
      // --rm may have already removed the guest after expiry or OOM.
      const remaining = await docker(['ps', '-aq', '--filter', 'id=' + id]);
      if (remaining.stdout.length) throw error;
    }
  }
}
