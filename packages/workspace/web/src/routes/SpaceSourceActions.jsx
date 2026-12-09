import { useEffect, useId, useRef, useState } from "react";
import { Upload } from "lucide-react";
import { apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { useSourceMutation } from "./spaceSourceRequests";

const ACCESS_LEVELS = ["read", "write", "control"];
const MAX_WORD_FILES = 50;
const IMPORT_ERRORS = new Map([
  ["material_processor_unavailable", "space.importProcessorUnavailable"],
  ["source_import_batch_too_large", "space.importLimit"],
  ["source_import_duplicate_path", "space.importDuplicate"],
  ["source_import_path_invalid", "space.importInvalidPath"],
  ["source_import_word_file_required", "space.importWrongType"],
]);

export function SourceGroupAccess({ endpoint, workspaceEndpoint }) {
  const { t } = useTranslation();
  const [groupId, setGroupId] = useState("");
  const [level, setLevel] = useState("read");
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState(null);
  const [saved, setSaved] = useState(false);
  const { pending, error, mutate, clearError } = useSourceMutation();
  const headingId = useId();
  const view = result?.revision === revision ? result : { status: "loading" };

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
    setRevision(value => value + 1);
    setGroupId("");
    setSaved(false);
    clearError();
  }

  async function grantAccess(event) {
    event.preventDefault();
    if (!groupId) return;
    setSaved(false);
    const receipt = await mutate(signal => apiJson(`${endpoint}/grants`, {
      ...jsonOptions("POST", { workspaceGroupId: groupId, accessLevel: level }), signal,
    }));
    if (receipt) {
      setResult(previous => ({ ...previous, grants: [...previous.grants, receipt.grant] }));
      setGroupId("");
      setSaved(true);
    }
  }

  const groupsById = new Map(view.groups?.map(group => [group.id, group.name]));
  const grantedGroupIds = new Set(view.grants?.map(grant => grant.workspaceGroupId));
  const availableGroups = view.groups?.filter(group => !grantedGroupIds.has(group.id)) || [];

  return <section className="spaceSourceSection" aria-labelledby={headingId}>
    <header className="spaceSourceSectionHeading"><h3 id={headingId}>{t("space.grantHeading")}</h3></header>
    {view.status === "loading" && <p role="status">{t("agentChat.loading")}</p>}
    {view.status === "error" && <><p className="spaceSourceError" role="alert">{t("space.grantLoadFailed")}</p><button className="workspacePageSecondaryButton" type="button" onClick={reload}>{t("issues.reload")}</button></>}
    {view.status === "loaded" && <>
      {view.grants.length ? <ul className="spaceSourceGrants">{view.grants.map(grant => <li key={grant.id}>
        <span>{groupsById.get(grant.workspaceGroupId) || t("space.grantUnavailableGroup")}</span><small>{t(`space.access.${grant.accessLevel}`)}</small>
      </li>)}</ul> : <p className="catalogDescription">{t("space.grantNone")}</p>}
      {view.groups.length === 0 && <p className="catalogDescription">{t("space.grantNoGroups")}</p>}
      {availableGroups.length > 0 && <form className="spaceSourceForm" onSubmit={grantAccess}>
        <label><span>{t("space.grantGroup")}</span><select value={groupId} required disabled={pending} onChange={event => { setGroupId(event.target.value); setSaved(false); clearError(); }}>
          <option value="">{t("space.grantChooseGroup")}</option>
          {availableGroups.map(group => <option key={group.id} value={group.id}>{group.name}</option>)}
        </select></label>
        <label><span>{t("space.access")}</span><select value={level} disabled={pending} onChange={event => { setLevel(event.target.value); clearError(); }}>
          {ACCESS_LEVELS.map(value => <option key={value} value={value}>{t(`space.access.${value}`)}</option>)}
        </select></label>
        <button className="workspacePageSecondaryButton" type="submit" disabled={!groupId || pending}>{t("space.grantSubmit")}</button>
      </form>}
      {error && <p className="spaceSourceError" role="alert">{t(error.status === 409 ? "space.grantExists" : "space.grantFailed")}</p>}
      {error?.status === 409 && <button className="workspacePageSecondaryButton" type="button" onClick={reload}>{t("issues.reload")}</button>}
      {saved && <p className="spaceSourceFeedback" role="status">{t("space.grantSuccess")}</p>}
    </>}
  </section>;
}

