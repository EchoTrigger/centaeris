import { isDeepStrictEqual } from 'node:util';
import {
  file, Manifest, type ExecCommandArgs, type ListDirectoryArgs, type MaterializeEntryArgs, type ReadFileArgs,
  type SandboxClient, type SandboxSession,
} from '@openai/agents/sandbox';
import { z } from 'zod';
import { resources, workspace, type ComputeLimits } from './local-backend.js';
import { SrtBackend } from './srt.js';
import { program, stdio } from './srt-protocol.js';

export type Stage = 'allocation' | 'inputs' | 'firstByte' | 'command' | 'release';
type Observe = (stage: Stage, elapsedMs: number) => void;

function filename(path: string) {
  const name = path.startsWith(workspace + '/') ? path.slice(workspace.length + 1) : path;
  if (!name || name === '.' || name === '..' || /[/\\\0]/.test(name)) throw Error('Invalid workspace file');
  return name;
}

const hook = program.extend({
  event: z.enum(['PreToolUse', 'PostToolUse']), stdin: z.string(),
});
const hookResult = z.strictObject({
  schema: z.literal('lifecycle_hook_result_v1'),
  permissionDecision: z.literal('deny').optional(), blockReason: z.string().optional(),
  diagnostic: z.string().optional(), additionalContext: z.array(z.strictObject({ text: z.string() })).optional(),
});
export const localGrant = z.strictObject({
  limits: resources,
  inputs: z.array(z.strictObject({ name: z.string(), data: z.base64() })),
  hooks: z.array(hook),
  action: z.discriminatedUnion('kind', [
    z.strictObject({ kind: z.literal('command'), cmd: z.string().min(1), outputFile: z.string() }),
    stdio,
  ]),
});
type Grant = z.infer<typeof localGrant>;
type Authorize = () => Promise<boolean>;
export type Outcome = { status: 'success' | 'failed' | 'denied' | 'unknown'; text: string; output?: string };
const denial = { status: 'denied', text: '' } as const;

async function checkHooks(guest: SrtBackend, hooks: Grant['hooks'], signal: AbortSignal, authorize: Authorize, result?: Outcome) {
  for (const item of hooks) {
    if (item.event !== (result ? 'PostToolUse' : 'PreToolUse')) continue;
    const input = JSON.parse(item.stdin);
    if (result) input.payload.toolResult = { status: result.status, text: result.text };
    if (!await authorize()) return false;
    const reply = await guest.hook(item.program, item.args, JSON.stringify(input) + '\n',
      AbortSignal.any([signal, AbortSignal.timeout(item.timeoutMs)]));
    if (reply.exitCode !== 0) return false;
    if (!reply.stdout.trim()) continue;
    const parsed = hookResult.safeParse(JSON.parse(reply.stdout));
    if (!parsed.success || parsed.data.permissionDecision || parsed.data.blockReason !== undefined) return false;
  }
  return true;
}

type Backend = (limits: ComputeLimits) => SrtBackend;

export function localClient(
  signal: AbortSignal, backend: Backend = limits => new SrtBackend(limits), observe?: Observe,
) {
  return {
    backendId: 'workspace',
    supportsDefaultOptions: true,
    create: async () => new LocalSession(signal, backend, observe),
  } satisfies SandboxClient;
}

export class LocalSession implements SandboxSession {
  readonly state = { manifest: new Manifest({ root: workspace }), workspaceReady: true };
  // Before the first grant, entries live in memory. The launch promise owns all subsequent I/O.
  private files: Map<string, Uint8Array> | Promise<SrtBackend> | null = new Map();

  constructor(private signal: AbortSignal, private backend: Backend, private observe?: Observe) {}

  private current() {
    this.signal.throwIfAborted();
    if (!this.files) throw Error('Sandbox closed');
    return this.files;
  }

  private async allocate(limits: ComputeLimits, inputs: Map<string, Uint8Array>) {
    const instance = this.backend(limits);
    try {
      const at = performance.now();
      await instance.start(this.signal);
      this.observe?.('allocation', performance.now() - at);
      for (const [name, bytes] of inputs) {
        this.current();
        await instance.put(name, bytes);
      }
      return instance;
    } catch (error) {
      await instance.close();
      throw error;
    }
  }

