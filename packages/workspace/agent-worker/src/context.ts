import { user, type AgentInputItem, type CallModelInputFilterArgs } from '@openai/agents';
import type { ContextEstimate, Exchange, RunInput } from './protocol.js';
import {
  COMPACTION_SUMMARY_PREFIX, COMPACTION_SUMMARY_SUFFIX, SUMMARIZATION_PROMPT,
  SUMMARIZATION_SYSTEM_PROMPT, UPDATE_SUMMARIZATION_PROMPT,
} from './third-party/pi-prompts.js';

type Context = NonNullable<RunInput['context']>;
type Summarize = (through: number, instructions: string, prompt: string, maxTokens: number) => Promise<string>;

const charsPerToken = 3.5;
const imageChars = 4800;

function tokens(text: string) {
  return Math.ceil(text.length / charsPerToken);
}

type ProjectedRequest = {
  instructions?: string;
  system?: string;
  messages?: { role?: string }[];
  input?: { role?: string }[];
  tools?: { name?: string; function?: { name: string } }[];
};

// Measure the final provider projection, including restored turns and tool results.
// Image transport bytes are not prompt text. Use the same allowance as the budget.
export function contextEstimate(body: ProjectedRequest, bindings: RunInput['workspaceTools']): ContextEstimate {
  const workspace = new Set(bindings?.map(tool => tool.name));
  const estimate: ContextEstimate = {
    messageTokens: 0, systemPromptTokens: tokens(body.instructions ?? body.system ?? ''),
    systemToolTokens: 0, workspaceTools: [],
  };
  for (const message of body.messages ?? body.input ?? []) {
    let images = 0;
    const text = JSON.stringify(message, (_, value) => {
      if (value?.type === 'input_image' || value?.type === 'image_url' || value?.type === 'image') {
        images++;
        return undefined;
      }
      return value;
    });
    if (message.role === 'system' || message.role === 'developer') estimate.systemPromptTokens += tokens(text);
    else estimate.messageTokens += Math.ceil((text.length + images * imageChars) / charsPerToken);
  }
  for (const tool of body.tools ?? []) {
    const name = tool.function?.name ?? tool.name;
    const count = tokens(JSON.stringify(tool));
    if (name && workspace.has(name)) estimate.workspaceTools.push({ name, tokens: count });
    else estimate.systemToolTokens += count;
  }
  return estimate;
}

function itemTokens(item: AgentInputItem, reasoning: Map<string, string>) {
  if ('role' in item) {
    if (typeof item.content === 'string') return tokens(item.content);
    let chars = 0;
    for (const part of item.content) {
      if (part.type === 'input_image') chars += imageChars;
      else if ('text' in part) chars += part.text.length;
    }
    return Math.ceil(chars / charsPerToken);
  }
  if (item.type === 'function_call') {
    return tokens(item.name + item.callId + item.arguments + (reasoning.get(item.callId) ?? ''));
  }
  if (item.type === 'function_call_result') {
    const result = item.output;
    if (typeof result === 'string') return tokens(result);
    if (!Array.isArray(result) && result.type === 'text') return tokens(result.text);
  }
  return tokens(JSON.stringify(item));
}

function summaryLimit(window: number, input: number, maxTokens: number) {
  const margin = Math.max(4096, Math.ceil(input * 0.15));
  let room = window - input - margin;
  if (room < 32768) room = Math.min(32768, window - input - 4096);
  return Math.min(maxTokens, Math.max(1, room));
}

const identifier = /[a-z0-9]+(?:[-_.:/][a-z0-9]+)*/gi;

function references(text: string) {
  const wanted = [];
  for (const { 0: id, index } of text.matchAll(identifier)) {
    const quotes = text[index - 1] + text[index + id.length];
    if (id.length <= 128 && (quotes === '""' || quotes === '“”' || quotes === '``' ||
        (/[a-z]/i.test(id) && /\d/.test(id)))) wanted.push(id);
  }
  return wanted;
}

// Only an exact identifier unique across all authorized turns can restore an original.
function referencedTurns(items: AgentInputItem[], run: RunInput, ends: number[]) {
  const wanted = new Set<string>();
  for (const item of items.slice(run.messages.length - 1)) {
    if (!('role' in item) || item.role !== 'user') continue;
    const text = typeof item.content === 'string' ? item.content
      : item.content.filter(part => part.type === 'input_text').map(part => part.text).join('\n');
    for (const ref of references(text)) wanted.add(ref);
  }
  const hits = new Map<string, number>();
  if (wanted.size) {
    for (const [i, end] of ends.entries()) {
      for (const message of run.messages.slice(ends[i - 1] ?? 0, end)) {
        for (const [ref] of message.content.matchAll(identifier)) {
          if (wanted.has(ref)) hits.set(ref, (hits.get(ref) ?? i) === i ? i : -1);
        }
      }
    }
  }
  return new Set(hits.values());
}

export class ContextWindow {
  private summary: Context['summary'];
  private native?: { length: number; prefix: string; tokens: number };
  private original: AgentInputItem[] = [];
  private fixed = 0;
  private rejectedTurns?: Set<number>;

