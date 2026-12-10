import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Link } from "react-router";
import { Upload } from "lucide-react";
import { apiJson } from "../api";
import { useTranslation } from "../i18n";
import { SpaceBreadcrumb } from "./SpaceBreadcrumb";
import { CatalogDetailView } from "../components/CatalogDetailView";
import { canIndexSourceDocument, isSourceDocument, readDocumentIndex, sourceUnavailable, useSourceMutation } from "./spaceSourceRequests";
import { SourceGroupAccess, SourceDocumentImport } from "./SpaceSourceActions";
import { SpaceSourceManagement } from "./SpaceSourceManagement";

const POLL_INTERVAL_MS = 2_000;
const POLL_WINDOW_MS = 120_000;

function versionedIndexRow(index, item) {
  const row = index?.byObject.get(item.id);
  return row?.sourceVersion === item.sourceVersion ? row : undefined;
}

async function readSourceDetail(workspaceEndpoint, endpoint, sourceId, signal) {
  const [sources, objects, documentIndex] = await Promise.allSettled([
    apiJson(`${workspaceEndpoint}/sources`, { signal }),
    apiJson(`${endpoint}/objects`, { signal }),
    readDocumentIndex(endpoint, signal),
  ]);
  if ([sources, objects, documentIndex].some(result => result.status === "rejected" && sourceUnavailable(result.reason))) return null;
  if (sources.status === "rejected") throw sources.reason;
  const source = sources.value.sources.find(item => item.id === sourceId);
  if (!source) return null;
  if (objects.status === "rejected") throw objects.reason;

  const index = documentIndex.status === "fulfilled" ? {
    byObject: new Map(documentIndex.value.objects.map(item => [item.objectId, item])),
    processingSpecDigest: documentIndex.value.processingSpecDigest,
  } : null;
  return { source, objects: objects.value.objects, index };
}