  async materializeEntry({ path, entry, runAs }: MaterializeEntryArgs) {
    if (runAs || entry.type !== 'file') throw Error('Expected authorized file');
    const name = filename(path);
    const bytes = Buffer.from(entry.content);
    const target = await this.current();
    if (target instanceof Map) {
      if (target.has(name)) throw Error('Duplicate input');
      target.set(name, bytes);
    } else {
      await target.put(name, bytes);
    }
  }

  async readFile({ path, runAs, maxBytes }: ReadFileArgs) {
    if (runAs) throw Error('Unsupported user');
    const target = await this.current();
    const bytes = await target.get(filename(path));
    if (!bytes || (maxBytes !== undefined && bytes.length > maxBytes)) throw Error('File unavailable');
    return Uint8Array.from(bytes);
  }

  async listDir({ path, runAs }: ListDirectoryArgs) {
    if (runAs || !['.', workspace].includes(path)) throw Error('Expected workspace root');
    const target = await this.current();
    const names = target instanceof Map ? [...target.keys()] : await target.list();
    return names.map(name => ({ name, path: workspace + '/' + filename(name), type: 'file' as const }));
  }

  async exec(args: ExecCommandArgs) {
    const target = this.current();
    if (target instanceof Map || args.tty || args.runAs || args.login ||
        (args.workdir && !['.', workspace].includes(args.workdir)) ||
        (args.shell && !['bash', '/bin/bash'].includes(args.shell))) throw Error('Unsupported command options');
    const instance = await target;
    this.signal.throwIfAborted();
    const at = performance.now();
    let first = true;
    const result = await instance.exec(args.cmd, this.signal, () => {
      if (first) this.observe?.('firstByte', performance.now() - at);
      first = false;
    });
    const duration = performance.now() - at;
    this.observe?.('command', duration);
    return { ...result, output: result.stdout + result.stderr, wallTimeSeconds: duration / 1000 };
  }

  async perform(grant: Grant, authorize: Authorize): Promise<Outcome> {
    const { limits, action, inputs, hooks } = grant;
    let dispatched = false;
    try {
      this.signal.throwIfAborted();
      if (!await authorize()) return denial;
      let target = this.current();
      if (target instanceof Map) {
        target = this.allocate(limits, target);
        this.files = target;
      }
      const guest = await target;
      if (!isDeepStrictEqual(guest.limits, limits)) return denial;
      const at = performance.now();
      for (const { name, data } of inputs) {
        await this.materializeEntry({ path: name, entry: file({ content: Buffer.from(data, 'base64') }) });
      }
      if (inputs.length) this.observe?.('inputs', performance.now() - at);
      if (action.kind === 'command' && action.outputFile && (await guest.list()).includes(action.outputFile)) {
        return { status: 'failed', text: '' };
      }
      if (!await checkHooks(guest, hooks, this.signal, authorize) || !await authorize()) return denial;
      this.signal.throwIfAborted();
      dispatched = true;
      let outcome: Outcome;
      if (action.kind === 'stdio') {
        outcome = await guest.invoke(action, authorize, this.signal);
      } else {
        const command = await this.exec({ cmd: action.cmd });
        outcome = { status: command.exitCode === 0 ? 'success' : 'failed',
          text: JSON.stringify({ exitCode: command.exitCode, stdout: command.stdout, stderr: command.stderr }) };
      }
      if (Buffer.byteLength(outcome.text) > 64 * 1024) throw Error('Output limit');
      if (!await checkHooks(guest, hooks, this.signal, authorize, outcome)) return { status: 'unknown', text: '' };
      if (outcome.status === 'success' && action.kind === 'command' && action.outputFile) {
        const bytes = await this.readFile({ path: action.outputFile, maxBytes: 2 * 1024 ** 2 });
        outcome.output = Buffer.from(bytes).toString('base64');
      }
      return outcome;
    } catch {
      return { status: dispatched ? 'unknown' : 'failed', text: '' };
    }
  }

  async close() {
    const target = this.files;
    this.files = null;
    if (!target || target instanceof Map) return;
    const at = performance.now();
    const instance = await target.catch(() => undefined);
    await instance?.close();
    this.observe?.('release', performance.now() - at);
  }
}