  constructor(
    private run: RunInput, private context: Context, private exchange: Exchange,
    private reasoning: Map<string, string>, private summarize: Summarize,
  ) {
    this.summary = context.summary;
  }

  record(input: string | AgentInputItem[], promptTokens?: number) {
    if (typeof input === 'string' || promptTokens == null) return;
    this.native = { length: input.length, prefix: JSON.stringify(input), tokens: promptTokens };
  }

  replay(inputTokens?: number) {
    const { window, replayInputTokens } = this.context;
    // A newer summary invalidates the SDK count for the preceding request.
    const count = replayInputTokens ?? (this.summary ? undefined : inputTokens || undefined);
    if (count != null) this.record(this.project(window - this.run.maxOutputTokens), count);
  }

  async filter({ agent, modelData }: CallModelInputFilterArgs, retry: Context['retry'], turn: number) {
    if (turn === this.context.rejectedTurn) {
      this.rejectedTurns = referencedTurns(modelData.input, this.run, this.context.turnEnds);
    }
    if (turn < this.run.replay.length - 1) return modelData;
    this.original = modelData.input;
    this.fixed = tokens(modelData.instructions ?? '') + (agent.tools.length ? tokens(JSON.stringify(agent.tools)) : 0);
    if (this.run.replay[turn]) return modelData;
    return { ...modelData, input: await this.prepare(retry) };
  }

  async exceeded(): Promise<never> {
    await this.exchange({ op: 'contextExceeded' });
    throw Error('Context window exceeded');
  }

  private estimate(items: AgentInputItem[], native = true) {
    const previous = native && this.native;
    if (previous && previous.prefix === JSON.stringify(items.slice(0, previous.length))) {
      return previous.tokens + this.count(items.slice(previous.length));
    }
    return this.fixed + this.count(items);
  }

  private count(items: AgentInputItem[]) {
    return items.reduce((n, item) => n + itemTokens(item, this.reasoning), 0);
  }

  private project(limit: number) {
    const { summary, original } = this;
    if (!summary) return original;
    const { turnEnds } = this.context;
    const prefix = user(COMPACTION_SUMMARY_PREFIX + summary.text + COMPACTION_SUMMARY_SUFFIX);
    const retained = original.slice(summary.through);
    const restored: AgentInputItem[] = [];
    const hits = referencedTurns(original, this.run, turnEnds);
    let remaining = limit - this.estimate([prefix, ...retained], false);
    for (const [i, end] of turnEnds.entries()) {
      if (end > summary.through) break;
      if (!hits.has(i) || this.rejectedTurns?.has(i)) continue;
      const turn = original.slice(turnEnds[i - 1] ?? 0, end);
      const cost = this.count(turn);
      if (cost > remaining) continue;
      remaining -= cost;
      restored.push(...turn);
    }
    const projected = [prefix, ...restored, ...retained];
    if (restored.length && this.estimate(projected) > limit) return [prefix, ...retained];
    return projected;
  }

  async prepare(retry: Context['retry'], rejected?: AgentInputItem[]) {
    const { window, turnEnds } = this.context;
    let limit = window - this.run.maxOutputTokens;
    if (retry === 'shorten') {
      rejected ??= this.project(limit);
      limit = Math.min(limit, this.estimate(rejected, false) - 1);
    }
    // Keep the rejected originals out of all subsequent tool and supplement requests.
    if (retry === 'shorten' || retry === 'resume') {
      this.rejectedTurns = referencedTurns(this.original, this.run, turnEnds);
    }
    const current = this.project(limit);
    if (this.estimate(current, !rejected) <= limit) return current;
    if (retry === 'resume') return this.exceeded();

    let cut = turnEnds.length;
    let recent = this.count(this.original.slice(turnEnds.at(-1) ?? 0));
    while (cut > 0 && recent < 20_000) {
      recent += this.count(this.original.slice(turnEnds[cut - 2] ?? 0, turnEnds[cut - 1]));
      cut--;
    }
    const through = turnEnds[cut - 1] ?? 0;
    const start = this.summary?.through ?? 0;
    if (through <= start || this.estimate(this.original.slice(through), false) >= limit) return this.exceeded();

    const conversation = this.run.messages.slice(start, through)
      .filter(m => m.role === 'assistant' || m.content)
      .map(m => (m.role === 'user' ? '[User]: ' : '[Assistant]: ') + m.content).join('\n\n');
    let prompt = `<conversation>\n${conversation}\n</conversation>\n\n`;
    if (this.summary) prompt += `<previous-summary>\n${this.summary.text}\n</previous-summary>\n\n`;
    prompt += this.summary ? UPDATE_SUMMARIZATION_PROMPT : SUMMARIZATION_PROMPT;
    const input = tokens(SUMMARIZATION_SYSTEM_PROMPT) + tokens(prompt);
    const maxTokens = summaryLimit(window, input, this.run.maxOutputTokens);
    if (input + maxTokens > window) return this.exceeded();

    const text = await this.summarize(through, SUMMARIZATION_SYSTEM_PROMPT, prompt, maxTokens);
    this.summary = { through, text };
    this.native = undefined;
    const next = this.project(limit);
    return this.estimate(next) <= limit ? next : this.exceeded();
  }
}
