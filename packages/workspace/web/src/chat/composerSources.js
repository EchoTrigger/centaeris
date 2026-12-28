import { useCallback, useEffect, useState } from "react";
import { apiJson } from "../api";

const workspaceSourcesPath = (workspaceId) => `/api/workspaces/${encodeURIComponent(workspaceId)}/chat-sources`;

export function useComposerSources(workspaceId, scope, visible, hasSelection) {
  const [request, setRequest] = useState(null);
  const [result, setResult] = useState(null);
  const refresh = useCallback(() => setRequest({ scope }), [scope]);
  const currentRequest = request?.scope === scope ? request : null;
  const needed = visible && (hasSelection || currentRequest !== null);
  const current = needed && result?.scope === scope && result.request === currentRequest ? result : null;

  useEffect(() => {
    if (!needed) return;
    const controller = new AbortController();
    apiJson(workspaceSourcesPath(workspaceId), { signal: controller.signal }).then(({ sources }) => {
      if (!controller.signal.aborted) {
        setResult({ scope, request: currentRequest, items: new Map(sources.map(item => [item.id, item])) });
      }
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ scope, request: currentRequest, error: true });
    });
    return () => controller.abort();
  }, [currentRequest, needed, scope, workspaceId]);

  return { items: current?.items, error: current?.error, refresh };
}
