import { useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { SpaceBreadcrumb } from "./SpaceBreadcrumb";
import { SpaceMaterialView } from "./SpaceMaterialView";
import { SpaceSourceDetail } from "./SpaceSourceDetail";
import { useSourceMutation } from "./spaceSourceRequests";

function CreateSourceForm({ endpoint, catalogUrl, onCancel }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [name, setName] = useState("");
  const { pending, error, mutate, clearError } = useSourceMutation();

  async function createSource(event) {
    event.preventDefault();
    if (!name.trim()) return;
    const result = await mutate(signal => apiJson(endpoint, {
      ...jsonOptions("POST", { name: name.trim(), sourceType: "uploadedFile" }), signal,
    }));
    if (result) void navigate(`${catalogUrl}&source=${encodeURIComponent(result.source.id)}`);
  }

  return <form className="spaceSourceForm spaceSourceCreateForm" onSubmit={createSource}>
    <label><span>{t("space.sourceName")}</span><input autoFocus required maxLength={255} value={name} disabled={pending} onChange={event => { setName(event.target.value); clearError(); }} /></label>
    <button className="workspacePagePrimaryButton" type="submit" disabled={pending || !name.trim()}>{t("space.sourceCreate")}</button>
    <button className="workspacePageSecondaryButton" type="button" disabled={pending} onClick={onCancel}>{t("agentRunRow.cancel")}</button>
    {error && <p className="spaceSourceError" role="alert">{t("space.sourceCreateFailed")}</p>}
  </form>;
}

function SourceDirectory({ endpoint, catalogUrl, canCreate, showCreateForm, onCancelCreate }) {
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
    {canCreate && showCreateForm && <CreateSourceForm endpoint={endpoint} catalogUrl={catalogUrl} onCancel={onCancelCreate} />}
    {directory.status === "error" ? <div className="catalogEmpty">
      <p role="alert">{t("space.loadFailed")}</p>
      <button className="workspacePageSecondaryButton" type="button" onClick={() => setRevision(value => value + 1)}>{t("issues.reload")}</button>
    </div> : directory.status === "loading" ? <p className="catalogEmpty" role="status">{t("agentChat.loading")}</p> :
      directory.sources.length === 0 ? <p className="catalogEmpty">{t(canCreate ? "space.noSources" : "space.noGrantedSources")}</p> :
        <ul className="catalogRows spaceSourceRows" aria-label={t("space.sources")}>
          {directory.sources.map(item => <li key={item.id}>
            <Link to={`${catalogUrl}&source=${encodeURIComponent(item.id)}`}>
              <span className="spaceSourceRowIdentity">
                <strong>{item.name}</strong>
                <span className="spaceSourceRowMeta">
                  <small>{t(item.sourceType === "fileTree" ? "space.fileTree" : "space.uploadedFiles")}</small>
                  <small>{t(`space.access.${item.accessLevel}`)}</small>
                  <small>{t(item.status === "ready" ? "space.sourceSelectable" : "space.sourceNotSelectable")}</small>
                </span>
              </span>
            </Link>
          </li>)}
        </ul>}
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

export function SpaceSources({ workspace, catalogUrl, canCreate, showCreateForm, onCancelCreate, breadcrumbTarget }) {
  const [params] = useSearchParams();
  const sourceId = params.get("source");
  const objectId = params.get("object");
  const workspaceId = encodeURIComponent(workspace.id);
  const workspaceEndpoint = `/api/workspaces/${workspaceId}`;
  const endpoint = `${workspaceEndpoint}/sources`;

  return <div className={`catalogWorkspace spaceContents spaceSources${sourceId ? " hasDetail" : ""}`}>
    {!sourceId ? <SourceDirectory key={workspace.id} endpoint={endpoint} catalogUrl={catalogUrl}
      canCreate={canCreate} showCreateForm={showCreateForm} onCancelCreate={onCancelCreate} /> : objectId ?
      <SpaceMaterialView key={`${workspaceId}/${sourceId}/${objectId}`} workspaceId={workspace.id} sourceId={sourceId} objectId={objectId} representationId={params.get("representationId")} offset={Number(params.get("offset") || 0)} highlight={params.get("highlight")}
        renderBreadcrumb={(material, representationUnavailable) => <SourceFileBreadcrumb target={breadcrumbTarget} catalogUrl={catalogUrl} endpoint={endpoint}
          requestedSourceId={sourceId} objectId={objectId} material={material} representationUnavailable={representationUnavailable} />} /> :
      <SpaceSourceDetail key={`${workspaceId}/${sourceId}`} workspaceEndpoint={workspaceEndpoint} sourceId={sourceId} catalogUrl={catalogUrl} breadcrumbTarget={breadcrumbTarget} />}
  </div>;
}
