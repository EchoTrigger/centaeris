import { Manifest, type ExecCommandArgs, type SandboxClient, type SandboxSession } from '@openai/agents/sandbox';
import { workspace, type LocalBackend } from './local-backend.js';

export type Stage = 'allocation' | 'inputs' | 'firstByte' | 'command' | 'release';
type Observe = (stage: Stage, elapsedMs: number) => void;

function filename(path: string) {
  const name = path.startsWith(workspace + '/') ? path.slice(workspace.length + 1) : path;
  if (!name || name === '.' || name === '..' || /[/\\\0]/.test(name)) throw Error('Invalid workspace file');
  return name;
}

// Resume always starts with the caller's freshly authorized bytes, never with a saved process.
export function localClient(
  backend: () => LocalBackend, signal: AbortSignal, observe?: Observe,
) {
  async function open(): Promise<SandboxSession & { prepareExecution(): Promise<LocalBackend> }> {
    const manifest = new Manifest({ root: workspace });
    const pending = new Map<string, Uint8Array>();
    let active: LocalBackend | undefined;
    let ready: Promise<LocalBackend> | undefined;
    let closed = false;

    function check() {
      signal.throwIfAborted();
      if (closed) throw Error('Sandbox closed');
    }

    async function allocate() {
      check();
      const instance = active = backend();
      let at = performance.now();
      await instance.start(signal);
      observe?.('allocation', performance.now() - at);
      at = performance.now();
      for (const [name, bytes] of pending) {
        check();
        await instance.put(name, bytes);
      }
      if (pending.size) observe?.('inputs', performance.now() - at);
      pending.clear();
      return instance;
    }

    async function execute(args: ExecCommandArgs) {
      check();
      if (args.tty || args.runAs || args.login ||
          (args.workdir && !['.', manifest.root].includes(args.workdir)) ||
          (args.shell && !['bash', '/bin/bash'].includes(args.shell))) throw Error('Unsupported command options');
      const instance = await (ready ??= allocate());
      check();
      const at = performance.now();
      let first = true;
      const result = await instance.exec(args.cmd, signal, () => {
        if (first) observe?.('firstByte', performance.now() - at);
        first = false;
      });
      const duration = performance.now() - at;
      observe?.('command', duration);
      return { ...result, output: result.stdout + result.stderr, wallTimeSeconds: duration / 1000 };
    }

    async function close() {
      if (closed) return;
      closed = true;
      pending.clear();
      if (!active) return;
      const at = performance.now();
      await ready?.catch(() => undefined);
      await active.close();
      observe?.('release', performance.now() - at);
    }

    return {
      state: { manifest, workspaceReady: true }, supportsPty: () => false,
      prepareExecution: () => ready ??= allocate(),
      exec: execute,
      execCommand: async args => JSON.stringify(await execute(args)),
      async materializeEntry({ path, entry, runAs }) {
        check();
        if (runAs || entry.type !== 'file' || ready) throw Error('Expected authorized input before command');
        const name = filename(path);
        if (pending.has(name)) throw Error('Duplicate input');
        pending.set(name, Buffer.from(entry.content));
      },
      async readFile({ path, runAs, maxBytes }) {
        check();
        if (runAs) throw Error('Unsupported user');
        const name = filename(path);
        const bytes = ready ? await (await ready).get(name) : pending.get(name);
        if (!bytes || (maxBytes !== undefined && bytes.length > maxBytes)) throw Error('File unavailable');
        return Uint8Array.from(bytes);
      },
      async listDir({ path, runAs }) {
        check();
        if (runAs || !['.', manifest.root].includes(path)) throw Error('Expected workspace root');
        const names = ready ? await (await ready).list() : [...pending.keys()];
        return names.map(name => ({ name, path: manifest.root + '/' + filename(name), type: 'file' }));
      },
      close, shutdown: close,
    };
  }
  return { backendId: 'workspace', supportsDefaultOptions: true, create: open,
    resume: async (_state: SandboxSession['state']) => open() } satisfies SandboxClient;
}
