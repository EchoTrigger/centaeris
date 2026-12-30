import { ChevronDown, LoaderCircle, RotateCcw, Search, Trash2, X } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiJson, jsonOptions } from "../api";
import { memberLabel } from "../memberLabel";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { useTranslation } from "../i18n";

const emptyFilters = { deletedBy: [], locations: [] };
const itemKey = item => item.kind === "sourceObject"
  ? `sourceObject/${item.sourceId}/${item.id}/${item.deletionGeneration}`
  : `${item.kind}/${item.id}/${item.deletedAt}`;
const canPurge = item => item.kind !== "sourceObject" || item.canPurge === true;

function trashReference({ kind, id, sourceId, deletionGeneration, deletedAt }) {
  return kind === "sourceObject" ? { kind, id, sourceId, deletionGeneration } : { kind, id, deletedAt };
}

function readFailures(receipt, batch) {
  if (!Array.isArray(receipt?.succeeded) || !Array.isArray(receipt?.failed)) throw new Error("trash_receipt_invalid");
  const indexes = [...receipt.succeeded, ...receipt.failed.map(entry => entry.index)];
  if (indexes.length !== batch.length || new Set(indexes).size !== batch.length ||
      indexes.some(index => !Number.isSafeInteger(index) || index < 0 || index >= batch.length) ||
      receipt.failed.some(entry => typeof entry.error !== "string" || !entry.error)) throw new Error("trash_receipt_invalid");
  return receipt.failed.map(({ index, error }) => [itemKey(batch[index]), error]);
}

function validTrashItem(item) {
  if (!item || typeof item.id !== "string" || !item.id) return false;
  if (item.kind === "source" || item.kind === "library") return typeof item.deletedAt === "string" && Boolean(item.deletedAt);
  return item.kind === "sourceObject" && typeof item.sourceId === "string" && item.sourceId
    && typeof item.sourceName === "string" && Number.isSafeInteger(item.deletionGeneration) && item.deletionGeneration > 0;
}

function useTrashFeed(path) {
  const [items, setItems] = useState([]);
  const [hasMore, setHasMore] = useState(false);
  const [status, setStatus] = useState("loading");
  const [filterOptions, setFilterOptions] = useState(emptyFilters);
  const scopeRef = useRef(null);

  const load = useCallback(async (scope, cursor = null, all = false) => {
    if (!scope || (cursor && (scope.request || cursor !== scope.cursor))) return;
    scope.request?.controller.abort();
    const controller = new AbortController();
    const request = { controller, removed: new Set() };
    scope.request = request;
    if (!cursor) setHasMore(false);
    setStatus("loading");
    try {
      const separator = scope.path.includes("?") ? "&" : "?";
      const rows = new Map();
      const seen = new Set();
      let next = cursor;
      do {
        if (seen.has(next)) throw new Error("trash_cursor_repeated");
        seen.add(next);
        const result = await apiJson(`${scope.path}${next ? `${separator}cursor=${encodeURIComponent(next)}` : ""}`, { signal: controller.signal });
        if (controller.signal.aborted) return;
        if (!Array.isArray(result.items) || !result.items.every(validTrashItem) || typeof result.hasMore !== "boolean" || result.hasMore !== Boolean(result.nextCursor)) throw new Error("trash_page_invalid");
        for (const item of result.items) rows.set(itemKey(item), item);
        if (result.filterOptions) setFilterOptions(result.filterOptions);
        next = result.nextCursor;
      } while (all && next);
      const page = [...rows.values()].filter(item => !request.removed.has(itemKey(item)));
      setItems(current => cursor ? [...current, ...page] : page);
      scope.cursor = next;
      setHasMore(Boolean(next));
      setStatus("loaded");
      return page;
    } catch {
      if (!controller.signal.aborted) {
        scope.cursor = null;
        setHasMore(false);
        setStatus("error");
        if (all) throw new Error("trash_load_failed");
      }
    } finally {
      if (!controller.signal.aborted) scope.request = null;
    }
  }, []);

  useEffect(() => {
    const scope = { path, cursor: null, request: null };
    scopeRef.current = scope;
    setItems([]);
    void load(scope);
    return () => {
      scopeRef.current = null;
      scope.request?.controller.abort();
    };
  }, [load, path]);

  const loadMore = useCallback(() => {
    const scope = scopeRef.current;
    if (scope?.cursor) void load(scope, scope.cursor);
  }, [load]);

  return {
    items, status, hasMore, filterOptions, loadMore,
    all: () => status === "loaded" && !hasMore ? items : load(scopeRef.current, null, true),
    remove: (keys) => {
      for (const key of keys) scopeRef.current?.request?.removed.add(key);
      setItems(current => current.filter(item => !keys.has(itemKey(item))));
    },
    reload: () => {
      setItems([]);
      setFilterOptions(emptyFilters);
      return load(scopeRef.current);
    },
  };
}

