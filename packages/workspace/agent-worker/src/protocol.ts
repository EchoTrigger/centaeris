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

export const countArgs = z.strictObject({ text: z.string() });
export type RunInput = z.infer<typeof runInput>;
export type Usage = Record<string, number> | null;
export type Status = 'success' | 'not_sent' | 'unmetered_rejection' | 'error' | 'cancelled';
export type Turn = protocol.StreamEventResponseCompleted['response'];
type Tool = { name: 'count_words'; callId: string; arguments: z.infer<typeof countArgs> };
export type Request =
  | { op: 'reserve'; fingerprint: string }
  | { op: 'settle'; status: Status; usage: Usage; error: string; response?: Turn }
  | { op: 'text'; text: string }
  | (Tool & { op: 'beginTool' })
  | (Tool & { op: 'tool'; result: string });
export type Exchange = (request: Request) => Promise<{ apiKey?: string; result?: string }>;
