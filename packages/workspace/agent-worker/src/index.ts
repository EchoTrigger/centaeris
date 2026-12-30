import { createInterface } from 'node:readline';
import { z } from 'zod';
import { runInput, type Request } from './protocol.js';

process.env.OPENAI_AGENTS_DONT_LOG_MODEL_DATA = '1';
process.env.OPENAI_AGENTS_DONT_LOG_TOOL_DATA = '1';
const { execute } = await import('./runner.js');

const command = z.discriminatedUnion('op', [
  runInput,
  z.strictObject({ op: z.literal('abort'), id: z.string() }),
  z.strictObject({ op: z.literal('reply'), id: z.string(), ok: z.boolean(), apiKey: z.string().optional(), result: z.string().optional() }),
]);
type Reply = Extract<z.infer<typeof command>, { op: 'reply' }>;

function send(message: object) {
  process.stdout.write(JSON.stringify(message) + '\n');
}

class Run {
  readonly controller = new AbortController();
  reply?: (reply: Reply) => void;
  private tail = Promise.resolve();

  exchange(id: string, request: Request) {
    const result = this.tail.then(() => new Promise<Reply>((resolve, reject) => {
      if (this.controller.signal.aborted && request.op !== 'settle') {
        reject(Error('Cancelled'));
        return;
      }
      this.reply = reply => {
        this.reply = undefined;
        if (reply.ok) resolve(reply);
        else reject(Error('Request denied'));
      };
      send({ id, ...request });
    }));
    this.tail = result.then(() => {}, () => {});
    return result;
  }
}

const runs = new Map<string, Run>();
const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
try {
  for await (const line of lines) {
    const message = command.parse(JSON.parse(line));
    const { id } = message;
    const current = runs.get(id);
    if (message.op === 'run' && !current) {
      const run = new Run();
      runs.set(id, run);
      const signal = AbortSignal.any([run.controller.signal, AbortSignal.timeout(120_000)]);
      execute(message, request => run.exchange(id, request), signal).then(
        () => send({ id, op: 'done', ok: true }),
        () => send({ id, op: 'done', ok: false }),
      ).finally(() => runs.delete(id));
    } else if (message.op === 'abort') {
      current?.controller.abort();
    } else if (message.op === 'reply' && current?.reply) {
      current.reply(message);
    } else {
      throw Error('Invalid command');
    }
  }
} catch {
  process.exitCode = 1;
} finally {
  for (const run of runs.values()) run.controller.abort();
  lines.close();
}
