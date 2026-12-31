import { createInterface } from 'node:readline';
import { z } from 'zod';
import { FrameTooLarge, maxFrameBytes, reply, runInput, type Reply, type Request } from './protocol.js';
import { LocalExecution } from './local-execution.js';
import { runAgent } from './runner.js';

const command = z.discriminatedUnion('op', [
  runInput,
  z.strictObject({ op: z.literal('abort'), id: z.string() }),
  reply,
]);

function send(message: object) {
  const frame = JSON.stringify(message) + '\n';
  if (Buffer.byteLength(frame) > maxFrameBytes) throw new FrameTooLarge();
  process.stdout.write(frame);
}

class WorkerChannel {
  readonly controller = new AbortController();
  readonly signal = AbortSignal.any([this.controller.signal, AbortSignal.timeout(120_000)]);
  reply?: (reply: Reply) => void;
  private tail = Promise.resolve();

  readonly local = new LocalExecution(this.signal);

  private sendRequest(id: string, request: Request, signal: AbortSignal) {
    return new Promise<Reply>((resolve, reject) => {
      if (signal.aborted && request.op !== 'settle') {
        reject(Error('Cancelled'));
        return;
      }
      send({ id, ...request });
      this.reply = reply => {
        this.reply = undefined;
        if (reply.ok) resolve(reply);
        else reject(Error('Request denied'));
      };
    });
  }

  exchange(id: string, request: Request, signal = this.signal) {
    const result = this.tail.then(async () => {
      const response = await this.sendRequest(id, request, signal);
      if (!response.local) return response;
      if (request.op !== 'beginTool') throw Error('Unexpected local grant');
      const callId = request.callId;
      const outcome = await this.local.perform(response.local, async () =>
        (await this.sendRequest(id, { op: 'authorizeLocal', callId }, signal)).authorized === true);
      return this.sendRequest(id, { op: 'finishLocal', callId, outcome }, signal);
    });
    this.tail = result.then(() => {}, () => {});
    return result;
  }
}

const runs = new Map<string, WorkerChannel>();
const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
try {
  for await (const line of lines) {
    const message = command.parse(JSON.parse(line));
    const { id } = message;
    const current = runs.get(id);
    if (message.op === 'run' && !current) {
      const run = new WorkerChannel();
      runs.set(id, run);
      runAgent(message, (request, signal) => run.exchange(id, request, signal), run.signal).finally(() => run.local.close()).then(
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
