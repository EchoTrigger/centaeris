import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Link } from "react-router";
import { Download, Minus, Trash2, Upload } from "lucide-react";
import { apiJson, apiUrl, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { SpaceBreadcrumb } from "./SpaceBreadcrumb";
import { CatalogDetailView } from "../components/CatalogDetailView";
import { canIndexSourceDocument, isSourceDocument, readDocumentIndex, sourceUnavailable, useSourceMutation } from "./spaceSourceRequests";
import { SourceGroupAccess, SourceDocumentImport } from "./SpaceSourceActions";
import { SpaceSourceManagement } from "./SpaceSourceManagement";
import "./spaceSourceFiles.css";

const POLL_INTERVAL_MS = 2_000;
const POLL_WINDOW_MS = 120_000;
const TRASH_BATCH_SIZE = 1_000;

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

function SourceFileRow({ item, index, canWrite, refreshing, indexReadFailed, endpoint, sourceUrl, onChange, checked, onToggle, deleting }) {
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
    <span role="cell">{item.objectType === "file" ? <>
      <label className="librarySelect">
        <input type="checkbox" checked={checked} disabled={deleting} onChange={() => onToggle(item)} />
        <span className="srOnly">{t("libraryRoute.select")} {path}</span>
      </label>
      <Link to={`${sourceUrl}&object=${encodeURIComponent(item.id)}`}>{path}</Link>
    </> : path}</span>
    <span role="cell" className="spaceSourceFileStatus">
      <span className="spaceSourceState" data-state={status}>
        {t(documentReady ? `space.index.${status}` : `space.status.${status}`, { defaultValue: item.status })}
      </span>
      {row?.state === "failed" && row.errorCode && <small>{t(`space.indexError.${row.errorCode}`, { defaultValue: t("space.indexError.generic") })}</small>}
      {canRetry && <button className="workspacePageSecondaryButton" type="button" disabled={pending || deleting} aria-label={`${retryLabel}: ${path}`} onClick={retry}>{retryLabel}</button>}
      {error && <small className="spaceSourceError" role="alert">{t(error.status === 409 ? "space.sourceIndexRetryChanged" : "space.sourceIndexRetryFailed")}</small>}
    </span>
  </div>;
}

function downloadFiles(files) {
  for (const item of files) {
    const link = document.createElement("a");
    link.href = apiUrl(`/api/source-objects/${encodeURIComponent(item.id)}/download`);
    link.download = item.displayName;
    document.body.append(link);
    link.click();
    link.remove();
  }
}

function SourceFiles({ objects, index, canWrite, refreshing, indexReadFailed, endpoint, sourceUrl, refresh }) {
  const { t } = useTranslation();
  const { pending, mutate, error, clearError } = useSourceMutation();
  const [selection, setSelection] = useState(() => new Map());
  const [partial, setPartial] = useState(null);
  const files = objects.filter(item => item.objectType === "file");
  const isSelected = item => selection.has(item.id) && selection.get(item.id) === item.sourceVersion;
  const selected = files.filter(isSelected);
  const all = files.length > 0 && selected.length === files.length;
  const busy = pending || refreshing;

  function select(next) {
    clearError();
    setPartial(null);
    setSelection(next);
  }

  function toggle(item) {
    const next = new Map(selection);
    if (isSelected(item)) next.delete(item.id);
    else next.set(item.id, item.sourceVersion);
    select(next);
  }

  async function remove() {
    if (!canWrite || busy || !selected.length) return;
    setPartial(null);
    const result = await mutate(async signal => {
      const remaining = new Map(selected.map(item => [item.id, item.sourceVersion]));
      for (let start = 0; start < selected.length; start += TRASH_BATCH_SIZE) {
        const batch = selected.slice(start, start + TRASH_BATCH_SIZE).map(({ id, sourceVersion }) => ({ id, sourceVersion }));
        const { deletedIds, failedIds } = await apiJson(`${endpoint}/objects/trash`, { ...jsonOptions("POST", { objects: batch }), signal });
        if (!Array.isArray(deletedIds) || !Array.isArray(failedIds)) throw new Error("source_trash_receipt_invalid");
        const acknowledged = new Set([...deletedIds, ...failedIds]);
        if (deletedIds.length + failedIds.length !== batch.length || batch.some(item => !acknowledged.has(item.id))) {
          throw new Error("source_trash_receipt_invalid");
        }
        for (const id of deletedIds) remaining.delete(id);
        if (!signal.aborted) setSelection(new Map(remaining));
      }
      return { value1: selected.length - remaining.size, value2: remaining.size };
    });
    if (result?.value2) setPartial(result);
    refresh();
  }

  return <section className="spaceSourceSection spaceSourceFiles">
    <header className="spaceSourceSectionHeading">
      <h3 className={selected.length ? "srOnly" : undefined}>{t("space.sourceFiles")}</h3>
      {selected.length > 0 && <div className="librarySelectionBar" role="group" aria-label={t("libraryRoute.selectedFileActions")}>
        <span aria-live="polite">{t("library.selected", { count: selected.length })}</span>
        <button type="button" disabled={busy} onClick={() => downloadFiles(selected)}><Download aria-hidden="true" /><span>{t("workspaceContextPanel.download")}</span></button>
        {canWrite && <button type="button" className="danger" disabled={busy} onClick={remove}><Trash2 aria-hidden="true" /><span>{t("agentRoute.moveToTrash")}</span></button>}
      </div>}
      <button className="workspacePageSecondaryButton" type="button" disabled={busy} onClick={refresh}>{t("space.sourceRefresh")}</button>
    </header>
    {error && <p className="spaceSourceFeedback" role="alert">{t("libraryObjectRoute.unableToMoveThisItemToTrash")}</p>}
    {partial && <p className="spaceSourceFeedback" role="alert">{t("libraryRoute.valueItemsMovedToTrashValueFailedPleaseTry", partial)}</p>}
    {canWrite && index?.processingSpecDigest === null && objects.some(isSourceDocument) && <p className="catalogDescription">{t("space.importProcessorUnavailable")}</p>}
    {objects.length === 0 ? <p className="catalogDescription">{t("space.sourceNoFiles")}</p> :
      <div className={`catalogTable libraryList${selected.length ? " hasSelection" : ""}`} role="table" aria-label={t("space.sourceFiles")} aria-busy={busy}>
        <div className="catalogTableRow catalogTableHead spaceSourceFile" role="row">
          <span role="columnheader">
            {files.length > 0 && <button className="librarySelect librarySelectAll" type="button" role="checkbox" aria-checked={all ? true : selected.length ? "mixed" : false}
              aria-label={t(all ? "libraryRoute.deselectAll" : "libraryRoute.selectAllListedItems")} disabled={pending}
              onClick={() => select(all ? new Map() : new Map(files.map(item => [item.id, item.sourceVersion])))}>
              {all && <Minus aria-hidden="true" />}
            </button>}
            {t("libraryRoute.name")}
          </span>
          <span role="columnheader">{t("work.status")}</span>
        </div>
        {objects.map(item => <SourceFileRow key={`${item.id}/${item.sourceVersion}`} item={item} index={index} canWrite={canWrite} refreshing={refreshing}
          indexReadFailed={indexReadFailed} endpoint={endpoint} sourceUrl={sourceUrl} onChange={refresh} checked={isSelected(item)}
          onToggle={toggle} deleting={pending} />)}
      </div>}
  </section>;
}

export function SpaceSourceDetail({ workspaceEndpoint, sourceId, catalogUrl, breadcrumbTarget, actionsTarget, initialUpload, onUploadOpened, onDeleted }) {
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
  return <CatalogDetailView title={title} hideTitle className="spaceSourceDetail">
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
      {canWrite && <div id={uploadId} ref={uploadSection} hidden={!showUpload}>{showUpload && <SourceDocumentImport endpoint={endpoint} source={source} objects={objects} initialUpload={initialUpload} onUploadOpened={onUploadOpened} onChange={refresh} />}</div>}
      <SourceFiles objects={objects} index={index} canWrite={canWrite} refreshing={refreshing} indexReadFailed={!index || view.status === "error"}
        endpoint={endpoint} sourceUrl={sourceUrl} refresh={refresh} />
      {canManage && <SourceGroupAccess endpoint={endpoint} workspaceEndpoint={workspaceEndpoint} onChange={refresh} />}
    </>}
  </CatalogDetailView>;
}
