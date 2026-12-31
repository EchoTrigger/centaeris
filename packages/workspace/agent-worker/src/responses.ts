import type OpenAI from 'openai';
import type { CompletionObserver } from './completion.js';

// Check raw SDK identities. A response.completed snapshot is authoritative
// only if it describes the same response, calls and items seen in deltas.
export class ResponsesObserver {
  private id?: string;
  private items = new Map<number, string>();
  private calls = new Map<number, string>();
  private names = new Map<number, string>();
  complete = false;

  observe(event: OpenAI.Responses.ResponseStreamEvent, completion: CompletionObserver) {
    if (this.complete) throw Error('Unexpected event after response');
    if ('response' in event) {
      const { id, status, usage, output } = event.response;
      if (!id || typeof id !== 'string' || this.id && this.id !== id) throw Error('Unexpected response');
      this.id = id;
      if (event.type === 'response.failed' || event.type === 'response.incomplete' ||
          event.type === 'response.completed') {
        completion.observeUsage(usage);
        if (event.response.incomplete_details?.reason === 'max_output_tokens') completion.truncated = true;
        if (event.type !== 'response.completed') return; // OpenAIResponsesModel rejects the failure.
        if (status !== 'completed' || event.response.error) throw Error('Unsuccessful response');
        for (const [index, item] of output.entries()) this.check(index, item);
        if (this.items.size !== output.length || new Set(this.items.values()).size !== output.length) {
          throw Error('Invalid response output');
        }
        this.complete = true;
      }
    } else if ('output_index' in event) {
      if ('item' in event) this.check(event.output_index, event.item);
      else if ('item_id' in event) this.record(this.items, event.output_index, event.item_id);
    }
  }

  private check(index: number, item: OpenAI.Responses.ResponseOutputItem) {
    this.record(this.items, index, item.id);
    if (item.type === 'function_call') {
      this.record(this.calls, index, item.call_id);
      this.record(this.names, index, item.name);
    } else if (this.calls.has(index)) throw Error('Changed response item');
  }

  private record(ids: Map<number, string>, index: number, id?: string) {
    if (!Number.isSafeInteger(index) || index < 0 || typeof id !== 'string' || !id ||
        ids.has(index) && ids.get(index) !== id) throw Error('Invalid output identity');
    ids.set(index, id);
  }
}
