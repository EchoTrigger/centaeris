import type { protocol } from '@openai/agents';
import { z } from 'zod';

// Matches the byte limit of the supervisor's shared stdout reader.
export const maxFrameBytes = 4 * 1024 * 1024;
export class FrameTooLarge extends Error {}

export const runInput = z.strictObject({
  op: z.literal('run'),
  id: z.string().min(1),
  model: z.string().min(1),
  baseUrl: z.url({ protocol: /^https?$/ }),
  api: z.enum(['openai-completions', 'openai-responses', 'anthropic-messages']),
  thinkingMode: z.string(),
  headers: z.strictObject({
    'CommandCode-Session-Id': z.string().optional(),
    'User-Agent': z.string().optional(),
    'x-opencode-session': z.string().optional(),
  }),
  replay: z.array(z.strictObject({ response: z.record(z.string(), z.unknown()) })).max(8),
  maxOutputTokens: z.int().positive(),
  messages: z.array(z.discriminatedUnion('role', [
    z.strictObject({ role: z.literal('assistant'), content: z.string() }),
    z.strictObject({
      role: z.literal('user'), content: z.string(),
      images: z.array(z.string().regex(/^data:image\/(?:png|jpeg|webp);base64,[a-zA-Z0-9+/]+=*$/)).optional(),
    }),
  ])).nonempty(),
  instructions: z.string(),
  tools: z.boolean(),
});

export const reply = z.strictObject({
  op: z.literal('reply'), id: z.string(), ok: z.boolean(), apiKey: z.string().optional(), result: z.string().optional(),
});
export type Reply = z.infer<typeof reply>;

const text = z.string().refine(value => !/[\0\p{Cs}]/u.test(value));
const inputRef = text.min(1).max(1024);
const cursor = text.min(1).max(32768).optional();

export const toolArgs = {
  count_words: z.strictObject({ text }),
  search_materials: z.strictObject({
    query: text.min(1).max(2048).refine(s => s.trim() && Buffer.byteLength(s) <= 2048).optional(),
    scope: z.enum(['all', 'library', 'attached', 'shared']).optional(),
    input_refs: z.array(inputRef).max(128).refine(refs => new Set(refs).size === refs.length).optional(),
    ranking: z.enum(['relevance', 'recent']).optional(),
    limit: z.int().min(1).max(20).optional(),
    cursor, processing_cursor: cursor,
  }).refine(args => args.cursor || args.processing_cursor
    ? Object.keys(args).length === 1
    : args.query !== undefined && !(args.scope && args.input_refs)),
  read_material: z.strictObject({
    input_ref: inputRef.optional(),
    representation_id: z.string().regex(/^representation:sha256:[0-9a-f]{64}$/).optional(),
    start_line: z.int().positive().optional(),
    max_lines: z.int().min(1).max(2000).optional(),
    cursor,
  }).refine(args => args.cursor ? Object.keys(args).length === 1 : args.input_ref !== undefined),
};

export function isToolName(name: string): name is keyof typeof toolArgs {
  return typeof name === 'string' && Object.hasOwn(toolArgs, name);
}
export type RunInput = z.infer<typeof runInput>;
export type Usage = Record<string, number> | null;
export type Status = 'success' | 'not_sent' | 'unmetered_rejection' | 'error' | 'cancelled';
export type Turn = protocol.StreamEventResponseCompleted['response'];
type CountCall = { name: 'count_words'; callId: string; arguments: z.infer<typeof toolArgs.count_words> };
export type MaterialTool = Exclude<keyof typeof toolArgs, 'count_words'>;
type MaterialCall = { name: MaterialTool; callId: string; arguments: z.infer<(typeof toolArgs)[MaterialTool]> };
export type Request =
  | { op: 'reserve'; fingerprint: string }
  | { op: 'settle'; status: Status; usage: Usage; error: string; response?: Turn }
  | { op: 'text'; text: string }
  | ((CountCall | MaterialCall) & { op: 'beginTool' })
  | (CountCall & { op: 'tool'; result: string });
export type Exchange = (request: Request) => Promise<Pick<Reply, 'apiKey' | 'result'>>;
