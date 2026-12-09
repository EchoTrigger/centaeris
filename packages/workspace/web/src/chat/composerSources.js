import { useCallback, useEffect, useState } from "react";
import { apiJson } from "../api";
import { readWordIndex, sourceUnavailable } from "../routes/spaceSourceRequests";

const workspaceSourcesPath = (workspaceId) => `/api/workspaces/${encodeURIComponent(workspaceId)}/sources`;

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

  return { workspaceId, items: current?.items, error: current?.error, refresh };
}

function wordIndexStatus({ objects }) {
  if (!objects.length) return "noWordFiles";
  const indexed = objects.filter(item => item.state === "indexed").length;
  if (indexed === objects.length) return "indexed";
  if (indexed > 0) return "partiallyIndexed";
  return "unindexed";
}

export function useComposerWordIndex(workspaceId, sourceId) {
  const [state, setState] = useState("checking");
  useEffect(() => {
    const controller = new AbortController();
    readWordIndex(`${workspaceSourcesPath(workspaceId)}/${encodeURIComponent(sourceId)}`, controller.signal)
      .then(result => { if (!controller.signal.aborted) setState(wordIndexStatus(result)); })
      .catch(error => { if (!controller.signal.aborted) setState(sourceUnavailable(error) ? "unavailable" : "unknownIndex"); });
    return () => controller.abort();
  }, [workspaceId, sourceId]);
  return state;
}
