import { validateCitationSnapshot, type CitationSummary } from "./citationSnapshot.ts";
import type { TranscriptBlock } from "./transcriptContract.ts";

export type CitationTool = { sourceSequence: string; callId: string };
export type CitationBinding = Readonly<{ agentRunId: string; citations: readonly CitationSummary[] }>;
export type CitationBindings = ReadonlyMap<string, CitationBinding>;
type Snapshot = { bindings: CitationBindings; error: boolean };

export function citationsForAnswer(
  answer: TranscriptBlock | null,
  processIds: readonly string[],
  read: (id: string) => TranscriptBlock | null,
  bindings: CitationBindings,
): CitationSummary[] {
  const runId = answer?.presentation?.agentRunId;
  if (!runId) return [];
  const citations = new Map<string, CitationSummary>();
  for (const id of processIds) {
    const tool = read(id);
    if (tool?.body.kind !== "tool") continue;
    const binding = bindings.get(tool.orderKey.sourceSequence);
    if (binding?.agentRunId !== runId) continue;
    for (const citation of binding.citations) {
      if (citation.sourceToolCallId === tool.body.callId && !citations.has(citation.citationId)) {
        citations.set(citation.citationId, citation);
      }
    }
  }
  return [...citations.values()];
}

// A reader belongs to exactly one displayed Session. Each response replaces the
// loaded tool bindings, so replay and reconnect never append duplicate citations.
export function createTranscriptCitationReader(
  sessionId: string,
  load: (sequences: string[], signal: AbortSignal) => Promise<unknown>,
) {
  let snapshot: Snapshot = { bindings: new Map(), error: false };
  let disposed = false;
  let revision = 0;
  let abort: AbortController | null = null;
  const listeners = new Set<() => void>();
  return {
    getSnapshot: () => snapshot,
    subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
    async refresh(tools: readonly CitationTool[]) {
      const request = ++revision;
      abort?.abort();
      const controller = new AbortController();
      abort = controller;
      if (disposed) return;
      try {
        const expected = new Map(tools.map(tool => [tool.sourceSequence, tool.callId]));
        const sequences = [...expected.keys()];
        const bindings = new Map<string, CitationBinding>();
        for (let offset = 0; offset < sequences.length; offset += 128) {
          const batch = sequences.slice(offset, offset + 128);
          const value = await load(batch, AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])) as {
            sessionId: string; bindings: { sourceSequence: string; sourceToolCallId: string; snapshot: unknown }[];
          };
          if (disposed || request !== revision) return;
          if (!value || value.sessionId !== sessionId || !Array.isArray(value.bindings)
            || Object.keys(value).sort().join(",") !== "bindings,sessionId") throw Error("invalid citation bindings");
          for (const binding of value.bindings) {
            if (!binding || Object.keys(binding).sort().join(",") !== "snapshot,sourceSequence,sourceToolCallId"
              || !batch.includes(binding.sourceSequence) || bindings.has(binding.sourceSequence)
              || expected.get(binding.sourceSequence) !== binding.sourceToolCallId) throw Error("invalid citation tool binding");
            const runId = (binding.snapshot as { agentRunId?: unknown })?.agentRunId;
            if (typeof runId !== "string" || !runId) throw Error("missing citation run");
            const validated = validateCitationSnapshot(binding.snapshot, sessionId, runId);
            if (validated.citations.some(c => c.sourceToolCallId !== binding.sourceToolCallId)) throw Error("citation call mismatch");
            bindings.set(binding.sourceSequence, { agentRunId: runId, citations: validated.citations });
          }
        }
        if (disposed || request !== revision) return;
        snapshot = { bindings, error: false };
      } catch {
        if (disposed || request !== revision) return;
        snapshot = { ...snapshot, error: true };
      }
      listeners.forEach(listener => listener());
    },
    dispose() { disposed = true; revision += 1; abort?.abort(); listeners.clear(); },
  };
}
