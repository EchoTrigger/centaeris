import { useEffect, useState } from "react";
import { Link } from "react-router";
import { apiJson } from "../api";
import { useTranslation } from "../i18n";
import { SpaceBreadcrumb } from "./SpaceBreadcrumb";
import { CatalogDetailView } from "../components/CatalogDetailView";
import { canIndexWordObject, isWordObject, readWordIndex, sourceUnavailable, useSourceMutation } from "./spaceSourceRequests";
import { SourceGroupAccess, SourceWordImport } from "./SpaceSourceActions";

const POLL_INTERVAL_MS = 2_000;
const POLL_WINDOW_MS = 120_000;

function versionedIndexRow(index, item) {
  const row = index?.byObject.get(item.id);
  return row?.sourceVersion === item.sourceVersion ? row : undefined;
}

async function readSourceDetail(workspaceEndpoint, endpoint, sourceId, signal) {
  const [sources, objects, wordIndex] = await Promise.allSettled([
    apiJson(`${workspaceEndpoint}/sources`, { signal }),
    apiJson(`${endpoint}/objects`, { signal }),
    readWordIndex(endpoint, signal),
  ]);
  if ([sources, objects, wordIndex].some(result => result.status === "rejected" && sourceUnavailable(result.reason))) return null;
  if (sources.status === "rejected") throw sources.reason;
  const source = sources.value.sources.find(item => item.id === sourceId);
  if (!source) return null;
  if (objects.status === "rejected") throw objects.reason;

  const index = wordIndex.status === "fulfilled" ? {
    byObject: new Map(wordIndex.value.objects.map(item => [item.objectId, item])),
    processingSpecDigest: wordIndex.value.processingSpecDigest,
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
          if (!isWordObject(item) || item.status !== "ready") return false;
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

  return { view, refreshing: view.version !== version, refresh: () => setVersion(value => value + 1) };
}

function SourceFileRow({ item, index, canWrite, refreshing, indexReadFailed, endpoint, sourceUrl, onChange }) {
  const { t } = useTranslation();
  const { pending, error, mutate } = useSourceMutation();
  const wordReady = isWordObject(item) && item.status === "ready";
  const row = !refreshing && !indexReadFailed && wordReady ? versionedIndexRow(index, item) : undefined;
  const path = item.displayPath || item.displayName;
  const wordState = row?.state || (indexReadFailed && !refreshing ? "unavailable" : "checking");
  const status = wordReady ? wordState : item.status;
  const canRetry = canWrite && index?.processingSpecDigest && (row?.state === "failed" || row?.state === "unindexed") && canIndexWordObject(item);
  const retryLabel = t(row?.state === "unindexed" ? "space.sourceIndexStart" : "space.sourceIndexRetry");

  async function retry() {
    const result = await mutate(signal => apiJson(`${endpoint}/objects/${encodeURIComponent(item.id)}/index/retry`, { method: "POST", signal }));
    if (result) onChange();
  }

  return <div className="catalogTableRow spaceSourceFile" role="row">
    <span role="cell">{item.objectType === "file" ? <Link to={`${sourceUrl}&object=${encodeURIComponent(item.id)}`}>{path}</Link> : path}</span>
    <span role="cell" className="spaceSourceFileStatus">
      <span className="spaceSourceState" data-state={status}>
        {t(wordReady ? `space.index.${status}` : `space.status.${status}`, { defaultValue: item.status })}
      </span>
      {row?.state === "failed" && row.errorCode && <small>{t(`space.indexError.${row.errorCode}`, { defaultValue: t("space.indexError.generic") })}</small>}
      {canRetry && <button className="workspacePageSecondaryButton" type="button" disabled={pending} aria-label={`${retryLabel}: ${path}`} onClick={retry}>{retryLabel}</button>}
      {error && <small className="spaceSourceError" role="alert">{t(error.status === 409 ? "space.sourceIndexRetryChanged" : "space.sourceIndexRetryFailed")}</small>}
    </span>
  </div>;
}

export function SpaceSourceDetail({ workspaceEndpoint, sourceId, catalogUrl, breadcrumbTarget }) {
  const { t } = useTranslation();
  const endpoint = `${workspaceEndpoint}/sources/${encodeURIComponent(sourceId)}`;
  const sourceUrl = `${catalogUrl}&source=${encodeURIComponent(sourceId)}`;
  const { view, refreshing, refresh } = useSourceDetail(workspaceEndpoint, endpoint, sourceId);
  const { data } = view;
  const { source, objects, index } = data || {};
  const canWrite = source?.accessLevel === "write" || source?.accessLevel === "control";

  const title = source?.name || t("space.sourceDetails");
  return <CatalogDetailView title={title} hideTitle>
    <SpaceBreadcrumb target={breadcrumbTarget} parents={[{ label: t("space.sources"), to: catalogUrl }]} current={title} />
    {view.status === "loading" && <p role="status" className="catalogEmpty">{t("agentChat.loading")}</p>}
    {view.status === "unavailable" && <p role="status">{t("space.notAvailable")}</p>}
    {view.status === "error" && <p role="alert" className="spaceSourceError">{t("space.sourceDetailFailed")}</p>}
    {view.status === "error" && !source && <button className="workspacePageSecondaryButton" type="button" disabled={refreshing} onClick={refresh}>{t("space.sourceRefresh")}</button>}
    {source && <>
      <dl className="spaceSourceSummary">
        <div><dt>{t("space.sourceType")}</dt><dd>{t(source.sourceType === "fileTree" ? "space.fileTree" : "space.uploadedFiles")}</dd></div>
        <div><dt>{t("space.access")}</dt><dd>{t(`space.access.${source.accessLevel}`)}</dd></div>
        <div><dt>{t("space.agentSelection")}</dt><dd>{t(source.status === "ready" ? "space.sourceSelectable" : "space.sourceNotSelectable")}</dd></div>
      </dl>
      {source.accessLevel === "control" && <SourceGroupAccess endpoint={endpoint} workspaceEndpoint={workspaceEndpoint} />}
      {canWrite && <SourceWordImport endpoint={endpoint} objects={objects} onChange={refresh} />}
      <section className="spaceSourceSection">
        <header className="spaceSourceSectionHeading"><h3>{t("space.sourceFiles")}</h3><button className="workspacePageSecondaryButton" type="button" disabled={refreshing} onClick={refresh}>{t("space.sourceRefresh")}</button></header>
        {canWrite && index?.processingSpecDigest === null && objects.some(isWordObject) && <p className="catalogDescription">{t("space.importProcessorUnavailable")}</p>}
        {objects.length === 0 ? <p className="catalogDescription">{t("space.sourceNoFiles")}</p> :
          <div className="catalogTable" role="table" aria-label={t("space.sourceFiles")}>
            <div className="catalogTableRow catalogTableHead spaceSourceFile" role="row"><span role="columnheader">{t("libraryRoute.name")}</span><span role="columnheader">{t("work.status")}</span></div>
            {objects.map(item => <SourceFileRow key={`${item.id}/${item.sourceVersion}`} item={item} index={index} canWrite={canWrite} refreshing={refreshing} indexReadFailed={!index || view.status === "error"} endpoint={endpoint} sourceUrl={sourceUrl} onChange={refresh} />)}
          </div>}
      </section>
    </>}
  </CatalogDetailView>;
}
