import { useEffect, useRef, useState } from "react";
import { Button } from "@centaeris/ui/button";
import { ChevronDown } from "lucide-react";
import { apiJson } from "../api";
import { useTranslation } from "../i18n";
import { CatalogDetailView } from "../components/CatalogDetailView";
import { HighlightedTranscriptText, TranscriptSearchQuery } from "../chat/TranscriptSearchHighlight";

export function SpaceMaterialView({ workspaceId, sourceId, objectId, representationId, offset, highlight, kind = "sourceObject", renderBreadcrumb }) {
  const { t } = useTranslation();
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);
  const [revision, setRevision] = useState(0);
  const continuation = useRef(null);
  const endpoint = `/api/workspaces/${encodeURIComponent(workspaceId)}/search/materials/${kind}/${encodeURIComponent(objectId)}`;
  const backTo = `/w/${encodeURIComponent(workspaceId)}/library${kind === "sourceObject" ? `?${new URLSearchParams({ view: "knowledge", source: sourceId })}` : ""}`;
  // biome-ignore lint/correctness/useExhaustiveDependencies: Reload explicitly rereads current material permission and content.
  useEffect(() => {
    const controller = new AbortController();
    setData(null); setError(null); setLoading(true);
    const query = new URLSearchParams({ offset: String(offset) });
    if (representationId) query.set("representationId", representationId);
    apiJson(`${endpoint}?${query}`, { signal: controller.signal }).then(result => { if (!controller.signal.aborted) setData(result); })
      .catch(failure => { if (!controller.signal.aborted) setError(failure); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => { controller.abort(); continuation.current?.abort(); };
  }, [endpoint, representationId, offset, revision]);
  async function more() {
    const controller = new AbortController(); continuation.current = controller;
    setLoading(true); setError(null);
    try {
      const result = await apiJson(`${endpoint}?${new URLSearchParams({ representationId: data.representationId, offset: String(data.nextOffset) })}`, { signal: controller.signal });
      if (!controller.signal.aborted) setData(previous => ({ ...result, content: previous.content + result.content }));
    } catch (failure) { if (!controller.signal.aborted) { setError(failure); if ([403, 404].includes(failure.status)) setData(null); } }
    finally { if (!controller.signal.aborted) setLoading(false); }
  }
  return <CatalogDetailView backTo={renderBreadcrumb ? undefined : backTo} hideTitle={Boolean(renderBreadcrumb)}
    backLabel={t(kind === "sourceObject" ? "space.backToSources" : "libraryObjectRoute.library")} title={data?.material.displayName || t("space.fileDetails")}>
    {renderBreadcrumb?.(data?.material, error?.message === "material_representation_unavailable")}
    {error ? <div role="alert" className="issueExecutionError"><span>{error.message}</span><Button variant="ghost" onClick={() => setRevision(value => value + 1)}>{t("issues.reload")}</Button></div> : null}
    {data ? <TranscriptSearchQuery value={highlight || ""}><pre className="spaceMaterialText"><HighlightedTranscriptText text={data.content} /></pre></TranscriptSearchQuery> : null}
    {data?.nextOffset != null && (
      <Button type="button" variant="ghost" size="sm" className="spaceMaterialMore" disabled={loading} aria-busy={loading} onClick={() => void more()}>
        {t("space.showMore")}<ChevronDown aria-hidden="true" />
      </Button>
    )}
  </CatalogDetailView>;
}
