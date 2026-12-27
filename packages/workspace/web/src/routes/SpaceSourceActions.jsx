import { useEffect, useId, useRef, useState } from "react";
import { Upload } from "lucide-react";
import { useRouteLoaderData } from "react-router";
import { SourceAudience, useSourceAudience } from "./SourceAudience";
import { apiJson, jsonOptions } from "../api";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import { documentBatchError, importDocuments, sourceDocumentAccept, useSourceMutation } from "./spaceSourceRequests";

const ACCESS_LEVELS = ["read", "write", "control"];
const IMPORT_ERRORS = new Map([
  ["material_processor_unavailable", "space.importProcessorUnavailable"],
  ["source_import_batch_too_large", "space.importLimit"],
  ["source_import_duplicate_path", "space.importDuplicate"],
  ["source_import_path_invalid", "space.importInvalidPath"],
  ["source_import_unsupported_type", "space.importWrongType"],
]);

function AccessSelect({ level, disabled, onChange }) {
  const { t } = useTranslation();
  return <div className="selectField"><span>{t("space.access")}</span><select aria-label={t("space.access")} value={level} disabled={disabled} onChange={event => onChange(event.target.value)}>
    {ACCESS_LEVELS.map(value => <option key={value} value={value}>{t(`space.access.${value}`)}</option>)}
  </select></div>;
}

