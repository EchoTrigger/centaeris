import { useEffect, useMemo, useState } from "react";
import { apiJson } from "../api";
import { validateCitationSnapshot, type CitationSnapshot } from "./citationSnapshot";

// The leading turn may have an answer but no loaded tool blocks. Its committed
// answer still supplies the run ID for the independently authorized snapshot.
export function useAnswerRunCitations(sessionId: string | null, runId: string | null, viewEpoch: number, sourceHighWater: string) {
  const scope = useMemo(() => sessionId && runId ? { sessionId, runId, viewEpoch } : null, [sessionId, runId, viewEpoch]);
  const [state, setState] = useState<{ scope: typeof scope; snapshot: CitationSnapshot | null } | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    void sourceHighWater;
    void attempt;
    if (!scope) return;
    const { sessionId, runId } = scope;
    const controller = new AbortController();
    const path = `/api/sessions/${encodeURIComponent(sessionId)}/agent-runs/${encodeURIComponent(runId)}/citations`;
    void apiJson<unknown>(path, { signal: controller.signal, timeoutMs: 10000 }).then(value => {
      if (!controller.signal.aborted) setState({ scope, snapshot: validateCitationSnapshot(value, sessionId, runId) });
    }).catch(() => {
      if (!controller.signal.aborted) setState({ scope, snapshot: null });
    });
    return () => controller.abort();
  }, [scope, sourceHighWater, attempt]);
  const current = state?.scope === scope ? state : null;
  return {
    citations: current?.snapshot?.citations,
    error: current?.snapshot === null,
    retry() {
      setState(null);
      setAttempt(value => value + 1);
    },
  };
}
