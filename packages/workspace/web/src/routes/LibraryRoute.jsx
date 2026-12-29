import { i18n } from "../i18n";
import { t } from "../i18n";
import { useTranslation } from "../i18n";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, Outlet, useNavigate, useParams, useRouteLoaderData, useSearchParams } from "react-router";
import {
  BookOpen, ChevronDown, Download, FileText, Folder, FolderInput,
  Image as ImageIcon, LoaderCircle, MessageSquarePlus, Minus,
  Trash2, Upload, X,
} from "lucide-react";
import { ApiError, apiJson as api, apiUrl, jsonOptions } from "../api";
import { OperationClient } from "../chat/operationReceipts";
import { LibraryTemplatesDialog } from "./LibraryTemplatesDialog";
import { useModalDialog } from "../components/useModalDialog";
import { ShellPage } from "../shell/ShellPage";
import { CatalogDetailView } from "../components/CatalogDetailView";
import { Menu } from "@centaeris/ui/primitives/menu";
import { SpaceSources } from "./SpaceSources";
import { libraryFolderUrl, loadLibraryFolderPath } from "./spaceLibraryPaths";
import { LibraryBreadcrumb } from "./LibraryBreadcrumb";
import "../catalog.css";
import { libraryUploadMatches } from "../upload";
import { MAX_UPLOAD_SELECTION_FILES, uploadInBatches } from "../uploadBatches";

function isImage(item) {
  return item.objectKind === "image" || item.contentType.startsWith("image/");
}

