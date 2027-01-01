import type { protocol } from '@openai/agents';
import { z } from 'zod';
import { modelFields } from './clients.js';
import { localGrant, type LocalSession, type Outcome } from './local-client.js';

// Matches the byte limit of the supervisor's shared stdout reader.
export const maxFrameBytes = 4 * 1024 * 1024;
export const maxTurns = 8;
export class FrameTooLarge extends Error {}

const text = z.string().refine(value => !/[\0\p{Cs}]/u.test(value));
const nonblank = text.refine(value => !!value.trim());

const userMessage = z.strictObject({
  role: z.literal('user'), content: z.string(),
  images: z.array(z.string().regex(/^data:image\/(?:png|jpeg|webp);base64,[a-zA-Z0-9+/]+=*$/)).optional(),
});

const remoteTool = z.strictObject({
  name: z.string().regex(/^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$/),
  description: z.string(),
  inputSchema: z.looseObject({
    type: z.literal('object'),
    properties: z.record(z.string(), z.record(z.string(), z.unknown())).default({}),
    required: z.array(z.string()).default([]),
  }),
});
export type RemoteTool = z.infer<typeof remoteTool>;

export const runInput = z.strictObject({
  op: z.literal('run'),
  id: z.string().min(1),
  ...modelFields,
  baseUrl: z.url({ protocol: /^https?$/ }),
  thinkingMode: z.string(),
  headers: z.strictObject({
    'CommandCode-Session-Id': z.string().optional(),
    'User-Agent': z.string().optional(),
    'x-opencode-session': z.string().optional(),
  }),
  replay: z.array(z.strictObject({ response: z.record(z.string(), z.unknown()) })).max(maxTurns),
  messages: z.array(z.discriminatedUnion('role', [
    z.strictObject({ role: z.literal('assistant'), content: z.string() }),
    userMessage,
  ])).nonempty(),
  instructions: z.string(),
  tools: z.boolean(),
  workspaceTools: z.array(remoteTool).optional(),
  context: z.strictObject({
    window: z.int().positive(),
    retry: z.enum(['shorten', 'resume', 'used']).optional(),
    rejectedTurn: z.int().nonnegative().optional(),
    replayInputTokens: z.int().nonnegative().optional(),
    turnEnds: z.array(z.int().positive()),
    summary: z.strictObject({ through: z.int().positive(), text: nonblank }).optional(),
  }).optional(),
}).refine(({ context, messages, replay }) => !context || (
  context.turnEnds.every((end, i, ends) =>
    end > (ends[i - 1] ?? 0) && end < messages.length && messages[end - 1].role === 'assistant') &&
  (context.retry !== 'resume' || context.summary !== undefined) &&
  (context.retry === 'used'
    ? context.rejectedTurn !== undefined && context.rejectedTurn < replay.length
    : context.rejectedTurn === undefined) &&
  (context.replayInputTokens === undefined || (replay.length > 0 && context.retry !== 'resume')) &&
  (!context.summary || context.turnEnds.includes(context.summary.through))
));

export const reply = z.strictObject({
  local: localGrant.optional(), authorized: z.boolean().optional(),
  messages: z.array(userMessage).nonempty().optional(), waiting: z.literal(true).optional(),
  op: z.literal('reply'), id: z.string(), ok: z.boolean(), apiKey: z.string().optional(), result: z.string().optional(),
});
export type Reply = z.infer<typeof reply>;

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

const task = z.strictObject({ task_id: text.regex(/^subagent\.run:[0-9a-f]{16}$/) });
const spawn = z.strictObject({ description: nonblank, prompt: nonblank });
export const interactiveArgs = {
  publish_artifact: z.strictObject({ input_ref: inputRef }),
  request_user_input: z.strictObject({
    question: nonblank.max(4096), options: z.array(nonblank.max(512)).max(8),
  }),
  spawn_agent: spawn,
  followup_task: spawn.extend({ agent_id: text.regex(/^agent-[0-9a-f]{16}$/) }),
  wait_agent: task,
  interrupt_agent: task,
  list_agents: z.strictObject({}),
};

export const remoteArgs = z.record(z.string(), z.unknown());

export function toolSchemas(input: RunInput) {
  const schemas = new Map<string, z.ZodType>();
  if (!input.tools) return schemas;
  for (const [name, schema] of Object.entries(toolArgs)) schemas.set(name, schema);
  if (input.workspaceTools) {
    for (const [name, schema] of Object.entries(interactiveArgs)) schemas.set(name, schema);
    for (const { name } of input.workspaceTools) {
      // The host validates each remote contract just before invocation.
      schemas.set(name, remoteArgs);
    }
  }
  return schemas;
}

export type RunInput = z.infer<typeof runInput>;
export type Usage = Record<string, number> | null;
export type Status = 'success' | 'not_sent' | 'unmetered_rejection' | 'error' | 'cancelled';
export type Turn = protocol.StreamEventResponseCompleted['response'];
export type MaterialTool = Exclude<keyof typeof toolArgs, 'count_words'>;
export type ContextEstimate = {
  messageTokens: number;
  systemPromptTokens: number;
  systemToolTokens: number;
  workspaceTools: { name: string; tokens: number }[];
};
export type Request =
  | { op: 'reserve'; fingerprint: string; summaryThrough?: number }
  | { op: 'contextExceeded' }
  | { op: 'settle'; status: Status; usage: Usage; error: string; response?: Turn; contextEstimate?: ContextEstimate }
  | { op: 'text'; text: string }
  | { op: 'continue'; finalOutput: string }
  | { op: 'authorizeLocal'; callId: string }
  | { op: 'finishLocal'; callId: string; outcome: Outcome }
  | { op: 'beginTool'; name: string; callId: string; arguments: Record<string, unknown> };
export type Exchange = (request: Request, signal?: AbortSignal, session?: LocalSession) => Promise<Omit<Reply, 'op' | 'id' | 'ok'>>;
