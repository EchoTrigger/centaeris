import { useEffect, useRef, useState } from "react";
import { Plus } from "lucide-react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { WorkBreadcrumb } from "../work/WorkBreadcrumb";
import { SpaceMaterialView } from "./SpaceMaterialView";
import { SpaceSourceDetail } from "./SpaceSourceDetail";
import { useSourceMutation } from "./spaceSourceRequests";

function SourceDirectory({ workspace, endpoint, catalogUrl }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const createButton = useRef(null);
  const [result, setResult] = useState(null);
  const [revision, setRevision] = useState(0);
  const [name, setName] = useState(null);
  const { pending, error, mutate, clearError } = useSourceMutation();
  const canCreate = workspace.role === "owner" || workspace.role === "admin";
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

  async function createSource(event) {
    event.preventDefault();
    if (!name?.trim()) return;
    const result = await mutate(signal => apiJson(endpoint, {
      ...jsonOptions("POST", { name: name.trim(), sourceType: "uploadedFile" }), signal,
    }));
    if (result) void navigate(`${catalogUrl}&source=${encodeURIComponent(result.source.id)}`);
  }

  return <div className="catalogDirectory">
    {canCreate && <div className="spaceSourceToolbar">
      {name === null ? <button className="workspacePagePrimaryButton" type="button" ref={createButton} onClick={() => setName("")}><Plus aria-hidden="true" />{t("space.sourceNew")}</button> :
        <form className="spaceSourceForm" onSubmit={createSource}>
          <label><span>{t("space.sourceName")}</span><input autoFocus required maxLength={255} value={name} disabled={pending} onChange={event => { setName(event.target.value); clearError(); }} /></label>
          <button className="workspacePagePrimaryButton" type="submit" disabled={pending || !name.trim()}>{t("space.sourceCreate")}</button>
          <button className="workspacePageSecondaryButton" type="button" disabled={pending} onClick={() => { setName(null); clearError(); requestAnimationFrame(() => createButton.current?.focus()); }}>{t("agentRunRow.cancel")}</button>
          {error && <p className="spaceSourceError" role="alert">{t("space.sourceCreateFailed")}</p>}
        </form>}
    </div>}
    {directory.status === "error" ? <div className="catalogEmpty">
      <p role="alert">{t("space.loadFailed")}</p>
      <button className="workspacePageSecondaryButton" type="button" onClick={() => setRevision(value => value + 1)}>{t("issues.reload")}</button>
    </div> : directory.status === "loading" ? <p className="catalogEmpty" role="status">{t("agentChat.loading")}</p> :
      directory.sources.length === 0 ? <p className="catalogEmpty">{t(canCreate ? "space.noSources" : "space.noGrantedSources")}</p> : <>
        <div className="catalogColumnLabels"><span>{t("libraryRoute.name")}</span><span>{t("space.access")}</span></div>
        <ul className="catalogRows">{directory.sources.map(item => <li key={item.id}><Link to={`${catalogUrl}&source=${encodeURIComponent(item.id)}`}>
          <span><strong>{item.name}</strong><small>{t(item.sourceType === "fileTree" ? "space.fileTree" : "space.uploadedFiles")}</small></span>
          <span className="catalogMeta">{t(`space.access.${item.accessLevel}`)}</span>
        </Link></li>)}</ul>
      </>}
  </div>;
}

export function SpaceSources({ workspace }) {
  const { t } = useTranslation();
  const [params] = useSearchParams();
  const sourceId = params.get("source");
  const objectId = params.get("object");
  const workspaceId = encodeURIComponent(workspace.id);
  const base = `/w/${workspaceId}`;
  const workspaceEndpoint = `/api/workspaces/${workspaceId}`;
  const endpoint = `${workspaceEndpoint}/sources`;
  const catalogUrl = `${base}/library?view=knowledge`;

  return <section className="catalogPage spaceSources">
    <header className="workHeader catalogHeader"><WorkBreadcrumb current={t("libraryObjectRoute.library")} />
      <Link className="catalogTextLink" to={`${base}/extensions?view=connections`}>{t("catalog.manageConnections")}</Link>
    </header>
    <nav className="catalogTabs" aria-label={t("libraryRoute.libraryType")}><Link to={`${base}/library`}>{t("space.materials")}</Link><Link to={catalogUrl} aria-current="page">{t("space.sources")}</Link></nav>
    <div className={`catalogWorkspace${sourceId ? " hasDetail" : ""}`}>
      {!sourceId ? <SourceDirectory key={workspace.id} workspace={workspace} endpoint={endpoint} catalogUrl={catalogUrl} /> : objectId ?
        <SpaceMaterialView key={`${workspaceId}/${sourceId}/${objectId}`} workspaceId={workspace.id} sourceId={sourceId} objectId={objectId} representationId={params.get("representationId")} offset={Number(params.get("offset") || 0)} highlight={params.get("highlight")} /> :
        <SpaceSourceDetail key={`${workspaceId}/${sourceId}`} workspaceEndpoint={workspaceEndpoint} sourceId={sourceId} catalogUrl={catalogUrl} />}
    </div>
  </section>;
}
