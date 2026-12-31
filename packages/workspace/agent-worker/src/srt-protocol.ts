import { z } from 'zod';

export const program = z.strictObject({
  program: z.enum(['python3', 'bash']), args: z.array(z.string().max(65536)),
  timeoutMs: z.int().positive().max(300_000),
});
export const stdio = program.extend({
  kind: z.literal('stdio'), name: z.string(), description: z.string(),
  inputSchema: z.record(z.string(), z.unknown()), arguments: z.record(z.string(), z.unknown()),
  operationId: z.string().regex(/^[0-9a-f]{64}$/),
});

export const bytesLimit = 32 * 1024 ** 2;
const name = z.string().regex(/^[^/\\\p{Cc}]+$/u)
  .refine(value => value !== '.' && value !== '..' && Buffer.byteLength(value) <= 255);

export const request = z.discriminatedUnion('kind', [
  z.strictObject({ kind: z.literal('ready') }),
  z.strictObject({ kind: z.literal('put'), name, data: z.base64() }),
  z.strictObject({ kind: z.literal('get'), name }),
  z.strictObject({ kind: z.literal('list') }),
  z.strictObject({ kind: z.literal('exec'), command: z.string() }),
  program.pick({ program: true, args: true }).extend({ kind: z.literal('hook'), stdin: z.string() }),
  stdio,
]);

export const reply = z.discriminatedUnion('kind', [
  z.strictObject({ kind: z.literal('result'), value: z.unknown() }),
  z.strictObject({ kind: z.literal('authorize') }),
  z.strictObject({ kind: z.literal('output') }),
  z.strictObject({ kind: z.literal('error') }),
]);

export const processResult = z.strictObject({ stdout: z.string(), stderr: z.string(), exitCode: z.int() });
export const toolResult = z.strictObject({ status: z.enum(['success', 'failed', 'denied']), text: z.string() });
