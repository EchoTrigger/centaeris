import { useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { LibraryBig } from "lucide-react";
import { apiJson, jsonOptions } from "../api";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import { SpaceBreadcrumb } from "./SpaceBreadcrumb";
import { SpaceMaterialView } from "./SpaceMaterialView";
import { SourceDocumentPicker } from "./SpaceSourceActions";
import { SpaceSourceDetail } from "./SpaceSourceDetail";
import { documentBatchError, importDocumentBatch, useSourceMutation } from "./spaceSourceRequests";

function CreateSourceForm({ endpoint, onCreated, onCancel }) {
  const { t } = useTranslation();
  const [name, setName] = useState("");
  const [entries, setEntries] = useState([]);
  const { pending, error, mutate, clearError } = useSourceMutation();
  const selectedError = documentBatchError(entries);
  const withFiles = entries.length > 0;
  const submitLabel = withFiles ? "space.sourceCreateAndUpload" : "space.sourceCreate";
  const pendingLabel = withFiles ? "space.sourceCreatingAndUploading" : "space.sourceCreating";

  async function createSource(event) {
    event.preventDefault();
    if (!name.trim() || selectedError) return;
    const result = await mutate(async signal => {
      const { source } = await apiJson(endpoint, {
        ...jsonOptions("POST", { name: name.trim(), sourceType: "uploadedFile" }), signal,
      });
      if (!withFiles || signal.aborted) return { source };
      try {
        const receipt = await importDocumentBatch(`${endpoint}/${encodeURIComponent(source.id)}`, entries, signal);
        return { source, upload: { status: "accepted", count: receipt.objects.length } };
      } catch (uploadError) {
        return { source, upload: { status: "failed", entries, error: uploadError } };
      }
    });
    if (result) onCreated(result);
  }

  return <WorkspaceDialog title={t("space.sourceNew")} busy={pending} onClose={onCancel} className="spaceSourceDialog">
    <form className="spaceSourceCreateForm" aria-busy={pending} onSubmit={createSource}>
      <label><span>{t("space.sourceName")}</span><input autoFocus required maxLength={255} value={name} disabled={pending} onChange={event => { setName(event.target.value); clearError(); }} /></label>
      <SourceDocumentPicker entries={entries} onSelect={setEntries} disabled={pending} selectedError={selectedError} optional />
      {error && <p className="spaceSourceError" role="alert">{t("space.sourceCreateFailed")}</p>}
      <footer>
        <button type="button" disabled={pending} onClick={onCancel}>{t("agentRunRow.cancel")}</button>
        <button className="isPrimary" type="submit" disabled={pending || !name.trim() || Boolean(selectedError)}>{t(pending ? pendingLabel : submitLabel)}</button>
      </footer>
    </form>
  </WorkspaceDialog>;
}

function SourceDirectory({ endpoint, catalogUrl, canCreate, showCreateForm, onCancelCreate, onCreated }) {
  const { t } = useTranslation();
  const [result, setResult] = useState(null);
  const [revision, setRevision] = useState(0);
  const directory = result?.revision === revision ? result : { status: "loading" };

  useEffect(() => {
    const controller = new AbortController();
    apiJson(endpoint, { signal: controller.signal }).then(({ sources }) => {
      if (!controller.signal.aborted) setResult({ status: "loaded", sources, revision });
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ status: "error", revision });
    });
    return () => controller.abort();
  }, [endpoint, revision]);

  return <div className="catalogDirectory">
    {canCreate && showCreateForm && <CreateSourceForm endpoint={endpoint} onCreated={onCreated} onCancel={onCancelCreate} />}
    {directory.status === "error" ? <div className="catalogEmpty">
      <p role="alert">{t("space.loadFailed")}</p>
      <button className="workspacePageSecondaryButton" type="button" onClick={() => setRevision(value => value + 1)}>{t("issues.reload")}</button>
    </div> : directory.status === "loading" ? <p className="catalogEmpty" role="status">{t("agentChat.loading")}</p> :
      directory.sources.length === 0 ? <p className="catalogEmpty">{t(canCreate ? "space.noSources" : "space.noGrantedSources")}</p> :
        <div className="libraryList spaceSourceList" role="table" aria-label={t("space.sources")}>
          <div className="libraryListHeader" role="row">
            <span role="columnheader">{t("libraryRoute.name")}</span>
            <span role="columnheader">{t("space.agentSelection")}</span>
            <span role="columnheader">{t("space.access")}</span>
          </div>
          {directory.sources.map(item => <div className="libraryRow" role="row" key={item.id}>
            <span role="cell"><Link className="libraryName" to={`${catalogUrl}&source=${encodeURIComponent(item.id)}`}>
              <LibraryBig aria-hidden="true" /><span>{item.name}</span>
            </Link></span>
            <span role="cell">{t(item.status === "ready" ? "space.sourceSelectable" : "space.sourceNotSelectable")}</span>
            <span role="cell">{t(`space.access.${item.accessLevel}`)}</span>
          </div>)}
        </div>}
  </div>;
}

