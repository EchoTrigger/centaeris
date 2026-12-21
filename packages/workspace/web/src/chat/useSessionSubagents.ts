import { useEffect, useState } from "react";
import { apiJson } from "../api";
import { parseSessionSubagents, type SessionSubagent } from "./sessionSubagents";
import { useRevisionRefresh } from "./useRevisionRefresh";

const emptyAgents: readonly SessionSubagent[] = [];

// The stream coalesces replayed revisions. Reconcile on reconnect even if
// the last revision was received but its HTTP read never completed.
export function useSubagentRefresh(scope: string | null, revision: string, read: (signal: AbortSignal) => Promise<void>) {
  const refresh = useRevisionRefresh(scope ?? "", revision, scope !== null, read);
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
  const refresh = useSubagentRefresh(sessionId, `${revision}:${running}`, async signal => {
    if (!sessionId) return;
    try {
      const value = await apiJson(`/api/sessions/${encodeURIComponent(sessionId)}/subagents`, { signal });
      const agents = parseSessionSubagents(value, sessionId);
      if (!signal.aborted) setSnapshot({ sessionId, agents });
    } catch (error) {
      if (!signal.aborted) console.error("Session subagents unavailable", { sessionId, error });
    }
  });
  return { agents: snapshot?.sessionId === sessionId ? snapshot.agents : emptyAgents, refresh };
}
