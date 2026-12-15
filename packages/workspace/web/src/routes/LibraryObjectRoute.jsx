
import { useTranslation } from "../i18n";
import { useEffect, useRef, useState } from "react";
import { useBlocker, useLocation, useNavigate, useOutletContext, useParams, useRouteLoaderData, useSearchParams } from "react-router";
import { ArrowLeft, Download, Eye, FileText, LoaderCircle, LockKeyhole, Pencil, Trash2 } from "lucide-react";
import { apiJson as api, apiUrl, jsonOptions } from "../api";
import { ShellPage } from "../shell/ShellPage";
import { DocumentPreview } from "../components/DocumentPreview";
import { officeFileType } from "../chat/officeFormats.mjs";
import { officePreviewUrl } from "../chat/attachments.mjs";
import { codePreviewCanRender } from "../chat/codePreviewFormats.mjs";
import SpreadsheetPreview from "../components/SpreadsheetPreview";
import { createNoteDraftStore } from "../library/noteDraftStore";
import { LibraryHistoryButtons, LibraryTextEditor } from "../library/LibraryTextEditor";
import { MarkdownContent } from "../chat/MarkdownContent";
import { NoteSaveController } from "../library/noteSaveController";
import { SpaceBreadcrumb } from "./SpaceBreadcrumb";
import { libraryFolderUrl, loadLibraryFolderPath } from "./spaceLibraryPaths";
import { SpaceMaterialView } from "./SpaceMaterialView";
import { ConfirmDialog } from "../components/ConfirmDialog";

function isImage(item) {
  return item.objectKind === "image" || item.contentType.startsWith("image/");
}

function canEmbed(item) {
  return Boolean(officeFileType(item.displayName)) || item.contentType === "application/pdf" || item.contentType.startsWith("text/") || codePreviewCanRender(item.displayName, item.contentType);
}

function canRequestText(item) {
  return ["file", "savedArtifact"].includes(item.objectKind) && item.status === "ready"
    && item.sizeBytes <= 1024 * 1024 && /\.(txt|log|md|markdown|jsonl?|ya?ml|toml|ini)$/i.test(item.displayName);
}

async function openDocument(item) {
  const isNote = item.objectKind === "note";
  if (!isNote && !canRequestText(item)) return null;
  try {
    const result = await api('/api/library/' + encodeURIComponent(item.id) + (isNote ? "/note" : "/text"));
    const body = isNote ? result.markdown : result.text;
    const object = result.object;
    if (object.id !== item.id || object.objectKind !== item.objectKind || typeof body !== "string"
        || !Number.isSafeInteger(object.contentGeneration) || object.contentGeneration < 1) {
      throw new Error("library_document_response_invalid");
    }
    return { object, markdown: body };
  } catch (error) {
    if (!isNote && error.status === 415 && error.message === "library_text_unsupported") return null;
    throw error;
  }
}

function isMarkdownFile(item) {
  const contentType = String(item?.contentType || "").split(";", 1)[0].trim().toLowerCase();
  return contentType === "text/markdown" || /\.(md|markdown)$/i.test(item?.displayName || "");
}

function PersonalFileBreadcrumb({ space, title, parentId }) {
  const { t } = useTranslation();
  const [loaded, setLoaded] = useState(null);
  const cachedPath = space.folderPath.at(-1)?.id === parentId ? space.folderPath : null;

  useEffect(() => {
    if (!parentId || cachedPath) return undefined;
    const controller = new AbortController();
    loadLibraryFolderPath(parentId, controller.signal).then(path => {
      if (!controller.signal.aborted) setLoaded({ parentId, path });
    }).catch(() => {});
    return () => controller.abort();
  }, [cachedPath, parentId]);

  const path = cachedPath || (loaded?.parentId === parentId ? loaded?.path : null);
  const folders = path || (parentId ? [{ id: parentId, displayName: t("libraryRoute.folder") }] : []);
  return <SpaceBreadcrumb target={space.breadcrumbTarget} current={title || t("space.fileDetails")} parents={[
    { label: t("space.materials"), to: space.materialsUrl },
    ...folders.map(folder => ({ label: folder.displayName, to: libraryFolderUrl(space.materialsUrl, folder.id) })),
  ]} />;
}