function wordBatchError(entries) {
  if (entries.length > MAX_WORD_FILES) return "space.importLimit";
  if (entries.some(({ path }) => !/^.+\.docx?$/i.test(path))) return "space.importWrongType";
  if (new Set(entries.map(({ path }) => path)).size !== entries.length) return "space.importDuplicate";
  return null;
}

export function SourceWordImport({ endpoint, objects, onChange }) {
  const { t } = useTranslation();
  const picker = useRef(null);
  const [entries, setEntries] = useState([]);
  const [accepted, setAccepted] = useState(0);
  const { pending, error, mutate, clearError } = useSourceMutation();
  const headingId = useId();
  const helpId = useId();
  const pathsHeadingId = useId();
  const selectedError = wordBatchError(entries);
  const existingPaths = new Set(objects.map(item => item.displayPath));
  const requestError = error?.status === 413 ? "space.importTooLarge" : IMPORT_ERRORS.get(error?.message) || "space.importFailed";

  function selectFiles(event) {
    const files = Array.from(event.target.files);
    setEntries(files.map(file => ({ file, path: file.name.normalize("NFC") })));
    setAccepted(0);
    clearError();
  }

  async function importFiles(event) {
    event.preventDefault();
    if (selectedError || !entries.length) return;
    const body = new FormData();
    for (const { file, path } of entries) {
      body.append("files", file);
      body.append("displayPaths", path);
    }
    const result = await mutate(signal => apiJson(`${endpoint}/objects/import`, { method: "POST", signal, body }));
    if (result) {
      setAccepted(result.objects.length);
      setEntries([]);
      picker.current.value = "";
      onChange();
    }
  }

  return <section className="spaceSourceSection" aria-labelledby={headingId}>
    <header className="spaceSourceSectionHeading"><h3 id={headingId}>{t("space.importHeading")}</h3></header>
    <form className="spaceSourceImport" onSubmit={importFiles}>
      <button className="workspacePageSecondaryButton" type="button" disabled={pending} aria-describedby={helpId} onClick={() => picker.current?.click()}>
        <Upload aria-hidden="true" />{t("space.importFiles")}
      </button>
      <input hidden ref={picker} type="file" multiple accept=".doc,.docx" disabled={pending} aria-label={t("space.importFiles")} onChange={selectFiles} />
      <p className="catalogDescription" id={helpId}>{t("space.importLimit")}</p>
      {!selectedError && entries.length > 0 && <div className="spaceSourceImportPaths">
        <p id={pathsHeadingId}>{t("space.importPaths")}</p>
        <ul aria-labelledby={pathsHeadingId}>{entries.map(({ path }) => <li key={path}>
          <span>{path}</span>{existingPaths.has(path) && <small>{t("space.importExisting")}</small>}
        </li>)}</ul>
        <p className="catalogDescription">{t("space.importReplace")}</p>
      </div>}
      {selectedError && <p className="spaceSourceError" role="alert">{t(selectedError)}</p>}
      {error && <p className="spaceSourceError" role="alert">{t(requestError)}</p>}
      <button className="workspacePagePrimaryButton" type="submit" disabled={pending || !entries.length || Boolean(selectedError)}>{t(pending ? "space.importWorking" : "space.importSubmit")}</button>
      {accepted > 0 && <p className="spaceSourceFeedback" role="status">{t("space.importAccepted", { count: accepted })}</p>}
    </form>
  </section>;
}