function LazySentinel({ hasMore, status, loadMore }) {
  const { t } = useTranslation();
  const ref = useRef(null);
  useEffect(() => {
    if (!ref.current || !hasMore || status !== "loaded") return undefined;
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) loadMore();
    }, { rootMargin: "120px" });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [hasMore, status, loadMore]);
  if (!hasMore) return null;
  return <div className="shTrashSentinel" ref={ref}>{status === "loading" ? <LoaderCircle className="statusIcon" aria-label={t("trashPopover.loading")} /> : null}</div>;
}

function RemainingDays({ expiresAt, deletedAt }) {
  const { t } = useTranslation();
  const expires = expiresAt ? Date.parse(expiresAt) : Date.parse(deletedAt) + 30 * 86400000;
  if (!Number.isFinite(expires)) return <span>{t("trashPopover.deletionTimeUnknown")}</span>;
  const days = Math.max(1, Math.ceil((expires - Date.now()) / 86400000));
  return <span>{t("trash.days", { count: days })}</span>;
}

function TrashItemRow({ item, busy, error, onRestore, onPurge, selecting, checked, onToggle }) {
  const { t } = useTranslation();
  const sharedFile = item.kind === "sourceObject";
  return <div className="shTrashRow" data-selected={checked}>
    <label className="librarySelect"><input type="checkbox" checked={checked} disabled={busy} onChange={onToggle} />
      <span className="srOnly">{t("libraryRoute.select")} {item.title}</span></label>
    <div className="shTrashOpenRow"><span><strong title={sharedFile ? item.title : undefined}>{item.title}</strong><small>
      {sharedFile ? <bdi style={{ overflowWrap: "anywhere" }}>{item.sourceName}</bdi> : item.kind === "source" ? t("space.sources")
        : <>{item.location?.label || t("trashPopover.originalLocationUnknown")} · {item.deletedBy ? memberLabel(item.deletedBy) : t("trashPopover.deletedByUnknownUser")}</>}
      {" · "}<RemainingDays expiresAt={item.expiresAt} deletedAt={item.deletedAt} />
    </small>{error ? <small role="alert">{error}</small> : null}</span></div>
    {!selecting && <span className="shTrashActions">
      <button type="button" disabled={busy} aria-label={t("trashPopover.restoreValue", { value1: item.title })} title={t("trashPopover.restore")} onClick={() => onRestore(item)}><RotateCcw aria-hidden="true" /></button>
      {canPurge(item) && <button type="button" className="isPermanentDelete" disabled={busy} aria-label={t("trashPopover.permanentlyDeleteValue", { value1: item.title })} title={t("trashSessionRoute.deletePermanently")} onClick={() => onPurge(item)}><Trash2 aria-hidden="true" /></button>}
    </span>}
  </div>;
}