function PersonalCitationBreadcrumb({ space, objectId, material }) {
  const [metadata, setMetadata] = useState(null);
  const authorizedId = material?.id;
  useEffect(() => {
    if (authorizedId !== objectId) return undefined;
    const controller = new AbortController();
    api(`/api/library/${encodeURIComponent(objectId)}`, { signal: controller.signal }).then(({ object }) => {
      if (!controller.signal.aborted && object.id === objectId) setMetadata(object);
    }).catch(() => {});
    return () => controller.abort();
  }, [authorizedId, objectId]);

  return <PersonalFileBreadcrumb space={space} title={material?.displayName}
    parentId={authorizedId === metadata?.id ? metadata?.parentFolderId : null} />;
}

function LibraryPreviewPageContent({ inline = false, space } = {}) {
  const { t } = useTranslation();
  const params = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const { workspace } = useRouteLoaderData("workspace");
  const { user } = useRouteLoaderData("authenticated");
  const base = `/w/${encodeURIComponent(workspace.id)}`;
  const [searchParams] = useSearchParams();
  const libraryObjectId = String(params.libraryObjectId || "");
  const folderId = searchParams.get("folder") || "";
  const [item, setItem] = useState(null);
  const [markdown, setMarkdown] = useState("");
  const [noteTitle, setNoteTitle] = useState("");
  const [renamingTitle, setRenamingTitle] = useState(false);
  const [loading, setLoading] = useState(true);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState("");
  const [saveState, setSaveState] = useState(null);
  const [drafts, setDrafts] = useState([]);
  const [comparison, setComparison] = useState(null);
  const controllerRef = useRef(null);
  const editorRef = useRef(null);
  const [history, setHistory] = useState(null);
  const [preview, setPreview] = useState(false);
  const createdNote = useRef(null);
  const confirmedNoteRef = useRef(null);
  const loadEpochRef = useRef(0);
  const storeRef = useRef(null);
  const fallbackDraftIdRef = useRef(crypto.randomUUID().replaceAll("-", ""));
  const clientDraftId = searchParams.get("draft") || fallbackDraftIdRef.current;
  const saveStatus = saveState ? t(`libraryObjectRoute.saveState.${saveState.status}`) : "";
  const blocker = useBlocker(({ currentLocation, nextLocation }) =>
    (currentLocation.pathname !== nextLocation.pathname || currentLocation.search !== nextLocation.search)
      && Boolean(controllerRef.current?.requiresDraftPersistence));

  useEffect(() => {
    if (blocker.state !== "blocked") return undefined;
    let cancelled = false;
    const controller = controllerRef.current;
    void controller?.persist().then(() => {
      if (!cancelled && controllerRef.current === controller && !controller.requiresDraftPersistence) blocker.proceed();
    }).catch(() => {});
    return () => { cancelled = true; };
  }, [blocker]);

  function draftStore() {
    storeRef.current ||= createNoteDraftStore();
    return storeRef.current;
  }

  function beginController(note, document, epoch, recovered) {
    const previousSave = controllerRef.current?.dispose();
    let controller;
    let redirected = false;
    controller = new NoteSaveController({
      userId: String(user.id), noteId: note.id || null, clientDraftId,
      editInstanceId: crypto.randomUUID(), parentFolderId: folderId,
      baseGeneration: note.contentGeneration || 0, document, recovered, store: draftStore(),
      send: async operation => {
        // A recovery controller shares the editor's single in-flight request boundary.
        await previousSave;
        if (note.objectKind !== "note") {
          return api('/api/library/' + encodeURIComponent(note.id) + "/text", jsonOptions("PUT", {
            saveId: operation.saveId, baseGeneration: operation.baseGeneration, text: operation.document.markdown,
          }));
        }
        return operation.noteId
          ? api(`/api/library/${encodeURIComponent(operation.noteId)}/note`, jsonOptions("PUT", {
            saveId: operation.saveId, baseGeneration: operation.baseGeneration, ...operation.document,
          }))
          : api("/api/library/notes", jsonOptions("POST", {
            saveId: operation.saveId, parentFolderId: operation.parentFolderId, ...operation.document,
          }));
      },
      onState: state => {
        if (epoch !== loadEpochRef.current || controllerRef.current !== controller) return;
        setSaveState(state);
        setError(state.error && state.status !== "conflict"
          ? state.error === "note_body_too_large" && note.objectKind !== "note" ? t("libraryObjectRoute.fileTooLarge")
            : state.error === "library_name_conflict" ? t("libraryObjectRoute.nameConflictHelp") : t("libraryObjectRoute.saveFailedHelp") : "");
      },
      onConfirmed: (result, confirmedDocument) => {
        if (epoch !== loadEpochRef.current || controllerRef.current !== controller) return;
        confirmedNoteRef.current = { note: result.object, document: confirmedDocument };
        setItem(result.object);
        if (note.objectKind !== "note") return;
        const currentTitle = controller.state.draft.document.displayName;
        setNoteTitle(currentTitle === "Untitled" ? "" : currentTitle);
        if (!note.id && !redirected && controller.state.status === "saved") {
          redirected = true;
          createdNote.current = result.object.id;
          navigate(`${base}/library/${encodeURIComponent(result.object.id)}${folderId ? `?folder=${encodeURIComponent(folderId)}` : ""}`, { replace: true, state: null });
        }
      },
    });
    controllerRef.current = controller;
    setSaveState(controller.state);
    if (!note.id && document.markdown.trim()) void controller.persist().catch(() => {});
  }

  function backToLibrary() {
    navigate(folderId ? `${base}/library?folder=${encodeURIComponent(folderId)}` : `${base}/library`);
  }

  async function load(epoch = ++loadEpochRef.current) {
    confirmedNoteRef.current = null;
    setLoading(true);
    setItem(null);
    setNoteTitle("");
    setMarkdown("");
    setError("");
    setSaveState(null);
    setHistory(null);
    setPreview(false);
    setDrafts([]);
    setComparison(null);
    try {
      let note;
      let body = null;
      if (libraryObjectId === "new") {
        const draft = location.state?.noteDraft || { name: "Untitled", markdown: "" };
        note = { id: "", objectKind: "note", contentType: "text/markdown", displayName: draft.name || "Untitled", contentGeneration: 0, status: "draft" };
        body = draft.markdown || "";
        if (!searchParams.get("draft")) {
          navigate(`${base}/library/new?${new URLSearchParams({ draft: clientDraftId, ...(folderId ? { folder: folderId } : {}) })}`, { replace: true, state: location.state });
        }
      } else {
        const result = await api(`/api/library/${encodeURIComponent(libraryObjectId)}`);
        if (epoch !== loadEpochRef.current) return;
        note = result.object;
        if (note.id !== libraryObjectId) throw new Error("note_response_identity_mismatch");
        if (note.objectKind === "folder") {
          navigate(`${base}/library?folder=${encodeURIComponent(note.id)}`, { replace: true });
          return;
        }
        const opened = await openDocument(note);
        if (epoch !== loadEpochRef.current) return;
        if (opened) {
          note = opened.object;
          body = opened.markdown;
          setPreview(note.objectKind !== "note" && isMarkdownFile(note));
        }
      }
      if (epoch !== loadEpochRef.current) return;
      setItem(note);
      if (body !== null) {
        const document = { displayName: note.displayName, markdown: body };
        confirmedNoteRef.current = { note, document };
        setNoteTitle(note.displayName === "Untitled" ? "" : note.displayName);
        setMarkdown(body);
        setRenamingTitle(!note.id);
        beginController(note, document, epoch);
        const currentDraftKey = controllerRef.current.state.draft.key;
        const local = await draftStore().list(String(user.id), note.id || clientDraftId);
        if (epoch === loadEpochRef.current) setDrafts(local.filter(record => record.key !== currentDraftKey));
      }
    } catch {
      if (epoch === loadEpochRef.current) setError(t("libraryObjectRoute.unableToOpenFile"));
    } finally {
      if (epoch === loadEpochRef.current) setLoading(false);
    }
  }

  // biome-ignore lint/correctness/useExhaustiveDependencies: Scalar owner and route identities are the load boundary; render-local handlers must not retrigger it.
  useEffect(() => {
    if (createdNote.current === libraryObjectId && controllerRef.current?.state.draft.userId === String(user.id)) {
      createdNote.current = null;
      return;
    }
    createdNote.current = null;
    const epoch = ++loadEpochRef.current;
    controllerRef.current?.dispose();
    controllerRef.current = null;
    void load(epoch);
  }, [libraryObjectId, folderId, clientDraftId, user.id, workspace.id]);

  useEffect(() => () => {
    loadEpochRef.current++;
    controllerRef.current?.dispose();
    controllerRef.current = null;
  }, []);

  useEffect(() => {
    const persist = () => { void controllerRef.current?.persist().catch(() => {}); };
    const retry = () => { if (controllerRef.current?.state.status === "error") void controllerRef.current.flush(); };
    const beforeUnload = event => {
      if (controllerRef.current?.requiresDraftPersistence) { event.preventDefault(); event.returnValue = ""; }
    };
    window.addEventListener("pagehide", persist);
    window.addEventListener("online", retry);
    window.addEventListener("beforeunload", beforeUnload);
    return () => { window.removeEventListener("pagehide", persist); window.removeEventListener("online", retry); window.removeEventListener("beforeunload", beforeUnload); };
  }, []);

  function updateNote(title, body) {
    setNoteTitle(title);
    setMarkdown(body);
    controllerRef.current?.edit({ displayName: title.trim() || "Untitled", markdown: body });
  }

  function recoverDraft(record) {
    const confirmed = confirmedNoteRef.current;
    if (!confirmed) return;
    setNoteTitle(record.document.displayName);
    setMarkdown(record.document.markdown);
    setPreview(false);
    setDrafts([]);
    beginController(confirmed.note, confirmed.document, loadEpochRef.current, record);
    void controllerRef.current.flush();
  }

  async function compareRemote() {
    const epoch = loadEpochRef.current;
    const id = controllerRef.current?.state.draft.noteId;
    if (!id) return;
    setError("");
    try {
      const remote = await openDocument(confirmedNoteRef.current.note);
      if (!remote) throw new Error("library_document_unavailable");
      if (epoch === loadEpochRef.current) setComparison(remote);
    } catch {
      if (epoch === loadEpochRef.current) setError(t("libraryObjectRoute.compareFailed"));
    }
  }

  function resubmit() {
    if (!comparison) return;
    controllerRef.current.rebase(comparison.object.contentGeneration);
    setComparison(null);
    void controllerRef.current.flush();
  }

  function saveCopy() {
    const draft = controllerRef.current?.state.draft.document;
    if (!draft) return;
    navigate(`${base}/library/new?${new URLSearchParams({ draft: crypto.randomUUID().replaceAll("-", ""), ...(folderId ? { folder: folderId } : {}) })}`, {
      state: { noteDraft: { name: t("libraryObjectRoute.copyTitle", { title: draft.displayName }), markdown: draft.markdown } },
    });
  }

  async function deleteItem() {
    if (!item || deleting) return;
    setDeleting(true);
    setError("");
    try {
      await api(`/api/library/${item.id}`, { method: "DELETE" });
      backToLibrary();
    } catch {
      setError(t("libraryObjectRoute.unableToMoveThisItemToTrash"));
    } finally {
      setDeleting(false);
    }
  }

  const isNote = item?.objectKind === "note";
  const editable = Boolean(item && saveState);
  const showPreview = editable && preview;
  const isOffice = Boolean(officeFileType(item?.displayName));
  const isSpreadsheet = /\.xlsx$/i.test(item?.displayName || "");
  const isMarkdown = Boolean(item && !isNote && isMarkdownFile(item));
  const isCode = Boolean(item && !editable && !isNote && !isOffice && !isMarkdown && codePreviewCanRender(item.displayName, item.contentType));
  const displayedTitle = isNote ? noteTitle || t("libraryObjectRoute.untitled") : item?.displayName;
  const currentItem = item?.id === (libraryObjectId === "new" ? "" : libraryObjectId) ? item : null;
  const parentId = currentItem ? (currentItem.id ? currentItem.parentFolderId : folderId) : null;

  return <>
    {space ? <PersonalFileBreadcrumb space={space} parentId={parentId} title={currentItem ? displayedTitle : null} /> : null}
    <div className={`libraryPreviewMain${isOffice ? " libraryOfficePreview" : ""}${isSpreadsheet ? " librarySpreadsheetPreviewPage" : ""}${isCode ? " libraryCodePreviewPage" : ""}`}>
    <span className="srOnly" role="status" aria-live="polite">{saveStatus}</span>
    {!space || item ? <header className="libraryPreviewHeader">
      {isNote ? <nav className="libraryNoteIdentity" aria-label={t("libraryObjectRoute.notePath")}>
        {!inline ? <><button type="button" onClick={backToLibrary}>{t("agentRoute.private")}</button><span aria-hidden="true">/</span></> : null}
        {renamingTitle
          ? <input
            autoFocus
            value={noteTitle}
            onChange={(event) => updateNote(event.target.value, markdown)}
            onBlur={() => setRenamingTitle(false)}
            onKeyDown={(event) => {
              if (event.key !== "Enter" && event.key !== "Escape") return;
              event.preventDefault();
              setRenamingTitle(false);
            }}
            aria-label={t("libraryObjectRoute.noteTitle")}
            placeholder={t("libraryObjectRoute.untitled")}
          />
          : <button className="libraryNoteName" type="button" onClick={() => setRenamingTitle(true)} aria-label={t("libraryObjectRoute.renameNote")}>{space ? t("libraryObjectRoute.renameNote") : displayedTitle}</button>}
        <small><LockKeyhole aria-hidden="true" />{t("agentRoute.private")}</small>
        <small>{saveStatus}</small>
        <button type="button" disabled={loading || saveState?.status === "syncing" || saveState?.status === "conflict"} onClick={() => void controllerRef.current?.flush()}>{t("libraryObjectRoute.saveNow")}</button>
      </nav> : space ? null : inline ? <div className="libraryFileTitle"><strong>{displayedTitle || t("libraryObjectRoute.openingFile")}</strong></div> : <nav aria-label={t("libraryObjectRoute.libraryPath")}><button type="button" onClick={backToLibrary}><ArrowLeft aria-hidden="true" />{t("libraryObjectRoute.library")}</button>{item && <><span>/</span><strong>{displayedTitle}</strong></>}</nav>}
      {item && <div className="libraryPreviewActions">
        {!editable && error && <small className="error" role="alert">{error}</small>}
        {editable && !isNote && saveState.status !== "saved" && <small>{saveStatus}</small>}
        {editable && isMarkdown && <button type="button" onClick={() => setPreview(!preview)}
          aria-label={preview ? t("libraryObjectRoute.editText") : t("libraryObjectRoute.previewText")}
          title={preview ? t("libraryObjectRoute.editText") : t("libraryObjectRoute.previewText")}>
          {preview ? <Pencil aria-hidden="true" /> : <Eye aria-hidden="true" />}
        </button>}
        {editable && !showPreview && <LibraryHistoryButtons editorRef={editorRef} history={history}
          undoLabel={t("libraryObjectRoute.undo")} redoLabel={t("libraryObjectRoute.redo")} />}
        {!isNote && <>
          <a href={apiUrl('/api/library/' + encodeURIComponent(item.id) + '/download')}
            onClick={async event => {
              const controller = controllerRef.current;
              if (!controller || controller.state.status === "saved") return;
              event.preventDefault();
              const url = event.currentTarget.href;
              await controller.flush();
              if (controller === controllerRef.current && controller.state.status === "saved") window.location.assign(url);
            }} aria-label={t("workspaceContextPanel.download")}><Download aria-hidden="true" /></a>
          <button type="button" disabled={deleting} onClick={() => void deleteItem()} aria-label={t("agentRoute.moveToTrash")}><Trash2 aria-hidden="true" /></button>
        </>}
      </div>}
    </header> : null}
    <section className={`libraryPreviewBody${editable ? " libraryNotePreview" : ""}${isMarkdown && !editable ? " isMarkdown" : ""}${isCode ? " isCode" : ""}`}>
      {loading ? <div className="libraryEmptyState" role="status" aria-live="polite"><LoaderCircle className="statusIcon" aria-hidden="true" />{t("libraryObjectRoute.openingFile")}</div> : !item ? error && <div className="libraryEmptyState" role="alert">{error}<button className="pluginEnableButton" type="button" onClick={() => void load()}>{t("libraryObjectRoute.retry")}</button></div> : <>{editable ? <div className="libraryNoteEditor">
        {drafts.length > 0 && <div className="libraryNoteActions"><span role="status">{t("libraryObjectRoute.draftsAvailable")}</span>{drafts.map(record => <button type="button" className="pluginEnableButton" key={record.key} onClick={() => recoverDraft(record)}>{t("libraryObjectRoute.recoverDraft", { title: record.document.displayName, time: new Date(record.updatedAt).toLocaleString() })}</button>)}<button type="button" className="pluginEnableButton" onClick={() => setDrafts([])}>{t("libraryObjectRoute.useServerVersion")}</button></div>}
        {saveState?.status === "conflict" && <div className="libraryNoteActions"><span role="alert">{isNote ? t("libraryObjectRoute.conflictHelp") : t("libraryObjectRoute.fileConflict")}</span><button type="button" className="pluginEnableButton" onClick={() => void compareRemote()}>{t("libraryObjectRoute.compare")}</button>{isNote && <button type="button" className="pluginEnableButton" onClick={saveCopy}>{t("libraryObjectRoute.saveCopy")}</button>}{comparison && <button type="button" className="pluginEnableButton" onClick={resubmit}>{t("libraryObjectRoute.resubmit")}</button>}</div>}
        {error ? <div className="libraryNoteActions"><span className="error" role="alert">{error}</span>{saveState?.status !== "conflict" ? <button className="pluginEnableButton" type="button" onClick={() => void controllerRef.current?.flush()}>{t("libraryObjectRoute.retry")}</button> : null}</div> : null}
        {comparison && <section aria-label={t("libraryObjectRoute.compare")}><label>{t("libraryObjectRoute.localVersion")}<strong>{noteTitle}</strong><textarea readOnly value={markdown} /></label><label>{t("libraryObjectRoute.serverVersion")}<strong>{comparison.object.displayName}</strong><textarea readOnly value={comparison.markdown} /></label></section>}
        {showPreview && <div className="documentTextPreview libraryMarkdownPreview"><MarkdownContent text={markdown} /></div>}
        <div hidden={showPreview}>
          <LibraryTextEditor key={saveState.draft.editInstanceId} editorRef={editorRef} onHistoryChange={setHistory}
            value={markdown} onChange={body => updateNote(noteTitle, body)} onSave={() => void controllerRef.current?.flush()}
            fileName={isNote ? undefined : item.displayName}
            label={isNote ? t("libraryObjectRoute.noteContent") : item.displayName}
            placeholder={isNote ? t("libraryObjectRoute.startWritingOrTypeForCommands") : undefined} />
        </div>
      </div> : isImage(item) ? <img className="libraryPreviewImage" src={apiUrl(`/api/library/${item.id}/preview`)} alt={item.displayName} /> : isSpreadsheet ? <SpreadsheetPreview className="libraryPreviewFrame" src={apiUrl(`/api/spreadsheet-preview/userLibraryObject/${item.id}`)} printSrc={officePreviewUrl("userLibraryObject", item.id)} title={item.displayName} /> : canEmbed(item) ? <DocumentPreview className={isMarkdown ? "libraryMarkdownPreview" : isCode ? "libraryCodePreview" : "libraryPreviewFrame"} src={officeFileType(item.displayName) ? officePreviewUrl("userLibraryObject", item.id) : apiUrl(`/api/library/${item.id}/preview`)} title={item.displayName} contentType={item.contentType} /> : <div className="libraryPreviewUnsupported"><FileText aria-hidden="true" />{space ? null : <strong>{item.displayName}</strong>}<span>{t("libraryObjectRoute.onlinePreviewIsUnavailableForThisFileType")}</span><a href={apiUrl(`/api/library/${item.id}/download`)}><Download aria-hidden="true" />{t("libraryObjectRoute.downloadFile")}</a></div>}</>}
    </section>
  </div><ConfirmDialog open={blocker.state === "blocked"} title={t("libraryObjectRoute.leaveTitle")} message={t("libraryObjectRoute.leaveHelp")} confirmLabel={t("libraryObjectRoute.leaveWithoutDraft")} cancelLabel={t("libraryObjectRoute.stay")} onCancel={() => blocker.reset()} onConfirm={() => blocker.proceed()} /></>;
}

export default function LibraryPreviewPage({ embedded = false, inline = false } = {}) {
  useTranslation();
  const { workspace } = useRouteLoaderData("workspace");
  const params = useParams();
  const [search] = useSearchParams();
  const outlet = useOutletContext();
  const space = inline ? outlet : null;
  const objectId = params.libraryObjectId;
  const citation = search.has("representationId") ? <SpaceMaterialView key={objectId} workspaceId={workspace.id} kind="userLibraryObject"
    objectId={objectId} representationId={search.get("representationId")} offset={Number(search.get("offset") || 0)} highlight={search.get("highlight")}
    renderBreadcrumb={space ? material => <PersonalCitationBreadcrumb space={space} objectId={objectId} material={material} /> : undefined} /> : null;
  const content = citation ? (space ? citation : <section className="catalogPage"><div className="catalogWorkspace hasDetail">{citation}</div></section>)
    : <LibraryPreviewPageContent inline={inline} space={space} />;
  return embedded ? content : <ShellPage>{content}</ShellPage>;
}
