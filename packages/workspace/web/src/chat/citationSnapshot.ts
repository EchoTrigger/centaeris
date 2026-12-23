export type CitationPassage = { startLine: number; endLine: number; pageStart: number | null; pageEnd: number | null };
export type CitationSummary = {
  citationId: string; inputRef: string; displayName: string; sourceToolCallId: string; sourceUrl: string;
  passage: CitationPassage | null;
};
export type AnswerReference = { ref: string; citationId: string; number: number };
export type CitationSnapshot = {
  schema: "workspace.citations.v3"; sessionId: string; agentRunId: string;
  throughSequence: number; citations: CitationSummary[];
  answer: { sourceSequence: string | null; references: AnswerReference[] } | null;
};

export function exact(value: unknown, keys: string[]): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}

function ordered(start: unknown, end: unknown) {
  return typeof start === "number" && Number.isSafeInteger(start) && start > 0
    && typeof end === "number" && Number.isSafeInteger(end) && end >= start;
}

function validPassage(value: unknown) {
  return value === null || (exact(value, ["startLine", "endLine", "pageStart", "pageEnd"])
    && ordered(value.startLine, value.endLine)
    && ((value.pageStart === null && value.pageEnd === null) || ordered(value.pageStart, value.pageEnd)));
}

export function validateCitationSnapshot(value: unknown, sessionId: string, agentRunId: string, scope: "run" | "tool" = "run"): CitationSnapshot {
  if (!exact(value, ["schema", "sessionId", "agentRunId", "throughSequence", "citations", "answer"])
    || value.schema !== "workspace.citations.v3" || value.sessionId !== sessionId || value.agentRunId !== agentRunId
    || !Number.isSafeInteger(value.throughSequence) || (value.throughSequence as number) < 0 || !Array.isArray(value.citations)) {
    throw new Error("citation snapshot invalid");
  }
  const ids = new Set();
  for (const citation of value.citations) {
    if (!exact(citation, ["citationId", "inputRef", "displayName", "sourceToolCallId", "sourceUrl", "passage"])
      || !validPassage(citation.passage)
      || [citation.citationId, citation.inputRef, citation.displayName, citation.sourceToolCallId].some((v) => typeof v !== "string" || !v)
      || !/^[A-Za-z0-9:_-]+$/.test(citation.citationId as string)
      || citation.sourceUrl !== `/api/citations/${citation.citationId}` || ids.has(citation.citationId)) {
      throw new Error("citation summary invalid");
    }
    ids.add(citation.citationId);
  }
  const { answer } = value;
  if (answer !== null) {
    if (!exact(answer, ["sourceSequence", "references"]) || !Array.isArray(answer.references)
      || (answer.sourceSequence === null ? answer.references.length !== 0
        : typeof answer.sourceSequence !== "string" || !/^[1-9][0-9]*$/.test(answer.sourceSequence))) {
      throw new Error("citation answer invalid");
    }
    const refs = new Set<string>();
    let previous = 0;
    for (const reference of answer.references) {
      if (!exact(reference, ["ref", "citationId", "number"])
        || typeof reference.ref !== "string" || !/^S[1-9][0-9]*$/.test(reference.ref) || refs.has(reference.ref)
        || typeof reference.number !== "number" || !Number.isSafeInteger(reference.number) || reference.number <= previous
        || (scope === "run" && reference.number !== previous + 1) || !ids.delete(reference.citationId)) {
        throw new Error("citation answer reference invalid");
      }
      previous = reference.number;
      refs.add(reference.ref);
    }
  }
  return value as CitationSnapshot;
}

export function createCitationRefresher(options: {
  sessionId: string; agentRunId: string; load(signal: AbortSignal): Promise<unknown>;
  apply(snapshot: CitationSnapshot): void;
}) {
  const abort = new AbortController();
  let disposed = false;
  let dirty = false;
  let running: Promise<void> | null = null;
  return {
    request(): Promise<void> {
      if (disposed) return Promise.resolve();
      dirty = true;
      if (running) return running;
      running = (async () => {
        while (dirty && !disposed) {
          dirty = false;
          const value = await options.load(AbortSignal.any([abort.signal, AbortSignal.timeout(10000)]));
          if (!disposed) options.apply(validateCitationSnapshot(value, options.sessionId, options.agentRunId));
        }
      })().finally(() => { running = null; });
      return running;
    },
    dispose() { disposed = true; abort.abort(); },
  };
}