function isFolder(item) {
  return item.objectKind === "folder";
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatDate(value) {
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return "—";
  return new Intl.DateTimeFormat(i18n.resolvedLanguage, { month: "short", day: "numeric" }).format(date);
}

function statusLabel(item) {
  if (item.status === "ready") return "";
  if (item.status === "processing") return t("libraryRoute.processing");
  if (item.status === "failed") return t("libraryRoute.processingFailed");
  throw new Error(`unsupported library status: ${item.status}`);
}

const LIBRARY_VIEWS = new Set(["materials", "knowledge"]);

function uploadFileKey(file) {
  return [file.name, file.size, file.lastModified, file.type].join("\u0000");
}

// Batch progress updates shouldn't rerender every row of a large selection.
const UploadQueue = memo(function UploadQueue({ files, uploading, onRemove }) {
  const { t } = useTranslation();
  return <div className="libraryUploadQueue" aria-label={t("libraryRoute.uploadQueue")}>
    {files.map(file => <div className="libraryUploadQueueItem" key={uploadFileKey(file)}>
      <span><FileText aria-hidden="true" /></span>
      <div><strong>{file.name}</strong><small>{formatBytes(file.size)}</small></div>
      <button type="button" disabled={uploading} onClick={() => onRemove(file)} aria-label={t("attachmentCard.removeValue", { value1: file.name })}>
        <X aria-hidden="true" />
      </button>
    </div>)}
  </div>;
});

function LibraryPageContent({ embedded = false } = {}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { libraryObjectId } = useParams();
  const { workspace } = useRouteLoaderData("workspace");
  const { user } = useRouteLoaderData("authenticated");
  const operations = useMemo(() => new OperationClient({ userId: user.id, workspaceId: workspace.id, command: "createSession" }), [user.id, workspace.id]);
  const operationScopeRef = useRef({ operations, active: true });
  if (operationScopeRef.current.operations !== operations) operationScopeRef.current = { operations, active: true };
  useEffect(() => {
    const scope = operationScopeRef.current;
    if (scope.operations !== operations) return undefined;
    scope.active = true;
    return () => { scope.active = false; };
  }, [operations]);
  const base = `/w/${encodeURIComponent(workspace.id)}`;
  const [searchParams] = useSearchParams();
  const fileInputRef = useRef(null);
  const libraryView = searchParams.get("view") || "materials";
  const showingSources = libraryView === "knowledge";
  const showingSourceDirectory = showingSources && !searchParams.get("source");
  const showingDetail = showingSources ? !showingSourceDirectory : Boolean(libraryObjectId);
  const [breadcrumbTarget, setBreadcrumbTarget] = useState(null);
  const [sourceActionsTarget, setSourceActionsTarget] = useState(null);
  const canCreateSource = workspace.role === "owner" || workspace.role === "admin";
  const [sourceFormWorkspaceId, setSourceFormWorkspaceId] = useState(null);
  const showSourceForm = showingSourceDirectory && sourceFormWorkspaceId === workspace.id;
  if (sourceFormWorkspaceId && !showSourceForm) setSourceFormWorkspaceId(null);
  const materialsUrl = `${base}/library`;
  const sourcesUrl = `${materialsUrl}?view=knowledge`;
  const folderId = searchParams.get("folder") || "";
  const [objects, setObjects] = useState([]);
  const [folderPath, setFolderPath] = useState([]);
  const [filter, setFilter] = useState("all");
  const [loading, setLoading] = useState(true);
  const [newMenuOpen, setNewMenuOpen] = useState(false);
  const [templatesOpen, setTemplatesOpen] = useState(false);
  const [uploading, setUploading] = useState(false);
  const uploadRequest = useRef(null);
  const [uploadProgress, setUploadProgress] = useState(null);
  const [uploadQueue, setUploadQueue] = useState([]);
  const [uploadDialogError, setUploadDialogError] = useState("");
  const [uploadDragActive, setUploadDragActive] = useState(false);
  const [selectedIds, setSelectedIds] = useState([]);
  const [dialog, setDialog] = useState(() => searchParams.get("upload") === "1" ? "upload" : "");
  const [dialogTitle, setDialogTitle] = useState("");
  const [moveFolderId, setMoveFolderId] = useState("");
  const [moveObjects, setMoveObjects] = useState([]);
  const [moveLoading, setMoveLoading] = useState(false);
  const [creatingMoveFolder, setCreatingMoveFolder] = useState(false);
  const [moveFolderName, setMoveFolderName] = useState("");
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const [loadError, setLoadError] = useState(false);
  const dialogRef = useModalDialog({ open: Boolean(dialog), busy: working || uploading, onClose: closeDialog });

  if (!LIBRARY_VIEWS.has(libraryView)) throw new Error(`unsupported library view: ${libraryView}`);

  const selectedItems = objects.filter((item) => selectedIds.includes(item.id));

  function libraryUrl(nextFolderId = "") {
    return libraryFolderUrl(materialsUrl, nextFolderId);
  }

  async function loadLibrary({ preserveSelection = false, signal } = {}) {
    setLoading(true);
    setError("");
    setLoadError(false);
    try {
      const suffix = folderId ? `?parentFolderId=${encodeURIComponent(folderId)}` : "";
      const [library, path] = await Promise.all([
        api(`/api/library${suffix}`, { signal }), loadLibraryFolderPath(folderId),
      ]);
      if (signal?.aborted) return;
      setObjects(library.objects);
      setFolderPath(path);
      if (!preserveSelection) setSelectedIds([]);
    } catch (requestError) {
      if (signal?.aborted) return;
      if (requestError.status === 404 && folderId) {
        navigate(`${base}/library`, { replace: true });
        return;
      }
      setLoadError(true);
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }

  const previousDirectory = useRef({ folderId: null, objectId: null });
  // biome-ignore lint/correctness/useExhaustiveDependencies: Refresh the directory after closing an editor, while preserving its selection.
  useEffect(() => {
    if (showingSources) {
      previousDirectory.current = { folderId: null, objectId: null };
      return;
    }
    const previous = previousDirectory.current;
    if (libraryObjectId) {
      previousDirectory.current = { ...previous, objectId: libraryObjectId };
      return;
    }
    if (previous.folderId !== folderId) { setObjects([]); setFolderPath([]); }
    if (previous.folderId !== folderId || previous.objectId) void loadLibrary({ preserveSelection: previous.folderId === folderId });
    previousDirectory.current = { folderId, objectId: libraryObjectId };
  }, [folderId, libraryObjectId, showingSources]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: Changing catalogs intentionally clears view-local selection state.
  useEffect(() => {
    setSelectedIds([]);
  }, [libraryView]);

  // The picker and its in-flight batches belong only to the original destination.
  const uploadDestination = JSON.stringify([user.id, workspace.id, libraryView, folderId, libraryObjectId]);
  const lastDestination = useRef(uploadDestination);
  useEffect(() => {
    if (lastDestination.current !== uploadDestination) {
      lastDestination.current = uploadDestination;
      setUploading(false);
      setUploadProgress(null);
      setUploadQueue([]);
      setUploadDialogError("");
      setUploadDragActive(false);
      setDialog(current => current === "upload" ? "" : current);
    }
    return () => {
      uploadRequest.current?.abort();
      uploadRequest.current = null;
    };
  }, [uploadDestination]);

  function addUploadFiles(incomingFiles) {
    const files = Array.from(incomingFiles || []);
    if (!files.length || uploading) return;
    const existingKeys = new Set(uploadQueue.map(uploadFileKey));
    const nextKeys = new Set();
    const duplicate = files.find((file) => {
      const key = uploadFileKey(file);
      if (existingKeys.has(key) || nextKeys.has(key)) return true;
      nextKeys.add(key);
      return false;
    });
    if (duplicate) {
      setUploadDialogError(t("libraryRoute.valueIsAlreadyInTheUploadQueue", { value1: duplicate.name }));
      return;
    }
    if (uploadQueue.length + files.length > MAX_UPLOAD_SELECTION_FILES) {
      setUploadDialogError(t("libraryRoute.uploadUpToValueFilesAtATime", { value1: MAX_UPLOAD_SELECTION_FILES }));
      return;
    }
    setUploadDialogError("");
    setUploadProgress(null);
    setUploadQueue((current) => [...current, ...files]);
  }

  function selectUploadFile(event) {
    addUploadFiles(event.target.files);
    event.target.value = "";
  }

  function openUploadDialog() {
    setNewMenuOpen(false);
    setUploadProgress(null);
    setUploadQueue([]);
    setUploadDialogError("");
    setUploadDragActive(false);
    setDialog("upload");
  }

  function closeUploadDialog() {
    if (uploading) return;
    setUploadQueue([]);
    setUploadDialogError("");
    setUploadDragActive(false);
    setDialog("");
  }

  function closeDialog() {
    if (dialog === "upload") closeUploadDialog();
    else if (!working) {
      setError("");
      setDialog("");
    }
  }

  const removeUploadFile = useCallback(file => {
    setUploadProgress(null);
    setUploadQueue(current => current.filter(item => item !== file));
    setUploadDialogError("");
  }, []);

  async function uploadQueuedFiles() {
    if (!uploadQueue.length || uploadRequest.current) return;
    const controller = new AbortController();
    uploadRequest.current = controller;
    const { signal } = controller;
    const previous = uploadProgress?.completed ?? 0;
    const total = previous + uploadQueue.length;
    setUploading(true);
    setUploadProgress({ completed: previous, total });
    setUploadDialogError("");
    try {
      const { remaining, completed } = await uploadInBatches({
        entries: uploadQueue,
        signal,
        formData(files) {
          const body = new FormData();
          files.forEach(file => body.append("files", file));
          if (folderId) body.append("parentFolderId", folderId);
          return body;
        },
        async send(body, files) {
          const result = await api("/api/library", { method: "POST", body, signal });
          if (!await libraryUploadMatches(files, result.objects)) throw new Error("library_upload_response_invalid");
        },
        onProgress: count => setUploadProgress({ completed: previous + count, total }),
      });
      if (signal.aborted) return;
      setUploadQueue(remaining);
      if (remaining.length) setUploadDialogError(t("libraryRoute.uploadFailed"));
      else setDialog("");
      if (completed) await loadLibrary({ signal });
    } catch {
      if (!signal.aborted) setUploadDialogError(t("libraryRoute.uploadFailed"));
    } finally {
      if (!signal.aborted) {
        uploadRequest.current = null;
        setUploading(false);
      }
    }
  }

  async function createFolder() {
    if (!dialogTitle.trim() || working) return;
    setWorking(true);
    setError("");
    try {
      await api("/api/library/folders", jsonOptions("POST", { displayName: dialogTitle, parentFolderId: folderId }));
      setDialog("");
      await loadLibrary();
    } catch {
      setError(t("libraryRoute.unableToCreateFolder"));
    } finally {
      setWorking(false);
    }
  }

  function createNote(noteDraft = { name: "Untitled", markdown: "" }) {
    setNewMenuOpen(false);
    setTemplatesOpen(false);
    navigate(`${base}/library/new?${new URLSearchParams({ draft: crypto.randomUUID().replaceAll("-", ""), ...(folderId ? { folder: folderId } : {}) })}`, {
      state: { noteDraft },
    });
  }

  async function loadMoveDirectory(nextFolderId = "") {
    setMoveLoading(true);
    setError("");
    try {
      const suffix = nextFolderId ? `?parentFolderId=${encodeURIComponent(nextFolderId)}` : "";
      const result = await api(`/api/library${suffix}`);
      setMoveFolderId(nextFolderId);
      setMoveObjects(result.objects);
    } catch {
      setError(t("libraryRoute.unableToLoadDestinationFolder"));
    } finally {
      setMoveLoading(false);
    }
  }

  async function openMoveDialog() {
    if (!selectedItems.length || working) return;
    setError("");
    setCreatingMoveFolder(false);
    setMoveFolderName("");
    setDialog("move");
    await loadMoveDirectory("");
  }

  async function moveSelected() {
    if (!selectedItems.length || working) return;
    setWorking(true);
    setError("");
    try {
      await Promise.all(selectedItems.map((item) => api(`/api/library/${item.id}`, jsonOptions("PATCH", { parentFolderId: moveFolderId || null }))));
      setDialog("");
      await loadLibrary();
    } catch {
      setError(t("libraryRoute.unableToMove"));
    } finally {
      setWorking(false);
    }
  }

  async function createMoveFolder() {
    if (!moveFolderName.trim() || working) return;
    setWorking(true);
    setError("");
    try {
      await api("/api/library/folders", jsonOptions("POST", { displayName: moveFolderName, parentFolderId: moveFolderId }));
      setMoveFolderName("");
      setCreatingMoveFolder(false);
      await loadMoveDirectory(moveFolderId);
    } catch {
      setError(t("libraryRoute.unableToCreateFolder"));
    } finally {
      setWorking(false);
    }
  }

  async function deleteSelected() {
    if (!selectedItems.length || working) return;
    setWorking(true);
    try {
      const results = await Promise.allSettled(selectedItems.map((item) => api(`/api/library/${item.id}`, { method: "DELETE" })));
      const failures = results.filter((result) => result.status === "rejected");
      await loadLibrary();
      if (failures.length) {
        const nonEmpty = failures.some((result) => result.reason?.message === "library_folder_not_empty");
        setError(nonEmpty
          ? t("libraryRoute.valueItemsMovedToTrashValueNonEmptyFolders", { value1: results.length - failures.length, value2: failures.length })
          : t("libraryRoute.valueItemsMovedToTrashValueFailedPleaseTry", { value1: results.length - failures.length, value2: failures.length }));
      }
    } finally {
      setWorking(false);
    }
  }

  async function createChat() {
    setDialog("");
    if (!selectedItems.length || selectedItems.some(isFolder) || !workspace || working) return;
    setWorking(true);
    const scope = operationScopeRef.current;
    const isCurrent = () => scope.active && operationScopeRef.current === scope;
    const operationId = operations.pending()?.operationId;
    let targetUnavailable = false;
    try {
      let accepted;
      try {
        accepted = await operations.submit(`/api/workspaces/${workspace.id}/sessions`, {}, [], selectedItems.map((item) => item.id).sort());
      } catch (requestError) {
        targetUnavailable = requestError instanceof ApiError
          && requestError.status === 410
          && requestError.message === "operation_resource_unavailable";
        if (isCurrent() && targetUnavailable && operationId) operations.complete(operationId);
        throw requestError;
      }
      await finishCreatedChat(accepted, isCurrent);
    } catch (requestError) {
      if (!isCurrent()) return;
      if (targetUnavailable) {
        setError(t("operations.unavailable"));
        return;
      }
      setError(t(requestError?.message === "operation_pending_input_changed" ? "operations.changedInput" : "libraryRoute.unableToStartChat"));
    } finally {
      if (isCurrent()) setWorking(false);
    }
  }

  async function finishCreatedChat(accepted, isCurrent, linkAssets = true) {
    if (!isCurrent()) return;
    const pending = operations.pending();
    if (pending?.operationId !== accepted.operationId) throw new Error("operation_identity_changed");
    const { session } = await api(`/api/sessions/${encodeURIComponent(accepted.sessionId)}`);
    if (!isCurrent()) return;
    if (session?.id !== accepted.sessionId || session.workspaceId !== workspace.id) throw new Error("session_response_invalid");
    if (linkAssets) await Promise.all(pending.assetIds.map((assetId) => api(`/api/sessions/${accepted.sessionId}/assets`, jsonOptions("POST", {
      assetKind: "userLibraryObject", assetId,
    }))));
    if (!isCurrent()) return;
    operations.complete(accepted.operationId);
    navigate(`${base}/sessions/${encodeURIComponent(session.id)}`);
  }

  async function openPendingChat(linkAssets = true) {
    const scope = operationScopeRef.current;
    const isCurrent = () => scope.active && operationScopeRef.current === scope;
    const operationId = operations.pending()?.operationId;
    let targetUnavailable = false;
    setWorking(true);
    setError("");
    try {
      let accepted;
      try {
        accepted = await operations.recover();
      } catch (requestError) {
        targetUnavailable = requestError instanceof ApiError
          && requestError.status === 410
          && requestError.message === "operation_resource_unavailable";
        if (isCurrent() && targetUnavailable && operationId) operations.complete(operationId);
        throw requestError;
      }
      if (accepted) await finishCreatedChat(accepted, isCurrent, linkAssets);
    } catch {
      if (isCurrent()) setError(t(targetUnavailable ? "operations.unavailable" : "operations.acceptedReadFailed"));
    }
    finally { if (isCurrent()) setWorking(false); }
  }

  function startChat() {
    void createChat();
  }

  const visibleObjects = useMemo(() => {
    return objects.filter((item) => {
      if (filter === "images" && !isImage(item)) return false;
      if (filter === "files" && (isImage(item) || isFolder(item))) return false;
      return true;
    });
  }, [filter, objects]);
  const visibleObjectIds = visibleObjects.map((item) => item.id);
  const allVisibleSelected = visibleObjectIds.length > 0 && visibleObjectIds.every((itemId) => selectedIds.includes(itemId));
  const selectionContainsFolder = selectedItems.some(isFolder);

  function toggleSelection(itemId) {
    setSelectedIds((current) => current.includes(itemId) ? current.filter((currentId) => currentId !== itemId) : [...current, itemId]);
  }

  function closeSourceForm() {
    setSourceFormWorkspaceId(null);
  }

  function toggleAllVisible() {
    setSelectedIds((current) => allVisibleSelected
      ? current.filter((itemId) => !visibleObjectIds.includes(itemId))
      : [...new Set([...current, ...visibleObjectIds])]);
  }

  function downloadSelected() {
    selectedItems.forEach((item) => {
      const link = document.createElement("a");
      link.href = apiUrl(`/api/library/${item.id}/download`);
      link.download = item.displayName;
      document.body.append(link);
      link.click();
      link.remove();
    });
  }

  const content = (
    <>
      <div className="libraryWorkspace spaceWorkspace">
        <section className="libraryMain shEmbeddedLibrary catalogPage" aria-label={t("libraryObjectRoute.library")}>
          <header className="libraryHeader catalogHeader">
            {showingDetail ? <div className="spaceBreadcrumbTarget" ref={setBreadcrumbTarget} /> : <LibraryBreadcrumb
              parents={!showingSources && folderPath.length ? [{ label: t("libraryObjectRoute.library"), to: materialsUrl }, ...folderPath.slice(0, -1).map(folder => ({ label: folder.displayName, to: libraryUrl(folder.id) }))] : []}
              current={showingSources ? t("libraryObjectRoute.library") : folderPath.at(-1)?.displayName || t("libraryObjectRoute.library")}
            />}
            <div className="libraryHeaderActions">
              {showingSources ? (
                showingSourceDirectory ? canCreateSource && (
                  <button className="workspacePagePrimaryButton" type="button"
                    onClick={() => setSourceFormWorkspaceId(workspace.id)}>{t("space.sourceNew")}</button>
                ) : <div className="spaceSourceActions" ref={setSourceActionsTarget} />
              ) :
              <Menu.Root open={newMenuOpen} onOpenChange={setNewMenuOpen}>
                <Menu.Trigger className="workspacePagePrimaryButton">{t("libraryRoute.new")}<ChevronDown aria-hidden="true" /></Menu.Trigger>
                <Menu.Portal><Menu.Positioner className="catalogMenuPositioner" side="bottom" align="end" sideOffset={6}><Menu.Popup className="catalogMenu libraryCreateMenu">
                  <Menu.Item className="catalogMenuItem" disabled={uploading} onClick={openUploadDialog}><Upload aria-hidden="true" />{t("libraryRoute.uploadFiles")}</Menu.Item>
                  <Menu.Item className="catalogMenuItem" onClick={() => { setNewMenuOpen(false); setDialogTitle(""); setError(""); setDialog("folder"); }}><Folder aria-hidden="true" />{t("libraryRoute.folder")}</Menu.Item>
                  <Menu.Item className="catalogMenuItem" onClick={() => createNote()}><FileText aria-hidden="true" />{t("libraryRoute.note")}</Menu.Item>
                  <Menu.Item className="catalogMenuItem" onClick={() => { setNewMenuOpen(false); setTemplatesOpen(true); }}><BookOpen aria-hidden="true" />{t("shellSidebar.templates")}</Menu.Item>
                </Menu.Popup></Menu.Positioner></Menu.Portal>
              </Menu.Root>}
            </div>
          </header>
          <nav className="catalogTabs spaceCatalogTabs" aria-label={t("space.navigation")}>
            <Link to={materialsUrl} aria-current={showingSources ? undefined : "page"}>{t("space.materials")}</Link>
            <Link to={sourcesUrl} aria-current={showingSources ? "page" : undefined}>{t("space.sources")}</Link>
          </nav>

          <div className="libraryContent">
            {showingSources ? <SpaceSources key={workspace.id} workspace={workspace} catalogUrl={sourcesUrl} canCreate={canCreateSource} breadcrumbTarget={breadcrumbTarget}
              actionsTarget={sourceActionsTarget} showCreateForm={showSourceForm} onCancelCreate={closeSourceForm} /> : (
              <div className={`catalogWorkspace spaceContents${libraryObjectId ? " hasDetail" : ""}`}>
                <div className="catalogDirectory" hidden={Boolean(libraryObjectId)}>
                  <div className="libraryCatalogTools">
                    <div className="librarySelectionBar" inert={!selectedItems.length} aria-label={t("libraryRoute.selectedFileActions")}>
                      <span className="librarySelectionCount">
                        <span aria-hidden="true">{t("library.selected", { count: Math.max(1, objects.length) })}</span>
                        <span>{t("library.selected", { count: selectedItems.length })}</span>
                      </span>
                      <button className="primary" type="button" disabled={selectionContainsFolder || working} onClick={startChat}><MessageSquarePlus aria-hidden="true" />{t("libraryRoute.startChat")}</button>
                      <button type="button" disabled={selectionContainsFolder || working} onClick={downloadSelected}><Download aria-hidden="true" />{t("workspaceContextPanel.download")}</button>
                      <button type="button" disabled={working} onClick={openMoveDialog}><FolderInput aria-hidden="true" />{t("libraryRoute.move")}</button>
                      <button className="danger" type="button" disabled={working} onClick={() => void deleteSelected()}><Trash2 aria-hidden="true" />{t("agentRoute.moveToTrash")}</button>
                    </div>
                    <div className="libraryBrowseTools" inert={selectedItems.length > 0}>
                      <div className="libraryFilters" role="tablist" aria-label={t("libraryRoute.materialType")}>
                        {[["all", t("libraryRoute.all")], ["images", t("attachmentCard.image")], ["files", t("libraryRoute.files")]].map(([value, label]) => <button className={filter === value ? "active" : ""} type="button" key={value} role="tab" aria-selected={filter === value} onClick={() => setFilter(value)}>{label}</button>)}
                      </div>
                      {filter !== "all" && !visibleObjects.length && !loading && !loadError ? <small role="status">{t("common.resultCount", { count: visibleObjects.length })}</small> : null}
                    </div>
                  </div>

                  {error && !dialog ? <p className="libraryOperationResult error" role="alert">{error} <button className="pluginEnableButton" type="button" disabled={working} onClick={() => operations.pending() ? void openPendingChat() : void loadLibrary()}>{t("libraryObjectRoute.retry")}</button></p> : null}
                  {loadError ? <div className="settingsPanel libraryEmptyState" role="alert">{t("libraryRoute.unableToLoadLibrary")}<button className="pluginEnableButton" type="button" onClick={() => void loadLibrary()}>{t("libraryObjectRoute.retry")}</button></div> : <>
                    <div className={`settingsPanel settingsListPanel libraryList ${selectedItems.length ? "hasSelection" : ""}`} role="table" aria-busy={loading} aria-label={t("libraryRoute.personalLibraryFiles")}>
                      <div className="libraryListHeader" role="row">
                        <button className="librarySelect librarySelectAll" type="button" role="checkbox" aria-checked={allVisibleSelected} aria-label={allVisibleSelected ? t("libraryRoute.deselectAll") : t("libraryRoute.selectAllListedItems")} onClick={toggleAllVisible}>{allVisibleSelected ? <Minus aria-hidden="true" /> : null}</button>
                        <span role="columnheader">{t("libraryRoute.name")}</span><span role="columnheader">{t("libraryRoute.modified")}</span><span role="columnheader">{t("libraryRoute.size")}</span>
                      </div>
                      {loading && !objects.length ? <div className="libraryEmptyState" role="status" aria-live="polite"><LoaderCircle className="statusIcon" aria-hidden="true" />{t("libraryRoute.loadingLibrary")}</div> : visibleObjects.map((item) => {
                        const ItemIcon = isFolder(item) ? Folder : isImage(item) ? ImageIcon : FileText;
                        const itemStatus = statusLabel(item);
                        return <div className={`libraryRow ${selectedIds.includes(item.id) || libraryObjectId === item.id ? "selected" : ""}`} role="row" key={item.id}>
                          <label className="librarySelect"><input type="checkbox" checked={selectedIds.includes(item.id)} onChange={() => toggleSelection(item.id)} /><span className="srOnly">{t("libraryRoute.select")}{" "}{item.displayName}</span></label>
                          <span role="cell"><Link className="libraryName" to={isFolder(item) ? libraryUrl(item.id) : `${materialsUrl}/${encodeURIComponent(item.id)}?folder=${encodeURIComponent(folderId)}`}>
                            {isImage(item) && item.status === "ready" ? <img className="libraryThumbnail" src={apiUrl(`/api/library/${item.id}/preview`)} alt="" loading="lazy" /> : <ItemIcon aria-hidden="true" />}<span>{item.displayName}</span>{itemStatus && <small>{itemStatus}</small>}
                          </Link></span>
                          <span role="cell">{formatDate(item.updatedAt)}</span><span role="cell">{isFolder(item) ? "—" : formatBytes(item.sizeBytes)}</span>
                        </div>;
                      })}
                    </div>
                  </>}
                </div>
                {libraryObjectId ? <CatalogDetailView className="libraryFileView" hideTitle title={t("space.fileDetails")}><Outlet context={{ breadcrumbTarget, materialsUrl, folderPath }} /></CatalogDetailView> : null}
              </div>
            )}
          </div>
        </section>
      </div>
      {!showingSources && templatesOpen ? <LibraryTemplatesDialog onClose={() => setTemplatesOpen(false)} onCreateNote={createNote}
        onUpload={() => { setTemplatesOpen(false); openUploadDialog(); }} /> : null}

      {!showingSources && dialog && <div className="libraryDialogBackdrop" role="presentation" onMouseDown={closeDialog}>
        <section className={`libraryDialog ${dialog === "move" ? "libraryMoveDialog" : ""} ${dialog === "upload" ? "libraryUploadDialog" : ""}`} ref={dialogRef} role="dialog" aria-modal="true" aria-labelledby="library-dialog-title" tabIndex={-1} onMouseDown={(event) => event.stopPropagation()}>
          {dialog === "upload" && <>
            <header className="libraryUploadHeader"><div><h2 id="library-dialog-title">{t("libraryRoute.uploadFiles")}</h2><p>{t("library.destination", { destination: folderPath.length ? `“${folderPath.at(-1).displayName}”` : t("libraryRoute.myMaterials") })}</p></div>
              <span role="status">{uploadProgress ? `${uploadProgress.completed} / ${uploadProgress.total}` : `${uploadQueue.length}/${MAX_UPLOAD_SELECTION_FILES}`}</span>
            </header>
            <div
              className={`libraryUploadDropzone ${uploadDragActive ? "is-dragging" : ""}`}
              role="button"
              tabIndex={uploading ? -1 : 0}
              aria-disabled={uploading}
              onClick={() => !uploading && fileInputRef.current?.click()}
              onKeyDown={(event) => { if (!uploading && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); fileInputRef.current?.click(); } }}
              onDragEnter={(event) => { event.preventDefault(); if (!uploading) setUploadDragActive(true); }}
              onDragOver={(event) => { event.preventDefault(); if (!uploading) { event.dataTransfer.dropEffect = "copy"; setUploadDragActive(true); } }}
              onDragLeave={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setUploadDragActive(false); }}
              onDrop={(event) => { event.preventDefault(); setUploadDragActive(false); addUploadFiles(event.dataTransfer.files); }}
            >
              <span className="libraryUploadDropIcon"><Upload aria-hidden="true" /></span>
              <strong>{uploadDragActive ? t("libraryRoute.dropToAddToTheQueue") : t("libraryRoute.dragOneOrMoreFilesHere")}</strong>
              <p>{t("libraryRoute.orClickHereToChooseOneFileAtA")}</p>
            </div>
            <input ref={fileInputRef} className="srOnly" type="file" multiple aria-label={t("libraryRoute.chooseAFile")} disabled={uploading} onChange={selectUploadFile} />
            {uploadDialogError && <div className="libraryUploadError" role="alert">{uploadDialogError}</div>}
            {uploadQueue.length ? <UploadQueue files={uploadQueue} uploading={uploading} onRemove={removeUploadFile} /> : null}
            <div className="libraryDialogActions libraryUploadActions"><button type="button" disabled={uploading} onClick={closeUploadDialog}>{t("agentRunRow.cancel")}</button><button className="primary" type="button" disabled={uploading || !uploadQueue.length} aria-live="polite" onClick={uploadQueuedFiles}>{uploading ? <><LoaderCircle className="statusIcon" aria-hidden="true" />{t("libraryRoute.uploading")}</> : uploadProgress ? t("libraryObjectRoute.retry") : t("libraryRoute.uploadValueFiles", { value1: uploadQueue.length })}</button></div>
          </>}
          {dialog === "folder" && <><h2 id="library-dialog-title">{t("libraryRoute.newFolder")}</h2><input autoFocus value={dialogTitle} onChange={(event) => setDialogTitle(event.target.value)} placeholder={t("libraryRoute.folderName")} />{error ? <p className="error" role="alert">{error}</p> : null}<div className="libraryDialogActions"><button type="button" onClick={closeDialog}>{t("agentRunRow.cancel")}</button><button className="primary" type="button" disabled={working || !dialogTitle.trim()} onClick={createFolder}>{t("libraryRoute.create")}</button></div></>}
          {dialog === "move" && <><header className="libraryMoveHeader"><h2 id="library-dialog-title">{t("libraryRoute.moveTo")}</h2><button type="button" onClick={() => setDialog("")} aria-label={t("libraryRoute.closeMoveDialog")}><X aria-hidden="true" /></button></header><button className="libraryMoveRoot" type="button" onClick={() => loadMoveDirectory("")}>{t("workspaceContextPanel.library")}</button>{error ? <p className="error" role="alert">{error}</p> : null}<div className="libraryMoveObjects">{moveLoading ? <div className="libraryEmptyState" role="status" aria-live="polite"><LoaderCircle className="statusIcon" aria-hidden="true" />{t("libraryRoute.loadingFolders")}</div> : moveObjects.map((item) => { const ItemIcon = isFolder(item) ? Folder : isImage(item) ? ImageIcon : FileText; const disabled = !isFolder(item) || selectedIds.includes(item.id); return isFolder(item) ? <button className="libraryMoveObject folder" type="button" key={item.id} disabled={disabled} onClick={() => loadMoveDirectory(item.id)}><ItemIcon aria-hidden="true" /><span>{item.displayName}</span></button> : <div className="libraryMoveObject file" key={item.id}><ItemIcon aria-hidden="true" /><span>{item.displayName}</span></div>; })}</div><footer className="libraryMoveActions">{creatingMoveFolder ? <form className="libraryMoveCreate" onSubmit={(event) => { event.preventDefault(); createMoveFolder(); }}><input autoFocus value={moveFolderName} onChange={(event) => setMoveFolderName(event.target.value)} placeholder={t("libraryRoute.newFolderName")} /><button className="primary" type="submit" disabled={working || !moveFolderName.trim()}>{t("libraryRoute.create")}</button></form> : <button type="button" disabled={working} onClick={() => { setError(""); setCreatingMoveFolder(true); }}>{t("libraryRoute.newFolder")}</button>}<span /><button type="button" onClick={closeDialog}>{t("agentRunRow.cancel")}</button><button className="primary" type="button" disabled={working || moveLoading} onClick={moveSelected}>{t("libraryRoute.moveHere")}</button></footer></>}
        </section>
      </div>}
    </>
  );
  return embedded ? content : <ShellPage>{content}</ShellPage>;
}

export default function LibraryPage({ embedded = false } = {}) {
  return <LibraryPageContent embedded={embedded} />;
}