function SourceFileBreadcrumb({ target, catalogUrl, endpoint, requestedSourceId, objectId, material, representationUnavailable }) {
  const { t } = useTranslation();
  const [sources, setSources] = useState([]);
  const [fallbackFile, setFallbackFile] = useState(null);

  useEffect(() => {
    const controller = new AbortController();
    apiJson(endpoint, { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) setSources(result.sources);
    }).catch(() => {});
    return () => controller.abort();
  }, [endpoint]);

  useEffect(() => {
    if (!representationUnavailable) return undefined;
    const controller = new AbortController();
    apiJson(`${endpoint}/${encodeURIComponent(requestedSourceId)}/objects`, { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) setFallbackFile(result.objects.find(item => item.id === objectId));
    }).catch(() => {});
    return () => controller.abort();
  }, [endpoint, objectId, representationUnavailable, requestedSourceId]);

  const file = material || (representationUnavailable ? fallbackFile : null);
  const sourceId = material ? material.sourceId : file ? requestedSourceId : null;
  const source = sources.find(item => item.id === sourceId);
  const parents = [{ label: t("space.sources"), to: catalogUrl }];
  if (sourceId) parents.push({ label: source?.name || t("space.sourceDetails"), to: `${catalogUrl}&source=${encodeURIComponent(sourceId)}` });
  return <SpaceBreadcrumb target={target} parents={parents} current={file?.displayName || t("space.fileDetails")} />;
}

export function SpaceSources({ workspace, catalogUrl, canCreate, showCreateForm, onCancelCreate, breadcrumbTarget, actionsTarget }) {
  const { t } = useTranslation();
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const [deletedName, setDeletedName] = useState(null);
  const [createdUpload, setCreatedUpload] = useState(null);
  const sourceId = params.get("source");
  const objectId = params.get("object");
  const workspaceId = encodeURIComponent(workspace.id);
  const workspaceEndpoint = `/api/workspaces/${workspaceId}`;
  const endpoint = `${workspaceEndpoint}/sources`;

  useEffect(() => {
    setCreatedUpload(previous => previous?.sourceId === sourceId && !objectId ? previous : null);
  }, [sourceId, objectId]);

  function openCreatedSource({ source, upload }) {
    if (upload) setCreatedUpload({ sourceId: source.id, batch: upload });
    void navigate(`${catalogUrl}&source=${encodeURIComponent(source.id)}`);
  }

  function returnFromDeleted(name) {
    setDeletedName(name);
    void navigate(catalogUrl, { replace: true });
  }

  return <div className={`catalogWorkspace spaceContents spaceSources${sourceId ? " hasDetail" : ""}`}>
    {!sourceId && deletedName && <p className="spaceSourceNotice" role="status">
      {t("space.sourceDeleted", { name: deletedName })}{" "}
      <Link to={`/w/${workspaceId}/settings/archive?view=deleted`} state={{ returnTo: catalogUrl }}>{t("space.sourceViewTrash")}</Link>
    </p>}
    {!sourceId ? <SourceDirectory endpoint={endpoint} catalogUrl={catalogUrl}
      canCreate={canCreate} showCreateForm={showCreateForm} onCancelCreate={onCancelCreate} onCreated={openCreatedSource} /> : objectId ?
      <SpaceMaterialView key={`${workspaceId}/${sourceId}/${objectId}`} workspaceId={workspace.id} sourceId={sourceId} objectId={objectId} representationId={params.get("representationId")} offset={Number(params.get("offset") || 0)} highlight={params.get("highlight")}
        renderBreadcrumb={(material, representationUnavailable) => <SourceFileBreadcrumb target={breadcrumbTarget} catalogUrl={catalogUrl} endpoint={endpoint}
          requestedSourceId={sourceId} objectId={objectId} material={material} representationUnavailable={representationUnavailable} />} /> :
      <SpaceSourceDetail key={sourceId} workspaceEndpoint={workspaceEndpoint} sourceId={sourceId} catalogUrl={catalogUrl} breadcrumbTarget={breadcrumbTarget}
        actionsTarget={actionsTarget} onDeleted={returnFromDeleted} initialUpload={createdUpload?.sourceId === sourceId ? createdUpload.batch : undefined} />}
  </div>;
}
