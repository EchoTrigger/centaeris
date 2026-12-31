import { isDeepStrictEqual } from 'node:util';
import { z } from 'zod';
import { localClient } from './local-client.js';
import { SrtBackend } from './srt.js';
import { resources } from './local-backend.js';
import { program, stdio } from './srt-protocol.js';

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

// The Worker channel serializes grants. Only the live Run holds a process handle.
export class LocalExecution {
  private session?: Awaited<ReturnType<ReturnType<typeof localClient>['create']>>;
  private guest?: SrtBackend;

  constructor(private signal: AbortSignal) {}

  async perform(grant: Grant, authorize: Authorize): Promise<Outcome> {
    const { limits, action, inputs, hooks } = grant;
    let dispatched = false;
    try {
      this.signal.throwIfAborted();
      if (this.guest && !isDeepStrictEqual(this.guest.limits, limits)) return denial;
      if (!await authorize()) return denial;
      if (!this.guest) {
        const guest = this.guest = new SrtBackend(limits);
        this.session = await localClient(() => guest, this.signal).create();
        await this.session.prepareExecution();
      }
      const session = this.session!;
      const guest = this.guest;
      for (const input of inputs) await guest.put(input.name, Buffer.from(input.data, 'base64'));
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
        const command = await session.exec!({ cmd: action.cmd });
        outcome = { status: command.exitCode === 0 ? 'success' : 'failed',
          text: JSON.stringify({ exitCode: command.exitCode, stdout: command.stdout, stderr: command.stderr }) };
      }
      if (Buffer.byteLength(outcome.text) > 64 * 1024) throw Error('Output limit');
      if (!await checkHooks(guest, hooks, this.signal, authorize, outcome)) return { status: 'unknown', text: '' };
      if (outcome.status === 'success' && action.kind === 'command' && action.outputFile) {
        const bytes = await session.readFile!({ path: action.outputFile, maxBytes: 2 * 1024 ** 2 });
        outcome.output = Buffer.from(bytes).toString('base64');
      }
      return outcome;
    } catch {
      return { status: dispatched ? 'unknown' : 'failed', text: '' };
    }
  }

  async close() {
    await this.session?.close?.();
  }
}
