import { useEffect, useState } from "react";
import { ApiError, apiJson } from "../api";
import { parseSessionSubagents, type SessionSubagent } from "./sessionSubagents";
import { useRevisionRefresh } from "./useRevisionRefresh";

const emptyAgents: readonly SessionSubagent[] = [];

export function isTransientSubagentFailure(error: unknown) {
  return error instanceof TypeError || (error instanceof DOMException && error.name === "TimeoutError")
    || (error instanceof ApiError && [408, 429, 500, 502, 503, 504].includes(error.status));
}

function subagentRetryDelay(error: unknown, attempt: number) {
  const delay = [500, 2000][attempt];
  if (delay === undefined || !isTransientSubagentFailure(error)) return;
  const now = Date.now();
  const wait = error instanceof ApiError ? Math.max(delay, error.retryAfterDeadline(now) - now) : delay;
  if (wait <= 2_147_483_647) return wait;
}

export function useSubagentRefresh(scope: string | null, revision: string, read: (signal: AbortSignal) => Promise<void>) {
  const refresh = useRevisionRefresh(scope ?? "", revision, scope !== null, read, subagentRetryDelay);
  useEffect(() => {
    if (!scope) return;
    window.addEventListener("focus", refresh);
    window.addEventListener("online", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      window.removeEventListener("online", refresh);
    };
  }, [scope, refresh]);
  return refresh;
}

export function useSessionSubagents(sessionId: string | null, revision: string, running: boolean) {
  const [snapshot, setSnapshot] = useState<{ sessionId: string; agents: readonly SessionSubagent[] } | null>(null);
  const [failedSession, setFailedSession] = useState<string | null>(null);
  const refresh = useSubagentRefresh(sessionId, `${revision}:${running}`, async signal => {
    if (!sessionId) return;
    try {
      const value = await apiJson(`/api/sessions/${encodeURIComponent(sessionId)}/subagents`, { signal });
      const agents = parseSessionSubagents(value, sessionId);
      if (!signal.aborted) {
        setSnapshot({ sessionId, agents });
        setFailedSession(null);
      }
    } catch (error) {
      if (signal.aborted) return;
      if (!isTransientSubagentFailure(error)) setSnapshot(null);
      setFailedSession(sessionId);
      throw error;
    }
  });
  return { agents: snapshot?.sessionId === sessionId ? snapshot.agents : emptyAgents, refresh, unavailable: sessionId !== null && failedSession === sessionId };
}
