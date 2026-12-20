import { validateCitationSnapshot, type AnswerReference, type CitationSnapshot, type CitationSummary } from "./citationSnapshot.ts";
import type { TranscriptBlock } from "./transcriptContract.ts";

export type CitationTool = { sourceSequence: string; callId: string };
export type CitationBinding = Readonly<Pick<CitationSnapshot, "agentRunId" | "answer" | "citations">>;
export type AnswerCitation = { citation: CitationSummary; reference?: AnswerReference };
export type CitationBindings = ReadonlyMap<string, CitationBinding>;
type Snapshot = { bindings: CitationBindings; error: boolean };

export function citationsForAnswer(
  answer: TranscriptBlock | null,
  processIds: readonly string[],
  read: (id: string) => TranscriptBlock | null,
  bindings: CitationBindings,
  runSnapshot?: CitationSnapshot | null,
): AnswerCitation[] {
  const runId = answer?.presentation?.agentRunId;
  if (!runId || !answer) return [];
  const citations = new Map<string, CitationSummary>();
  const references: AnswerReference[] = [];
  let explicit = false;
  function collect(binding: CitationBinding, callId?: string) {
    if (binding.agentRunId !== runId) return;
    if (binding.answer !== null) {
      explicit = true;
      if (binding.answer.sourceSequence !== answer?.orderKey.sourceSequence) return;
      references.push(...binding.answer.references);
    }
    for (const citation of binding.citations) {
      if (callId === undefined || citation.sourceToolCallId === callId) {
        citations.set(citation.citationId, citation);
      }
    }
  }
  if (runSnapshot) collect(runSnapshot);
  else for (const id of processIds) {
    const tool = read(id);
    if (tool?.body.kind !== "tool" || typeof tool.body.callId !== "string") continue;
    const binding = bindings.get(tool.orderKey.sourceSequence);
    if (binding) collect(binding, tool.body.callId);
  }
  if (!explicit) return [...citations.values()].map(citation => ({ citation }));
  return references.sort((a, b) => a.number - b.number).flatMap(reference => {
    const citation = citations.get(reference.citationId);
    if (!citation) return [];
    citations.delete(reference.citationId);
    return [{ citation, reference }];
  });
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
            const validated = validateCitationSnapshot(binding.snapshot, sessionId, runId, "tool");
            if (validated.citations.some(c => c.sourceToolCallId !== binding.sourceToolCallId)) throw Error("citation call mismatch");
            bindings.set(binding.sourceSequence, { agentRunId: runId, citations: validated.citations, answer: validated.answer });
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
