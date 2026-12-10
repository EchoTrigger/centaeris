import { ChevronDown, LoaderCircle, RotateCcw, Search, Trash2 } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiJson } from "../api";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { useTranslation } from "../i18n";

const emptyFilters = { deletedBy: [], locations: [] };
const itemKey = item => `${item.kind}/${item.id}`;

function useTrashFeed(path) {
  const [items, setItems] = useState([]);
  const [hasMore, setHasMore] = useState(false);
  const [status, setStatus] = useState("loading");
  const [filterOptions, setFilterOptions] = useState(emptyFilters);
  const scopeRef = useRef(null);

  const load = useCallback(async (scope, cursor = null) => {
    if (!scope || (cursor && (scope.request || cursor !== scope.cursor))) return;
    scope.request?.controller.abort();
    const controller = new AbortController();
    const request = { controller, removed: new Set() };
    scope.request = request;
    if (!cursor) setHasMore(false);
    setStatus("loading");
    try {
      const separator = scope.path.includes("?") ? "&" : "?";
      const result = await apiJson(`${scope.path}${cursor ? `${separator}cursor=${encodeURIComponent(cursor)}` : ""}`, { signal: controller.signal });
      if (controller.signal.aborted) return;
      if (!Array.isArray(result.items) || typeof result.hasMore !== "boolean" || result.hasMore !== Boolean(result.nextCursor)) throw new Error("trash_page_invalid");
      const page = result.items.filter(item => !request.removed.has(itemKey(item)));
      setItems(current => cursor ? [...current, ...page] : page);
      if (result.filterOptions) setFilterOptions(result.filterOptions);
      scope.cursor = result.nextCursor;
      setHasMore(result.hasMore);
      setStatus("loaded");
    } catch {
      if (!controller.signal.aborted) {
        scope.cursor = null;
        setHasMore(false);
        setStatus("error");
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
    remove: (key) => {
      scopeRef.current?.request?.removed.add(key);
      setItems(current => current.filter(item => itemKey(item) !== key));
    },
    reload: () => load(scopeRef.current),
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

function TrashItemRow({ item, busy, error, onRestore, onPurge }) {
  const { t } = useTranslation();
  return <div className="shTrashRow">
    <div className="shTrashOpenRow"><span><strong>{item.title}</strong><small>
      {item.kind === "source" ? t("space.sources") : <>{item.location?.label || t("trashPopover.originalLocationUnknown")} · {item.deletedBy?.email || t("trashPopover.deletedByUnknownUser")}</>}
      {" · "}<RemainingDays expiresAt={item.expiresAt} deletedAt={item.deletedAt} />
    </small>{error ? <small className="error" role="alert">{error}</small> : null}</span></div>
    <span className="shTrashActions">
      <button type="button" disabled={busy} aria-label={t("trashPopover.restoreValue", { value1: item.title })} title={t("trashPopover.restore")} onClick={() => onRestore(item)}><RotateCcw aria-hidden="true" /></button>
      <button type="button" disabled={busy} aria-label={t("trashPopover.permanentlyDeleteValue", { value1: item.title })} title={t("trashSessionRoute.deletePermanently")} onClick={() => onPurge(item)}><Trash2 aria-hidden="true" /></button>
    </span>
  </div>;
}

export function RecentlyDeleted({ workspace }) {
  const { t } = useTranslation();
  const [searchDraft, setSearchDraft] = useState("");
  const [search, setSearch] = useState("");
  const [location, setLocation] = useState("");
  const [deletedByUserId, setDeletedByUserId] = useState("");
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState(null);
  const [purgeTarget, setPurgeTarget] = useState(null);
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

  useEffect(() => {
    const timer = window.setTimeout(() => setSearch(searchDraft.trim()), 180);
    return () => window.clearTimeout(timer);
  }, [searchDraft]);

  async function mutate(item, purge = false) {
    if (!item || busy) return;
    const id = encodeURIComponent(item.id);
    const key = itemKey(item);
    const isSource = item.kind === "source";
    const endpoint = isSource ? `${workspaceApi}/sources/${id}` : `/api/library/${id}`;
    setBusy(true);
    setActionError(null);
    try {
      const result = await apiJson(`${endpoint}/${purge ? "trash" : "restore"}`, { method: purge ? "DELETE" : "POST" });
      if (isSource && (purge ? result?.ok !== true : result?.source?.id !== item.id || result.source.workspaceId !== workspace.id)) {
        throw new Error("shared_library_trash_receipt_invalid");
      }
      trash.remove(key);
      if (purge) setPurgeTarget(null);
    } catch (requestError) {
      const unavailable = requestError instanceof ApiError && (
        [404, 410].includes(requestError.status) || requestError.message.endsWith("_not_deleted") ||
        (isSource && requestError.message === "source_not_restorable")
      );
      if (unavailable) {
        trash.remove(key);
        if (purge) setPurgeTarget(null);
        await trash.reload();
      } else {
        setActionError({ key, message: t(purge ? "trashSessionRoute.unableToDeletePermanently" : "trashSessionRoute.unableToRestore") });
      }
    } finally {
      setBusy(false);
    }
  }

  const empty = trash.status === "loaded" && !trash.items.length && !trash.hasMore;
  const sourcePurge = purgeTarget?.kind === "source";
  return <section className="shTrashPage" aria-label={t("settingsRoute.recentlyDeleted")}>
    <div className="shTrashTools">
      <label className="shTrashSearch"><Search aria-hidden="true" /><input aria-label={t("trashPopover.searchTrash")} placeholder={t("trashPopover.searchInTrash")} maxLength={200} value={searchDraft} onChange={event => setSearchDraft(event.target.value)} /></label>
      <div className="shTrashFilters">
        <label data-active={Boolean(location)}><span>{t("trashPopover.originalLocation")}</span><select aria-label={t("trashPopover.originalLocation")} value={location} onChange={event => setLocation(event.target.value)}>
          <option value="">{t("libraryRoute.all")}</option>
          {trash.filterOptions.locations.filter(item => item.scope === "privateLibrary").map(item =>
            <option key={item.id || item.kind} value={item.kind + "|" + (item.id || "")}>{item.label}</option>)}
        </select><ChevronDown aria-hidden="true" /></label>
        <label data-active={Boolean(deletedByUserId)}><span>{t("trashPopover.deletedBy")}</span><select aria-label={t("trashPopover.deletedBy")} value={deletedByUserId} onChange={event => setDeletedByUserId(event.target.value)}>
          <option value="">{t("libraryRoute.all")}</option>
          {trash.filterOptions.deletedBy.map(item => <option key={item.userId} value={item.userId}>{item.email}</option>)}
        </select><ChevronDown aria-hidden="true" /></label>
        {empty && (search || location || deletedByUserId) ? <small role="status">{t("common.resultCount", { count: 0 })}</small> : null}
      </div>
    </div>
    <div className="shTrashPopoverBody">
      {trash.status === "loading" && !trash.hasMore ? <div className="shTrashLoading" role="status"><LoaderCircle className="statusIcon" aria-hidden="true" />{t("trashPopover.loading2")}</div> : null}
      {trash.items.length > 0 || trash.hasMore ? <section className="shTrashSection"><div className="shTrashSectionBody">
        {trash.items.map(item => <TrashItemRow key={itemKey(item)} item={item} busy={busy}
          error={!purgeTarget && actionError?.key === itemKey(item) ? actionError.message : ""} onRestore={mutate}
          onPurge={target => { setActionError(null); setPurgeTarget(target); }} />)}
        <LazySentinel hasMore={trash.hasMore} status={trash.status} loadMore={trash.loadMore} />
      </div></section> : null}
    </div>
    <footer>{t("trashPopover.itemsStayInTrashFor30DaysBeforeBeing")}</footer>
    <ConfirmDialog open={Boolean(purgeTarget)} popupClassName="settingsArchiveConfirm" busy={busy}
      title={sourcePurge ? t("space.trashPurgeTitle", { name: purgeTarget.title }) : t("trashPopover.deleteThisMaterial")}
      message={sourcePurge ? t("space.trashPurgeMessage") : undefined} error={actionError?.message}
      onCancel={() => setPurgeTarget(null)} onConfirm={() => void mutate(purgeTarget, true)} />
  </section>;
}