export function SourceGroupAccess({ endpoint, workspaceEndpoint, onChange }) {
  const { t } = useTranslation();
  const { workspace } = useRouteLoaderData("workspace");
  const [groupId, setGroupId] = useState("");
  const [level, setLevel] = useState("read");
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState(null);
  const [feedback, setFeedback] = useState("");
  const [action, setAction] = useState(null);
  const [editLevel, setEditLevel] = useState("read");
  const { pending: changingGrant, error, mutate, clearError } = useSourceMutation();
  const headingId = useId();
  const view = result?.revision === revision ? result : { status: "loading" };
  const audience = useSourceAudience(endpoint, workspace.role === "admin" || workspace.role === "owner", view.grants);
  const pending = changingGrant || audience.pending;

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    Promise.all([apiJson(`${workspaceEndpoint}/groups`, options), apiJson(`${endpoint}/grants`, options)])
      .then(([{ groups }, { grants }]) => {
        if (!controller.signal.aborted) setResult({ status: "loaded", grants, groups, revision });
      }).catch(() => {
        if (!controller.signal.aborted) setResult({ status: "error", revision });
      });
    return () => controller.abort();
  }, [endpoint, workspaceEndpoint, revision]);

  function reload() {
    audience.clearError();
    setRevision(value => value + 1);
    setGroupId("");
    setFeedback("");
    clearError();
  }

  async function grantAccess(event) {
    event.preventDefault();
    if (!selectedGroup || pending) return;
    setFeedback("");
    const receipt = await mutate(signal => apiJson(`${endpoint}/grants`, {
      ...jsonOptions("POST", { workspaceGroupId: groupId, accessLevel: level }), signal,
    }));
    if (receipt) {
      setResult(previous => ({ ...previous, grants: [...previous.grants, receipt.grant] }));
      setGroupId("");
      setFeedback("space.grantSuccess");
    }
  }

  function openAction(kind, grant) {
    clearError();
    setFeedback("");
    setEditLevel(grant.accessLevel);
    setAction({ kind, grant });
  }

  function closeAction() {
    setAction(null);
    clearError();
  }

  async function changeGrant(kind) {
    const { grant } = action;
    const url = `${endpoint}/grants/${encodeURIComponent(grant.id)}`;
    const receipt = await mutate(async signal => {
      if (kind === "edit") {
        const result = await apiJson(url, { ...jsonOptions("PATCH", { accessLevel: editLevel }), signal });
        if (result?.grant?.id !== grant.id || result.grant.accessLevel !== editLevel) throw new Error("source_grant_receipt_invalid");
        return result;
      }
      const result = await apiJson(url, { method: "DELETE", signal });
      if (result?.ok !== true) throw new Error("source_grant_receipt_invalid");
      return result;
    });
    if (!receipt) return;
    setResult(previous => ({ ...previous, grants: kind === "edit"
      ? previous.grants.map(item => item.id === grant.id ? receipt.grant : item)
      : previous.grants.filter(item => item.id !== grant.id) }));
    setAction(null);
    setFeedback(kind === "edit" ? "space.grantUpdated" : "space.grantRevoked");
    onChange();
  }

  const groupsById = new Map(view.groups?.map(group => [group.id, group.name]));
  const grantedGroupIds = new Set(view.grants?.map(grant => grant.workspaceGroupId));
  const availableGroups = view.groups?.filter(group => !grantedGroupIds.has(group.id) && audience.canGrant(group.id)) || [];
  const selectedGroup = availableGroups.some(group => group.id === groupId) ? groupId : "";
  const groupName = grant => groupsById.get(grant.workspaceGroupId) || t("space.grantUnavailableGroup");

  return <section className="spaceSourceSection" aria-labelledby={headingId}>
    <header className="spaceSourceSectionHeading"><h3 id={headingId}>{t("space.grantHeading")}</h3></header>
    {view.status === "loading" && <p role="status">{t("agentChat.loading")}</p>}
    {view.status === "error" && <><p className="spaceSourceError" role="alert">{t("space.grantLoadFailed")}</p><button className="workspacePageSecondaryButton" type="button" onClick={reload}>{t("issues.reload")}</button></>}
    {view.status === "loaded" && <>
      <SourceAudience audience={audience} busy={pending} groupName={groupName} reload={reload} />
      {view.grants.length ? <ul className="spaceSourceGrants">{view.grants.map(grant => <li key={grant.id}>
        <div className="spaceSourceGrantIdentity"><span>{groupName(grant)}</span><small>{t(`space.access.${grant.accessLevel}`)}</small></div>
        <div className="spaceSourceActions">
          <button className="workspacePageSecondaryButton" type="button" disabled={pending} aria-label={t("space.grantEditGroup", { name: groupName(grant) })} onClick={() => openAction("edit", grant)}>{t("space.grantEdit")}</button>
          <button className="workspacePageSecondaryButton" type="button" disabled={pending} aria-label={t("space.grantRevokeGroup", { name: groupName(grant) })} onClick={() => openAction("revoke", grant)}>{t("space.grantRevoke")}</button>
        </div>
      </li>)}</ul> : <p className="catalogDescription">{t("space.grantNone")}</p>}
      {view.groups.length === 0 && <p className="catalogDescription">{t("space.grantNoGroups")}</p>}
      {availableGroups.length > 0 && <form className="spaceSourceForm" onSubmit={grantAccess}>
        <div className="selectField"><span>{t("space.grantGroup")}</span><select aria-label={t("space.grantGroup")} value={selectedGroup} required disabled={pending} onChange={event => { setGroupId(event.target.value); setFeedback(""); clearError(); }}>
          <option value="">{t("space.grantChooseGroup")}</option>
          {availableGroups.map(group => <option key={group.id} value={group.id}>{group.name}</option>)}
        </select></div>
        <AccessSelect level={level} disabled={pending} onChange={value => { setLevel(value); clearError(); }} />
        <button className="workspacePageSecondaryButton" type="submit" disabled={!selectedGroup || pending}>{t("space.grantSubmit")}</button>
      </form>}
      {!action && error && <p className="spaceSourceError" role="alert">{t(error.status === 409 ? "space.grantExists" : "space.grantFailed")}</p>}
      {!action && error?.status === 409 && <button className="workspacePageSecondaryButton" type="button" onClick={reload}>{t("issues.reload")}</button>}
      {feedback && <p className="spaceSourceFeedback" role="status">{t(feedback)}</p>}
      {action?.kind === "edit" && <WorkspaceDialog title={t("space.grantEditGroup", { name: groupName(action.grant) })} busy={pending} onClose={closeAction}
        error={error ? t("space.grantUpdateFailed") : ""}>
        <form onSubmit={event => { event.preventDefault(); if (editLevel !== action.grant.accessLevel) void changeGrant("edit"); }}>
          <AccessSelect level={editLevel} disabled={pending} onChange={value => { setEditLevel(value); clearError(); }} />
          <footer>
            <button type="button" disabled={pending} onClick={closeAction}>{t("agentRunRow.cancel")}</button>
            <button className="isPrimary" type="submit" disabled={pending || editLevel === action.grant.accessLevel}>{t("space.saveChanges")}</button>
          </footer>
        </form>
      </WorkspaceDialog>}
      {action?.kind === "revoke" && <ConfirmDialog open title={t("space.grantRevokeGroup", { name: groupName(action.grant) })}
        message={t("space.grantRevokeMessage")} busy={pending}
        error={error ? t("space.grantRevokeFailed") : ""} onCancel={closeAction} onConfirm={() => void changeGrant("revoke")} />}
    </>}
  </section>;
}