function useSourceDetail(workspaceEndpoint, endpoint, sourceId) {
  const [version, setVersion] = useState(0);
  const [view, setView] = useState({ status: "loading" });

  useEffect(() => {
    const controller = new AbortController();
    const deadline = Date.now() + POLL_WINDOW_MS;
    let timer;

    async function load() {
      try {
        const data = await readSourceDetail(workspaceEndpoint, endpoint, sourceId, controller.signal);
        if (controller.signal.aborted) return;
        if (!data) {
          setView({ status: "unavailable", version });
          return;
        }
        setView({ status: "loaded", version, data });
        const active = data.index && data.objects.some(item => {
          if (!isSourceDocument(item) || item.status !== "ready") return false;
          const row = versionedIndexRow(data.index, item);
          return !row || row.state === "pending" || row.state === "running";
        });
        if (active && Date.now() + POLL_INTERVAL_MS <= deadline) timer = window.setTimeout(() => void load(), POLL_INTERVAL_MS);
      } catch {
        if (controller.signal.aborted) return;
        setView(previous => ({ status: "error", version, data: previous.data }));
      }
    }

    void load();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [workspaceEndpoint, endpoint, sourceId, version]);

  function refresh() { setVersion(value => value + 1); }

  function applyRename(source) {
    setView(current => current.data ? { ...current, data: { ...current.data, source } } : current);
    refresh();
  }

  return { view, refreshing: view.version !== version, refresh, applyRename };
}

function SourceFileRow({ item, index, canWrite, refreshing, indexReadFailed, endpoint, sourceUrl, onChange }) {
  const { t } = useTranslation();
  const { pending, error, mutate } = useSourceMutation();
  const documentReady = isSourceDocument(item) && item.status === "ready";
  const row = !refreshing && !indexReadFailed && documentReady ? versionedIndexRow(index, item) : undefined;
  const path = item.displayPath || item.displayName;
  const documentState = row?.state || (indexReadFailed && !refreshing ? "unavailable" : "checking");
  const status = documentReady ? documentState : item.status;
  const canRetry = canWrite && index?.processingSpecDigest && (row?.state === "failed" || row?.state === "unindexed") && canIndexSourceDocument(item);
  const retryLabel = t(row?.state === "unindexed" ? "space.sourceIndexStart" : "space.sourceIndexRetry");

  async function retry() {
    const result = await mutate(signal => apiJson(`${endpoint}/objects/${encodeURIComponent(item.id)}/index/retry`, { method: "POST", signal }));
    if (result) onChange();
  }

  return <div className="catalogTableRow spaceSourceFile" role="row">
    <span role="cell">{item.objectType === "file" ? <Link to={`${sourceUrl}&object=${encodeURIComponent(item.id)}`}>{path}</Link> : path}</span>
    <span role="cell" className="spaceSourceFileStatus">
      <span className="spaceSourceState" data-state={status}>
        {t(documentReady ? `space.index.${status}` : `space.status.${status}`, { defaultValue: item.status })}
      </span>
      {row?.state === "failed" && row.errorCode && <small>{t(`space.indexError.${row.errorCode}`, { defaultValue: t("space.indexError.generic") })}</small>}
      {canRetry && <button className="workspacePageSecondaryButton" type="button" disabled={pending} aria-label={`${retryLabel}: ${path}`} onClick={retry}>{retryLabel}</button>}
      {error && <small className="spaceSourceError" role="alert">{t(error.status === 409 ? "space.sourceIndexRetryChanged" : "space.sourceIndexRetryFailed")}</small>}
    </span>
  </div>;
}

export function SpaceSourceDetail({ workspaceEndpoint, sourceId, catalogUrl, breadcrumbTarget, actionsTarget, initialUpload, onDeleted }) {
  const { t } = useTranslation();
  const uploadSection = useRef(null);
  const uploadId = useId();
  const [showUpload, setShowUpload] = useState(Boolean(initialUpload));
  const endpoint = `${workspaceEndpoint}/sources/${encodeURIComponent(sourceId)}`;
  const sourceUrl = `${catalogUrl}&source=${encodeURIComponent(sourceId)}`;
  const { view, refreshing, refresh, applyRename } = useSourceDetail(workspaceEndpoint, endpoint, sourceId);
  const { data } = view;
  const { source, objects, index } = data || {};
  const canManage = source?.accessLevel === "control";
  const canWrite = source?.accessLevel === "write" || canManage;

  function openUpload() {
    setShowUpload(true);
    requestAnimationFrame(() => uploadSection.current?.querySelector("button")?.focus());
  }

  const title = source?.name || t("space.sourceDetails");
  return <CatalogDetailView title={title} hideTitle>
    <SpaceBreadcrumb target={breadcrumbTarget} parents={[{ label: t("space.sources"), to: catalogUrl }]} current={title} />
    {actionsTarget && canWrite && createPortal(<>
      <button className="workspacePagePrimaryButton" type="button" aria-expanded={showUpload} aria-controls={uploadId} onClick={openUpload}><Upload aria-hidden="true" />{t("space.importHeading")}</button>
      {canManage && <SpaceSourceManagement source={source} endpoint={endpoint} onRenamed={applyRename} onDeleted={onDeleted} />}
    </>, actionsTarget)}
    {view.status === "loading" && <p role="status" className="catalogEmpty">{t("agentChat.loading")}</p>}
    {view.status === "unavailable" && <p role="status">{t("space.notAvailable")}</p>}
    {view.status === "error" && <p role="alert" className="spaceSourceError">{t("space.sourceDetailFailed")}</p>}
    {view.status === "error" && !source && <button className="workspacePageSecondaryButton" type="button" disabled={refreshing} onClick={refresh}>{t("space.sourceRefresh")}</button>}
    {source && <>
      {canWrite && <div id={uploadId} ref={uploadSection} hidden={!showUpload}>{showUpload && <SourceDocumentImport endpoint={endpoint} source={source} objects={objects} initialUpload={initialUpload} onChange={refresh} />}</div>}
      <section className="spaceSourceSection">
        <header className="spaceSourceSectionHeading"><div><h3>{t("space.sourceFiles")}</h3><small>{t(source.status === "ready" ? "space.sourceSelectable" : "space.sourceNotSelectable")}</small></div><button className="workspacePageSecondaryButton" type="button" disabled={refreshing} onClick={refresh}>{t("space.sourceRefresh")}</button></header>
        {canWrite && index?.processingSpecDigest === null && objects.some(isSourceDocument) && <p className="catalogDescription">{t("space.importProcessorUnavailable")}</p>}
        {objects.length === 0 ? <p className="catalogDescription">{t("space.sourceNoFiles")}</p> :
          <div className="catalogTable" role="table" aria-label={t("space.sourceFiles")}>
            <div className="catalogTableRow catalogTableHead spaceSourceFile" role="row"><span role="columnheader">{t("libraryRoute.name")}</span><span role="columnheader">{t("work.status")}</span></div>
            {objects.map(item => <SourceFileRow key={`${item.id}/${item.sourceVersion}`} item={item} index={index} canWrite={canWrite} refreshing={refreshing} indexReadFailed={!index || view.status === "error"} endpoint={endpoint} sourceUrl={sourceUrl} onChange={refresh} />)}
          </div>}
      </section>
      {canManage && <SourceGroupAccess endpoint={endpoint} workspaceEndpoint={workspaceEndpoint} onChange={refresh} />}
    </>}
  </CatalogDetailView>;
}
