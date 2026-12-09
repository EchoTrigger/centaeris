import { useEffect, useMemo, useState } from "react";
import { apiJson } from "../api";
import { validateCitationSnapshot, type CitationSnapshot } from "./citationSnapshot";

// The leading turn may have an answer but no loaded tool blocks. Its committed
// answer still supplies the run ID for the independently authorized snapshot.
export function useAnswerRunCitations(sessionId: string | null, runId: string | null, viewEpoch: number, sourceHighWater: string) {
  const scope = useMemo(() => sessionId && runId ? { sessionId, runId, viewEpoch } : null, [sessionId, runId, viewEpoch]);
  const [state, setState] = useState<{ scope: typeof scope; snapshot: CitationSnapshot } | null>(null);
  useEffect(() => {
    void sourceHighWater;
    if (!scope) return;
    const { sessionId, runId } = scope;
    const controller = new AbortController();
    const path = `/api/sessions/${encodeURIComponent(sessionId)}/agent-runs/${encodeURIComponent(runId)}/citations`;
    void apiJson<unknown>(path, { signal: controller.signal, timeoutMs: 10000 }).then(value => {
      if (!controller.signal.aborted) setState({ scope, snapshot: validateCitationSnapshot(value, sessionId, runId) });
    }).catch(() => {
      if (!controller.signal.aborted) setState(null);
    });
    return () => controller.abort();
  }, [scope, sourceHighWater]);
  return state?.scope === scope ? state.snapshot.citations : undefined;
}
