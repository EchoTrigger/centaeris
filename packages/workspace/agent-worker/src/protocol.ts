import { z } from 'zod';

export const runInput = z.strictObject({
  op: z.literal('run'),
  id: z.string().min(1),
  model: z.string().min(1),
  baseUrl: z.url({ protocol: /^https?$/ }),
  maxOutputTokens: z.int().positive(),
  messages: z.array(z.strictObject({
    role: z.enum(['user', 'assistant']),
    content: z.string(),
  })).nonempty(),
  instructions: z.string(),
  tools: z.boolean(),
});

export const countArgs = z.strictObject({ text: z.string() });
export type RunInput = z.infer<typeof runInput>;
export type Usage = Record<string, number> | null;
export type Status = 'success' | 'not_sent' | 'unmetered_rejection' | 'error' | 'cancelled';
export type Request =
  | { op: 'reserve'; fingerprint: string }
  | { op: 'settle'; status: Status; usage: Usage; error: string }
  | { op: 'text'; text: string }
  | { op: 'tool'; name: 'count_words'; callId: string; arguments: z.infer<typeof countArgs>; result: string };
export type Exchange = (request: Request) => Promise<{ apiKey?: string }>;
