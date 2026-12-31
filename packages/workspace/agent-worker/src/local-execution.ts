import { MCPServerStdio } from '@openai/agents';
import { isDeepStrictEqual } from 'node:util';
import { z } from 'zod';
import { localClient } from './local-client.js';
import { RunscBackend, resources } from './runsc.js';

const program = z.strictObject({
  program: z.enum(['python3', 'bash']), args: z.array(z.string().max(65536)),
  timeoutMs: z.int().positive().max(300_000),
});
const hook = program.extend({
  event: z.enum(['PreToolUse', 'PostToolUse']), stdin: z.string(),
});
const hookResult = z.strictObject({
  schema: z.literal('lifecycle_hook_result_v1'),
  permissionDecision: z.literal('deny').optional(), blockReason: z.string().optional(),
  diagnostic: z.string().optional(), additionalContext: z.array(z.strictObject({ text: z.string() })).optional(),
});
const stdio = program.extend({
  kind: z.literal('stdio'), name: z.string(), description: z.string(),
  inputSchema: z.record(z.string(), z.unknown()), arguments: z.record(z.string(), z.unknown()),
  operationId: z.string().regex(/^[0-9a-f]{64}$/),
});
export const localGrant = z.strictObject({
  image: z.string().regex(/^sha256:[0-9a-f]{64}$/), limits: resources,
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

async function invoke(guest: RunscBackend, action: z.infer<typeof stdio>, authorize: Authorize, signal: AbortSignal): Promise<Outcome> {
  const server = new MCPServerStdio({
    ...guest.transport(action.program, action.args), timeout: action.timeoutMs, errorFunction: null,
  });
  const stop = () => { void guest.close().catch(() => undefined); };
  const deadline = AbortSignal.any([signal, AbortSignal.timeout(action.timeoutMs)]);
  deadline.addEventListener('abort', stop, { once: true });
  try {
    deadline.throwIfAborted();
    await server.connect();
    const matches = (await server.listTools()).filter(tool => tool.name === action.name);
    if (matches.length !== 1 || !isDeepStrictEqual(matches[0].inputSchema, action.inputSchema)
        || matches[0].description?.trim() !== action.description.trim() || !await authorize()) return denial;
    deadline.throwIfAborted();
    const result = await server.callToolResult(action.name, action.arguments, {
      'centaeris.dev/operationId': action.operationId,
    });
    const text = result.structuredContent !== undefined ? JSON.stringify(result.structuredContent)
      : result.content.filter(c => c.type === 'text').map(c => c.text).join('\n');
    return { status: result.isError ? 'failed' : 'success', text };
  } finally {
    deadline.removeEventListener('abort', stop);
    await server.close();
  }
}

async function checkHooks(guest: RunscBackend, hooks: Grant['hooks'], signal: AbortSignal, authorize: Authorize, result?: Outcome) {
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
  private binding?: { image: string; limits: Grant['limits'] };
  private session?: Awaited<ReturnType<ReturnType<typeof localClient>['create']>>;
  private guest?: RunscBackend;

  constructor(private signal: AbortSignal) {}

  async perform(grant: Grant, authorize: Authorize): Promise<Outcome> {
    const { image, limits, action, inputs, hooks } = grant;
    let dispatched = false;
    try {
      this.signal.throwIfAborted();
      if (this.binding && !isDeepStrictEqual(this.binding, { image, limits })) return denial;
      if (!await authorize()) return denial;
      if (!this.guest) {
        this.binding = { image, limits };
        const guest = this.guest = new RunscBackend(image, limits);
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
        outcome = await invoke(guest, action, authorize, this.signal);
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
