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

function parseSourceIds(value: unknown): readonly string[] | null {
  return Array.isArray(value) && value.length <= MAX_CHAT_SOURCE_IDS
    && value.every(id => typeof id === "string" && id.length > 0)
    ? [...new Set<string>(value)].sort()
    : null;
}

export function createChatSourceSelection(userId: string, workspaceId: string) {
  const key = `centaeris:workspace-source-selection:v1:${JSON.stringify([userId, workspaceId])}`;
  function readSelection() {
    try { return parseSourceIds(JSON.parse(localStorage.getItem(key) || "null")); }
    catch { return null; }
  }
  let snapshot = readSelection();

  function writeSelection(ids: readonly string[]) {
    try { localStorage.setItem(key, JSON.stringify(ids)); }
    catch { /* Browser storage may be unavailable. */ }
    sourceChanges.dispatchEvent(new CustomEvent(key, { detail: ids }));
    snapshot = ids;
  }

  return {
    getSnapshot: () => snapshot ?? emptySourceIds,
    subscribe(listener: () => void) {
      function update(ids: readonly string[] | null) {
        if (ids === snapshot || (ids && snapshot && ids.length === snapshot.length
          && ids.every((id, index) => id === snapshot?.[index]))) return;
        snapshot = ids;
        listener();
      }
      const change = (event: Event) => update((event as CustomEvent<readonly string[]>).detail);
      const storageChange = (event: StorageEvent) => {
        if (event.key === key || event.key === null) {
          update(readSelection());
        }
      };
      sourceChanges.addEventListener(key, change);
      window.addEventListener("storage", storageChange);
      update(readSelection() ?? snapshot);
      return () => {
        sourceChanges.removeEventListener(key, change);
        window.removeEventListener("storage", storageChange);
      };
    },
    setSourceIds(ids: readonly string[]) {
      const next = parseSourceIds(ids);
      if (next) writeSelection(next);
    },
    migrateLegacy(scope: string) {
      if (snapshot !== null || readSelection() !== null) return;
      const legacy = parseSourceIds(read(storageKey(userId, workspaceId, "sourceIds", scope)));
      if (legacy) writeSelection(legacy);
    },
  };
}

// Drafts are scoped to one browser tab, user, workspace and composer. No transcript is stored.
export function createChatDraft(userId: string, workspaceId: string, scope: string) {
  const key = storageKey(userId, workspaceId, "draft", scope);
  const saved = read(key);
  let value = typeof saved === "string" ? saved : "";
  const listeners = new Set<() => void>();
  return {
    getSnapshot: () => value,
    subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
    setDraft(next: string | ((previous: string) => string)) {
      value = typeof next === "function" ? next(value) : next;
      write(key, value);
      listeners.forEach(listener => listener());
    },
  };
}

export function readSentAttachmentRefs(userId: string, workspaceId: string, sessionId: string, agentRunId: string): string[] {
  const refs = read(storageKey(userId, workspaceId, "sent-attachments", JSON.stringify([sessionId, agentRunId])));
  return Array.isArray(refs) ? refs.filter((ref): ref is string => typeof ref === "string") : [];
}

export function rememberSentAttachmentRefs(userId: string, workspaceId: string, sessionId: string, agentRunId: string, refs: readonly string[]) {
  if (refs.length) write(storageKey(userId, workspaceId, "sent-attachments", JSON.stringify([sessionId, agentRunId])), refs);
}

export type QueuedMessage = Readonly<{
  id: string;
  text: string;
  attachmentRefs: readonly string[];
  sourceIds: readonly string[];
  modelId: string;
  thinkingMode: string;
  waitForRunId: string;
  state: "queued" | "paused" | "submitting" | "supplement";
  supplementRunId?: string;
  retryAt?: number;
  retries?: number;
}>;

function isQueuedMessage(value: unknown): value is QueuedMessage {
  if (!value || typeof value !== "object") return false;
  const message = value as QueuedMessage;
  const { id, text, attachmentRefs, sourceIds, modelId, thinkingMode, waitForRunId, state, supplementRunId, retryAt, retries } = message;
  return typeof id === "string" && /^queued-[0-9a-f-]{36}$/.test(id)
    && typeof text === "string" && Boolean(text.trim() || attachmentRefs?.length) && typeof modelId === "string" && Boolean(modelId)
    && typeof thinkingMode === "string" && typeof waitForRunId === "string"
    && ["queued", "paused", "submitting", "supplement"].includes(state)
    && (state === "supplement" ? typeof supplementRunId === "string" && Boolean(supplementRunId) : supplementRunId === undefined)
    && [attachmentRefs, sourceIds].every(ids => Array.isArray(ids) && ids.every(ref => typeof ref === "string" && Boolean(ref)))
    && (retryAt === undefined || Number.isSafeInteger(retryAt)) && (retries === undefined || Number.isSafeInteger(retries));
}

export function createChatQueue(userId: string, workspaceId: string, sessionId: string) {
  const key = storageKey(userId, workspaceId, "queue", sessionId);
  const saved = sessionId ? read(key) : null;
  let snapshot: readonly QueuedMessage[] = Array.isArray(saved) ? saved.filter(isQueuedMessage) : [];
  const listeners = new Set<() => void>();
  return {
    getSnapshot: () => snapshot,
    subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
    update(update: (messages: readonly QueuedMessage[]) => readonly QueuedMessage[]) {
      const next = update(snapshot);
      if (next === snapshot) return;
      snapshot = next;
      if (sessionId) write(key, next.length ? next : "");
      for (const listener of listeners) listener();
    },
  };
}

export function clearBrowserChatState() {
  try {
    const keys = Object.keys(sessionStorage).filter(key => key.startsWith(prefix));
    for (const key of keys) sessionStorage.removeItem(key);
  } catch { /* Storage may be unavailable during logout. */ }
}