export function RecentlyDeleted({ workspace, returnTo, Layout }) {
  const { t } = useTranslation();
  const [searchDraft, setSearchDraft] = useState("");
  const [search, setSearch] = useState("");
  const [location, setLocation] = useState("");
  const [deletedByUserId, setDeletedByUserId] = useState("");
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState(null);
  const [purgeTarget, setPurgeTarget] = useState(null);
  const [selection, setSelection] = useState(new Set());
  const [purgeItems, setPurgeItems] = useState(null);
  const [batchBusy, setBatchBusy] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [conflicts, setConflicts] = useState(new Set());
  const batchRequest = useRef(null);
  const workspaceApi = `/api/workspaces/${encodeURIComponent(workspace.id)}`;
  const params = new URLSearchParams();
  if (search) params.set("query", search);
  if (location) {
    const [locationKind, locationId] = location.split("|");
    params.set("locationKind", locationKind);
    if (locationId) params.set("locationId", locationId);
  }
  if (deletedByUserId) params.set("deletedByUserId", deletedByUserId);
  const trash = useTrashFeed(`${workspaceApi}/trash${params.size ? `?${params}` : ""}`);
  const selected = trash.items.filter(item => selection.has(itemKey(item)));
  const selecting = selected.length > 0;
  const allSelected = selecting && !trash.hasMore && trash.status === "loaded" && selected.length === trash.items.length;
  const disabled = busy || batchBusy || searchDraft.trim() !== search;

  useEffect(() => () => batchRequest.current?.abort(), []);

  function select(keys) {
    setSelection(keys);
    setFeedback("");
    setConflicts(new Set());
    setActionError(null);
  }

  function toggle(item) {
    const next = new Set(selection);
    const key = itemKey(item);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    select(next);
  }

  async function collectAll(purge) {
    if (disabled) return;
    setBatchBusy(true);
    setFeedback("");
    try {
      const items = await trash.all();
      if (!items) return;
      if (purge) {
        const eligible = items.filter(canPurge);
        if (eligible.length) setPurgeItems(eligible);
        else setFeedback(t("trash.noPurge"));
      } else {
        select(new Set(items.map(itemKey)));
      }
    } catch {
      setFeedback(t("trash.loadAllFailed"));
    } finally {
      setBatchBusy(false);
    }
  }

  async function applyBatch(items, purge) {
    if (disabled || !items.length || (purge && !items.every(canPurge))) return;
    const controller = new AbortController();
    batchRequest.current = controller;
    setBatchBusy(true);
    setFeedback("");
    setActionError(null);
    const remaining = new Set(items.map(itemKey));
    const failed = new Map();
    // Restoring a file verifies its original bytes before taking the write lock.
    const size = purge ? 1000 : 20;
    let reload = false;
    try {
      for (let offset = 0; offset < items.length; offset += size) {
        const batch = items.slice(offset, offset + size);
        const result = await apiJson(`${workspaceApi}/trash/${purge ? "purge" : "restore"}`, {
          ...jsonOptions("POST", { items: batch.map(trashReference) }), signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        for (const [key, error] of readFailures(result, batch)) {
          failed.set(key, error);
          if (/_not_found$|_not_deleted$|_expired$|_forbidden$|_changed$|_purged$|^source_deleted$/.test(error)) reload = true;
        }
        const done = new Set(result.succeeded.map(index => itemKey(batch[index])));
        trash.remove(done);
        for (const key of done) remaining.delete(key);
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && [403, 404, 410].includes(error.status)) reload = true;
    } finally {
      if (!controller.signal.aborted) {
        if (reload) await trash.reload();
        setPurgeItems(null);
        setSelection(remaining);
        setConflicts(new Set([...failed].filter(([, error]) => error === "source_import_path_conflict").map(([key]) => key)));
        if (remaining.size) setFeedback(t("trash.batchFailed", { count: remaining.size }));
        setBatchBusy(false);
        batchRequest.current = null;
      }
    }
  }

  useEffect(() => {
    const timer = window.setTimeout(() => setSearch(searchDraft.trim()), 180);
    return () => window.clearTimeout(timer);
  }, [searchDraft]);

  async function mutate(item, purge = false) {
    if (!item || busy) return;
    const id = encodeURIComponent(item.id);
    const key = itemKey(item);
    const isSource = item.kind === "source";
    const sharedFile = item.kind === "sourceObject";
    if (sharedFile && purge) return;
    const endpoint = sharedFile ? `${workspaceApi}/sources/${encodeURIComponent(item.sourceId)}/objects/${id}`
      : isSource ? `${workspaceApi}/sources/${id}` : `/api/library/${id}`;
    setBusy(true);
    setActionError(null);
    try {
      const options = sharedFile ? jsonOptions("POST", { deletionGeneration: item.deletionGeneration }) : { method: purge ? "DELETE" : "POST" };
      const result = await apiJson(`${endpoint}/${purge ? "trash" : "restore"}`, options);
      if (sharedFile && result?.ok !== true) throw new Error("source_object_restore_receipt_invalid");
      if (isSource && (purge ? result?.ok !== true : result?.source?.id !== item.id || result.source.workspaceId !== workspace.id)) {
        throw new Error("shared_library_trash_receipt_invalid");
      }
      trash.remove(new Set([key]));
      if (purge) setPurgeTarget(null);
    } catch (requestError) {
      const unavailable = requestError instanceof ApiError && (
        [404, 410].includes(requestError.status) || requestError.message.endsWith("_not_deleted") ||
        (isSource && requestError.message === "source_not_restorable") ||
        (sharedFile && requestError.message === "source_object_changed") ||
        (sharedFile && requestError.status === 403 && requestError.message !== "csrf_failed")
      );
      if (unavailable) {
        trash.remove(new Set([key]));
        if (purge) setPurgeTarget(null);
        await trash.reload();
      } else if (sharedFile && requestError instanceof ApiError && requestError.status === 409 && requestError.message === "source_import_path_conflict") {
        setActionError({ key, message: t("trashPopover.restorePathConflict") });
      } else {
        setActionError({ key, message: t(purge ? "trashSessionRoute.unableToDeletePermanently" : "trashSessionRoute.unableToRestore") });
      }
    } finally {
      setBusy(false);
    }
  }

  const empty = trash.status === "loaded" && !trash.items.length && !trash.hasMore;
  const sourcePurge = purgeTarget?.kind === "source";
  const deleteAll = !selecting && (trash.items.some(canPurge) || trash.hasMore) &&
    <button type="button" className="shTrashDeleteAll isPermanentDelete" disabled={disabled} onClick={() => void collectAll(true)}>
      <Trash2 aria-hidden="true" />{t("archive.deleteAll")}
    </button>;
  return <Layout returnTo={returnTo} showDeleted action={deleteAll}>
    <section className="shTrashPage" aria-label={t("settingsRoute.recentlyDeleted")}>
    <div className="shTrashTools">
      <label className="shTrashSearch"><Search aria-hidden="true" /><input aria-label={t("trashPopover.searchTrash")} placeholder={t("trashPopover.searchInTrash")} maxLength={200} value={searchDraft} disabled={batchBusy}
        onChange={event => { select(new Set()); setSearchDraft(event.target.value); }} /></label>
      <div className="shTrashFilters">
        <div data-active={Boolean(location)}><span>{t("trashPopover.originalLocation")}</span><select aria-label={t("trashPopover.originalLocation")} value={location} disabled={batchBusy} onChange={event => { select(new Set()); setLocation(event.target.value); }}>
          <option value="">{t("libraryRoute.all")}</option>
          {trash.filterOptions.locations.filter(item => item.scope === "privateLibrary").map(item =>
            <option key={item.id || item.kind} value={item.kind + "|" + (item.id || "")}>{item.label}</option>)}
        </select><ChevronDown aria-hidden="true" /></div>
        <div data-active={Boolean(deletedByUserId)}><span>{t("trashPopover.deletedBy")}</span><select aria-label={t("trashPopover.deletedBy")} value={deletedByUserId} disabled={batchBusy} onChange={event => { select(new Set()); setDeletedByUserId(event.target.value); }}>
          <option value="">{t("libraryRoute.all")}</option>
          {trash.filterOptions.deletedBy.map(item => <option key={item.userId} value={item.userId}>{memberLabel(item)}</option>)}
        </select><ChevronDown aria-hidden="true" /></div>
        {empty && (search || location || deletedByUserId) ? <small role="status">{t("common.resultCount", { count: 0 })}</small> : null}
      </div>
    </div>
    <div className="shTrashPopoverBody">
      {feedback && <div className="shTrashFeedback" role="alert">{feedback}</div>}
      {trash.status === "loading" && !trash.items.length ? <div className="shTrashLoading" role="status"><LoaderCircle className="statusIcon" aria-hidden="true" />{t("trashPopover.loading2")}</div> : null}
      {trash.items.length > 0 || trash.hasMore ? <section className="shTrashSection"><div className="shTrashSectionBody">
        <div className="shTrashSelection librarySelectionBar">
          <label className="librarySelect"><input type="checkbox" checked={allSelected} disabled={disabled}
            ref={node => { if (node) node.indeterminate = selecting && !allSelected; }}
            aria-label={allSelected ? t("libraryRoute.deselectAll") : t("trash.selectAll")}
            onChange={() => allSelected ? select(new Set()) : void collectAll(false)} /></label>
          <span aria-live="polite">{selecting ? t("library.selected", { count: selected.length }) : t("libraryRoute.name")}</span>
          {batchBusy && <LoaderCircle className="statusIcon" aria-label={t("trashPopover.loading")} />}
          {selecting && <>
            <button type="button" disabled={disabled} onClick={() => void applyBatch(selected, false)}>
              <RotateCcw aria-hidden="true" /><span>{t("trashPopover.restore")}</span>
            </button>
            {selected.every(canPurge) && <button type="button" className="isPermanentDelete" disabled={disabled} onClick={() => setPurgeItems(selected)}>
              <Trash2 aria-hidden="true" /><span>{t("trashSessionRoute.deletePermanently")}</span>
            </button>}
            <button type="button" disabled={disabled} aria-label={t("libraryRoute.deselectAll")} onClick={() => select(new Set())}>
              <X aria-hidden="true" />
            </button>
          </>}
        </div>
        {trash.items.map(item => <TrashItemRow key={itemKey(item)} item={item} busy={disabled}
          selecting={selecting} checked={selection.has(itemKey(item))} onToggle={() => toggle(item)}
          error={conflicts.has(itemKey(item)) ? t("trashPopover.restorePathConflict") : !purgeTarget && actionError?.key === itemKey(item) ? actionError.message : ""} onRestore={mutate}
          onPurge={target => { setActionError(null); if (target.kind === "sourceObject") setPurgeItems([target]); else setPurgeTarget(target); }} />)}
        <LazySentinel hasMore={trash.hasMore} status={trash.status} loadMore={trash.loadMore} />
      </div></section> : null}
    </div>
    <footer>{t("trashPopover.itemsStayInTrashFor30DaysBeforeBeing")}</footer>
    <ConfirmDialog permanentDelete open={Boolean(purgeTarget)} popupClassName="settingsArchiveConfirm shTrashConfirm" busy={busy}
      title={sourcePurge ? t("space.trashPurgeTitle", { name: purgeTarget.title }) : t("trashPopover.deleteThisMaterial")}
      message={sourcePurge ? t("space.trashPurgeMessage") : undefined} error={actionError?.message}
      onCancel={() => setPurgeTarget(null)} onConfirm={() => void mutate(purgeTarget, true)} />
    <ConfirmDialog permanentDelete open={Boolean(purgeItems)} popupClassName="settingsArchiveConfirm shTrashConfirm" busy={batchBusy}
      title={t("trash.confirmPurge", { count: purgeItems?.length || 0 })}
      message={purgeItems?.some(item => item.kind === "source") ? t("trash.purgeLibraries") : undefined}
      onCancel={() => setPurgeItems(null)} onConfirm={() => void applyBatch(purgeItems, true)} />
    </section>
  </Layout>;
}
