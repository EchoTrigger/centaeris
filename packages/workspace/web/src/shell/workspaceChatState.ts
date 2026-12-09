const prefix = "centaeris:workspace-chat:v1:";

export type ChatLayout = {
  dockedSessionIds: string[];
  activeSessionId: string | null;
  floating: boolean;
  lastCatalog: string;
};

const emptyLayout: ChatLayout = { dockedSessionIds: [], activeSessionId: null, floating: false, lastCatalog: "" };

function storageKey(userId: string, workspaceId: string, kind: string, scope = "") {
  return prefix + JSON.stringify([userId, workspaceId, kind, scope]);
}

function read(key: string): unknown {
  try { return JSON.parse(sessionStorage.getItem(key) || "null"); }
  catch { return null; }
}

function write(key: string, value: unknown) {
  try {
    if (value === "") sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, JSON.stringify(value));
  } catch { /* Browser state is optional when storage is disabled or full. */ }
}

export function readChatLayout(userId: string, workspaceId: string): ChatLayout {
  const value = read(storageKey(userId, workspaceId, "layout")) as ChatLayout | null;
  if (!value || Object.keys(value).sort().join("|") !== "activeSessionId|dockedSessionIds|floating|lastCatalog"
    || !Array.isArray(value.dockedSessionIds) || !value.dockedSessionIds.every(id => typeof id === "string" && id.length > 0)
    || !(value.activeSessionId === null || typeof value.activeSessionId === "string")
    || typeof value.floating !== "boolean" || typeof value.lastCatalog !== "string") return emptyLayout;
  return value;
}

export function writeChatLayout(userId: string, workspaceId: string, value: ChatLayout) {
  write(storageKey(userId, workspaceId, "layout"), value);
}

export const MAX_CHAT_SOURCE_IDS = 16;
const emptySourceIds: readonly string[] = Object.freeze([]);
const sourceChanges = new EventTarget();

type SourceDispatch = {
  operationId: string;
  attemptId: string;
  targetSessionId: string;
  scope: string;
  sourceIds: readonly string[];
  canConsume: boolean;
  ambiguous: boolean;
};
type SourceReceipt = { operationId: string; sessionId: string };

function readSourceIds(key: string): readonly string[] {
  const saved = read(key);
  return Array.isArray(saved) && saved.length <= MAX_CHAT_SOURCE_IDS
    && saved.every(id => typeof id === "string" && id.length > 0)
    ? [...new Set<string>(saved)].sort()
    : emptySourceIds;
}

function sameSourceIds(left: readonly string[], right: readonly string[]) {
  return left.length === right.length && left.every((id, index) => id === right[index]);
}

function writeSourceIds(key: string, ids: readonly string[]) {
  write(key, ids.length ? ids : "");
  sourceChanges.dispatchEvent(new CustomEvent(key, { detail: ids }));
}

function readSourceDispatch(key: string): SourceDispatch | null {
  const saved = read(key) as SourceDispatch | null;
  return saved && typeof saved.operationId === "string" && typeof saved.attemptId === "string"
    && typeof saved.scope === "string" && typeof saved.targetSessionId === "string"
    && typeof saved.canConsume === "boolean" && typeof saved.ambiguous === "boolean"
    && Array.isArray(saved.sourceIds) ? saved : null;
}

export function consumeAcceptedChatSources(userId: string, workspaceId: string, receipt: SourceReceipt, attemptId?: string) {
  const dispatchKey = storageKey(userId, workspaceId, "sourceDispatch");
  const dispatch = readSourceDispatch(dispatchKey);
  if (dispatch?.operationId !== receipt.operationId
    || (dispatch.targetSessionId !== "new" && dispatch.targetSessionId !== receipt.sessionId)
    || (attemptId === undefined ? dispatch.ambiguous : dispatch.attemptId !== attemptId)) return;
  write(dispatchKey, "");
  if (!dispatch.canConsume || !dispatch.sourceIds.length) return;
  const key = storageKey(userId, workspaceId, "sourceIds", dispatch.scope);
  if (sameSourceIds(readSourceIds(key), dispatch.sourceIds)) writeSourceIds(key, emptySourceIds);
}

// Drafts are scoped to one browser tab, user, workspace and composer. No transcript is stored.
export function createChatDraft(userId: string, workspaceId: string, scope: string) {
  const key = storageKey(userId, workspaceId, "draft", scope);
  const saved = read(key);
  let value = typeof saved === "string" ? saved : "";
  const listeners = new Set<() => void>();
  const sourceKey = storageKey(userId, workspaceId, "sourceIds", scope);
  const dispatchKey = storageKey(userId, workspaceId, "sourceDispatch");
  let sourceIds = readSourceIds(sourceKey);
  return {
    getSnapshot: () => value,
    subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
    getSourceSnapshot: () => sourceIds,
    subscribeSources(listener: () => void) {
      const change = (event: Event) => {
        sourceIds = (event as CustomEvent<readonly string[]>).detail;
        listener();
      };
      sourceChanges.addEventListener(sourceKey, change);
      const stored = readSourceIds(sourceKey);
      if (!sameSourceIds(stored, sourceIds)) sourceIds = stored;
      return () => sourceChanges.removeEventListener(sourceKey, change);
    },
    setSourceIds(next: readonly string[]) {
      const ids = [...new Set(next)].sort();
      if (ids.length > MAX_CHAT_SOURCE_IDS || sameSourceIds(ids, sourceIds)) return;
      const dispatch = readSourceDispatch(dispatchKey);
      if (dispatch?.scope === scope && dispatch.canConsume) {
        write(dispatchKey, { ...dispatch, canConsume: false });
      }
      sourceIds = ids;
      writeSourceIds(sourceKey, ids);
    },
    recordSourceDispatch(operationId: string, targetSessionId: string, submittedIds: readonly string[], inputChanged: boolean) {
      const prior = readSourceDispatch(dispatchKey);
      if (!submittedIds.length && prior?.operationId !== operationId) return;
      const attemptId = crypto.randomUUID();
      // A receipt lookup after a corrected retry can describe either dispatch.
      const ambiguous = prior?.operationId === operationId
        ? prior.ambiguous || !prior.canConsume || prior.scope !== scope || !sameSourceIds(prior.sourceIds, submittedIds)
        : inputChanged;
      write(dispatchKey, {
        operationId, attemptId, targetSessionId, scope, sourceIds: submittedIds, ambiguous,
        canConsume: sourceIds === submittedIds && sameSourceIds(readSourceIds(sourceKey), submittedIds),
      } satisfies SourceDispatch);
      return attemptId;
    },
    setDraft(next: string | ((previous: string) => string)) {
      value = typeof next === "function" ? next(value) : next;
      write(key, value);
      listeners.forEach(listener => listener());
    },
  };
}

export function clearBrowserChatState() {
  try {
    const keys = Object.keys(sessionStorage).filter(key => key.startsWith(prefix));
    for (const key of keys) sessionStorage.removeItem(key);
  } catch { /* Storage may be unavailable during logout. */ }
}