export function SourceDocumentPicker({ entries, onSelect, disabled, selectedError, existingPaths, optional = false, completed, total = entries.length }) {
  const { t } = useTranslation();
  const trigger = useRef(null);
  const picker = useRef(null);
  const helpId = useId();
  const pathsHeadingId = useId();
  const label = t(optional ? "space.sourceOptionalFiles" : "space.importFiles");

  function selectFiles(event) {
    const files = Array.from(event.target.files);
    event.target.value = "";
    if (files.length) onSelect(files.map(file => ({ file, path: file.name.normalize("NFC") })));
  }

  return <div className="spaceSourceImport">
    <div className="spaceSourceActions">
      <button ref={trigger} className="workspacePageSecondaryButton" type="button" disabled={disabled} aria-describedby={helpId} onClick={() => picker.current?.click()}>
        <Upload aria-hidden="true" />{label}
      </button>
      {entries.length > 0 && <button className="workspacePageSecondaryButton" type="button" disabled={disabled}
        onClick={() => { onSelect([]); trigger.current?.focus(); }}>{t("space.importClear")}</button>}
      {entries.length > 0 && completed != null && <span role="status">{completed} / {total}</span>}
    </div>
    <input hidden ref={picker} type="file" multiple accept={sourceDocumentAccept} disabled={disabled} aria-label={label} onChange={selectFiles} />
    <p className="catalogDescription" id={helpId}>{t("space.importHelp")}</p>
    {selectedError && <p className="spaceSourceError" role="alert">{t(selectedError)}</p>}
    {!selectedError && entries.length > 0 && <div className="spaceSourceImportPaths">
      <p id={pathsHeadingId}>{t("space.importPaths")}</p>
      <ul aria-labelledby={pathsHeadingId}>{entries.map(({ path }) => <li key={path}>
        <span>{path}</span>{existingPaths?.has(path) && <small>{t("space.importExisting")}</small>}
      </li>)}</ul>
      {existingPaths && <p className="catalogDescription">{t("space.importReplace")}</p>}
    </div>}
  </div>;
}

export function SourceDocumentImport({ endpoint, source, objects, initialUpload, onUploadOpened, onChange }) {
  const { t } = useTranslation();
  const [batch, setBatch] = useState(() => initialUpload || { status: "draft", entries: [] });
  const [completed, setCompleted] = useState(initialUpload?.count ?? 0);
  // Consume the creation handoff once. A remount after an access change
  // must never restore a stale retry list.
  useEffect(() => { if (initialUpload) onUploadOpened(); }, [initialUpload, onUploadOpened]);
  const { pending, error, mutate, clearError } = useSourceMutation();
  const headingId = useId();
  const entries = batch.entries || [];
  const selectedError = documentBatchError(entries);
  const existingPaths = new Set(objects.map(item => item.displayPath));
  const accepted = batch.count ?? 0;
  const failedAfterCreate = batch.afterCreate && batch.status === "failed";
  const uploadError = pending ? null : error || batch.error;
  const requestError = uploadError?.status === 413 ? "space.importTooLarge" : IMPORT_ERRORS.get(uploadError?.message) || "space.importFailed";

  function selectFiles(files) {
    clearError();
    setCompleted(0);
    setBatch({ status: "draft", entries: files });
  }

  async function importFiles(event) {
    event.preventDefault();
    if (selectedError || !entries.length) return;
    const result = await mutate(signal => importDocuments(endpoint, entries, signal, setCompleted, accepted));
    if (result) {
      setBatch(result);
      if (result.count > accepted) onChange();
    }
  }

  return <section className="spaceSourceSection" aria-labelledby={headingId}>
    <header className="spaceSourceSectionHeading"><h3 id={headingId}>{t("space.importHeading")}</h3></header>
    <form className="spaceSourceImport" onSubmit={importFiles} aria-busy={pending}>
      <p className="catalogDescription">{t("space.importTarget", { name: source.name })}</p>
      {uploadError && <div className="spaceSourceError" role="alert">
        {failedAfterCreate && <div>{t("space.importAfterCreateFailed")}</div>}
        {(!failedAfterCreate || requestError !== "space.importFailed") && <div>{t(requestError)}</div>}
      </div>}
      <SourceDocumentPicker entries={entries} onSelect={selectFiles} disabled={pending} selectedError={selectedError}
        existingPaths={existingPaths} completed={pending ? completed : accepted || null} total={accepted + entries.length} />
      <button className="workspacePagePrimaryButton" type="submit" disabled={pending || !entries.length || Boolean(selectedError)}>{t(pending ? "space.importWorking" : uploadError ? "space.importRetry" : "space.importSubmit")}</button>
      {batch.status === "accepted" && <p className="spaceSourceFeedback" role="status">{t("space.importAccepted", { count: batch.count })}</p>}
    </form>
  </section>;
}
