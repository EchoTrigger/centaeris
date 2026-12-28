// @vitest-environment jsdom
import { chatPreferencesFixture } from "../fixtures/chatPreferences.mjs";
import { createHash, webcrypto } from "node:crypto";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import WorkspaceChatLayout from "../../src/routes/WorkspaceHomeRoute";
import type { SessionSummary } from "../../src/router";
import { AppPageContent } from "../../src/routes/AppRoute";
import { ApiError, configureApi } from "../../src/api";
import { TranscriptBlockRow, TranscriptFailureNotice } from "../../src/chat/TranscriptBlockContent";
import { useEnterStartsNewLine } from "../../src/preferences";
import { TranscriptSupplement } from "../../src/chat/TranscriptSupplement";
import { TranscriptQueuedMessage } from "../../src/chat/TranscriptQueuedMessage";
import type { QueuedMessage } from "../../src/shell/workspaceChatState";
import type { streamWorkspacePresentation } from "../../src/chat/workspacePresentationTransport";
import type { TranscriptPage } from "../../src/chat/transcriptContract";
import type { TranscriptViewStore } from "../../src/chat/transcriptViewStore";
import type { PendingTranscriptMessage, PendingSupplement } from "../../src/chat/transcriptTurns";

type Subscription = Parameters<typeof streamWorkspacePresentation>[0];
const fixture = vi.hoisted(() => ({
  request: vi.fn<(path: string, options?: RequestInit) => Promise<unknown>>(),
  subscriptions: [] as Subscription[],
  navigate: vi.fn(),
  selectedSession: null as SessionSummary | null,
  user: { id: "user" }, workspace: { id: "workspace", name: "Synthetic workspace", featureItems: null, avatarUrl: null as string | null },
  activeRun: null as { agentRunId: string; status: string; streamCursor: string } | null,
  pendingSupplements: [] as { supplementId: string; message: string; attachmentRefs: string[] }[],
  activeRead: null as Promise<{ agentRun: { agentRunId: string; status: string; streamCursor: string } | null; pendingSupplements: { supplementId: string; message: string; attachmentRefs: string[] }[] }> | null,
}));

vi.mock("../../src/api", async original => ({
  ...await original<object>(),
  apiJson: (path: string, options?: RequestInit) => fixture.request(path, options),
  apiResponse: async (path: string, options?: RequestInit) => {
    const body = await fixture.request(path, options);
    return { json: async () => body };
  },
}));
vi.mock("react-router", async original => ({
  ...await original<object>(),
  useNavigate: () => fixture.navigate,
  useRouteLoaderData: (id: string) => id === "authenticated" ? { user: fixture.user } : { workspace: fixture.workspace, selectedSession: fixture.selectedSession },
}));
vi.mock("../../src/i18n", () => {
  const t = (key: string) => key;
  return { t, i18n: { language: "en" }, useTranslation: () => ({ t, i18n: { language: "en" } }) };
});
vi.mock("../../src/preferences", async original => ({ ...await original<object>(),
  useEnterStartsNewLine: vi.fn(() => false),
}));
vi.mock("../../src/chat/transcriptTransport", () => ({
  createWorkspaceTranscriptTransport: () => ({ loadActiveAgentRun: async ({ sessionId }: { sessionId: string }) => (sessionId === "session" ? fixture.activeRead : null) ?? ({ agentRun: fixture.activeRun, pendingSupplements: fixture.pendingSupplements }) }),
}));
vi.mock("../../src/chat/workspacePresentationTransport", () => ({
  streamWorkspacePresentation: (options: Subscription) => {
    fixture.subscriptions.push(options);
    return new Promise<void>(resolve => options.signal.addEventListener("abort", () => resolve(), { once: true }));
  },
}));
type TranscriptFixtureProps = {
  store: TranscriptViewStore; pendingUserMessage: PendingTranscriptMessage | null; pendingSupplements?: readonly PendingSupplement[];
  running: boolean; activity?: string; submissionRejected?: boolean; queuedMessages?: readonly QueuedMessage[];
  queueCanSendNow: boolean; queueCanContinue: boolean; queueBusy: boolean; queueRunId: string;
  onRetryModel?(blockId: string): void;
  onSendQueuedNow(item: QueuedMessage): void; onContinueQueued(item: QueuedMessage): void; onRemoveQueued(id: string): void;
};
vi.mock("../../src/chat/TranscriptBlockList", () => ({
  TranscriptBlockList: ({ store, pendingUserMessage, pendingSupplements = [], running, activity, submissionRejected, onRetryModel,
    queuedMessages = [], queueCanSendNow, queueCanContinue, queueBusy, queueRunId, onSendQueuedNow, onContinueQueued, onRemoveQueued }: TranscriptFixtureProps) =>
    <section aria-label="Synthetic transcript" data-running={String(running)} data-activity={activity}>
      {store.getListSnapshot().blockIds.map((id, index, ids) => {
        const block = store.getBlockSnapshot(id);
        if (block?.body.kind === "userText") return <p key={id}>{block.body.content.inlineContent}</p>;
        return block?.body.noticeType === "turn_supplement" || block?.body.noticeType === "run_boundary"
          ? <TranscriptBlockRow store={store} blockId={id} key={id} onRetryModel={index === ids.length - 1 ? onRetryModel : undefined} /> : null;
      })}
      {pendingUserMessage ? <p data-submission-status={pendingUserMessage.status ?? "pending"} data-completed-at={pendingUserMessage.completedAtMs}>
        {pendingUserMessage.text}
      </p> : null}
      {pendingSupplements.map(item => <TranscriptSupplement key={item.supplementId} blockId={`pending:supplement:${item.supplementId}`} text={item.text} />)}
      {queuedMessages.filter(item => item.id !== pendingUserMessage?.queueId).map(item => <TranscriptQueuedMessage key={item.id} item={item}
        busy={queueBusy} canSendNow={queueCanSendNow && queuedMessages[0] === item && item.state !== "submitting" && (!item.supplementRunId || item.supplementRunId === queueRunId)}
        canContinue={queueCanContinue && queuedMessages[0] === item && item.state !== "supplement"}
        onSendNow={onSendQueuedNow} onContinue={onContinueQueued} onRemove={onRemoveQueued} />)}
      {submissionRejected ? <TranscriptFailureNotice message="appRoute.messageNotSent" /> : null}
    </section>,
}));
vi.mock("../../src/shell/ShellSidebar", () => ({ ShellSidebar: ({ sessionProps }: { sessionProps: { sessions: { id: string }[]; renderSessionRow: (session: { id: string }) => React.ReactNode } }) => <nav aria-label="Session navigation">{sessionProps.sessions.map(sessionProps.renderSessionRow)}</nav> }));
vi.mock("../../src/shell/HomePlane", () => ({ HomePlane: () => null, HomeQuickActions: () => null }));
vi.mock("../../src/components/WorkspaceContextPanel", () => ({
  WorkspaceContextPanel: () => null,
  WorkspacePreviewToggle: () => null,
}));
vi.mock("../../src/components/DocumentPreview", () => ({ DocumentPreview: () => null }));

const row = { id: "session", workspaceId: "workspace", projectId: null, currentEnvironmentId: null,
  executionMode: null, title: "Synthetic", origin: "user",  status: "active", deletedAt: null,
  isPinned: false, isUnread: false, hasActiveAgentRun: false, updatedAt: "2026-10-23T00:00:00Z",
  latestAttentionSequence: "0", readThroughSequence: "0", attentionRevision: "0", isManuallyUnread: false };
const page: TranscriptPage = { schema: "transcript.page.v1", sessionId: "session", projectionVersion: "transcript.projection.v1",
  projectionGeneration: "generation", sourceHighWater: "0", blocks: [], olderCursor: null, hasOlder: false,
  resumeCursors: [] };
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}
const callsFor = (suffix: string) => fixture.request.mock.calls.filter(([path, options]) => path.endsWith(suffix) && options?.method === "POST");
const receiptFor = (options?: RequestInit) => ({ operationId: JSON.parse(String(options?.body)).operationId,
  command: "submitMessage", status: "accepted", sessionId: "session", agentRunId: "original-run", turnId: "original-turn" });
async function sendCheckpoint(status: "running" | "completed" | "failed" | "cancelled" | null, sourceHighWater = "0", agentRunId = "original-run") {
  const subscription = fixture.subscriptions.findLast(item => item.sessionId === "session" && !item.signal.aborted)!;
  await act(async () => {
    await subscription.controller.acceptWithBackpressure({ cursor: "applied:0", item: {
      schema: "workspace.presentation.v1", workspaceId: "workspace",  sessionId: "session", kind: "checkpoint",
      projectionGeneration: "generation", sourceHighWater, agentRun: status ? {
        agentRunId, status, startedAt: null, completedAt: status === "running" ? null : "2026-10-23T00:00:01Z",
      } : null,
    } });
  });
}
async function mountUnchangedConversation(initialSession: typeof row | null = row, snapshot: TranscriptPage = page, workspaceLayout = false) {
  fixture.selectedSession = initialSession;
  render(<MemoryRouter initialEntries={[window.location.pathname + window.location.search]}>{workspaceLayout ? <WorkspaceChatLayout /> : <AppPageContent initialSession={initialSession} workspaceDraft={false} location={{ search: "", state: null }} modelsVersion={0} onSessionAccepted={() => {}} />}</MemoryRouter>);
  await waitFor(() => expect(fixture.subscriptions.some(item => item.sessionId === "session" && !item.signal.aborted)).toBe(true));
  const subscription = fixture.subscriptions.findLast(item => item.sessionId === "session" && !item.signal.aborted)!;
  await act(async () => {
    await subscription.controller.acceptWithBackpressure({ cursor: null, item: {
      schema: "workspace.presentation.v1", workspaceId: "workspace",  sessionId: "session", kind: "snapshot", page: snapshot,
    } });
  });
  await sendCheckpoint(null, snapshot.sourceHighWater);
}

async function mountConversation(...args: Parameters<typeof mountUnchangedConversation>) {
  await mountUnchangedConversation(...args);
  await chooseModel();
}

async function openWorkspaceSources(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "appRoute.add" }));
  await user.click(await screen.findByRole("button", { name: "composerSources.label" }));
  return screen.findByRole("dialog", { name: "composerSources.label" });
}

async function queueDraft(user: ReturnType<typeof userEvent.setup>, text: string) {
  return submitDraft(user, text, "chatQueue.add");
}
async function submitDraft(user: ReturnType<typeof userEvent.setup>, text: string, name = "appRoute.send") {
  const draft = screen.getByRole("textbox", { name: "appRoute.message" }) as HTMLTextAreaElement;
  await user.type(draft, text);
  await user.click(screen.getByRole("button", { name }));
  return draft;
}

async function chooseModel() {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "appRoute.aiModel" }));
  await user.click(await screen.findByRole("menuitemradio", { name: "Synthetic model" }));
}

beforeEach(() => {
  configureApi({ apiBaseUrl: window.location.origin });
  sessionStorage.clear(); localStorage.clear(); fixture.activeRun = null; fixture.selectedSession = null; fixture.pendingSupplements = []; fixture.activeRead = null;
  fixture.workspace = { id: "workspace", name: "Synthetic workspace", featureItems: null, avatarUrl: null };
  vi.stubGlobal("crypto", webcrypto);
  window.history.replaceState({}, "", "/w/workspace/sessions/session");
  const preferences = chatPreferencesFixture();
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/chat-preferences")) return preferences(options);
    if (path === "/api/models?workspaceId=workspace") return { models: [{ id: "model", providerId: "provider", modelName: "model", displayName: "Synthetic model", thinkingModes: [] }] };
    if (path.includes("session-projects")) return { projects: [] };
    if (path.endsWith("/assets")) return { assets: [] };
    if (path === "/api/sessions/session") return { session: row };
    if (path === "/api/workspaces/workspace/sessions") return { sessions: [row] };
    if (path.endsWith("/context-usage")) return { schema: "session.context_usage.v1", sessionId: "session", contextUsage: null };
    throw new Error(`Unexpected synthetic request: ${path}`);
  });
});
afterEach(() => { cleanup(); fixture.subscriptions.length = 0; vi.clearAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); localStorage.clear(); });

const preferencePath = "/api/workspaces/workspace/chat-preferences";
function fixedSelection(sourceIds: string[] | null = null) {
  return {
    revision: sourceIds ? 1 : 0, modelConfigRef: null, thinkingMode: null, sourceIds, unavailableSourceCount: 0, modelUnavailable: false,
    effective: { modelConfigRef: "managed", thinkingMode: "high", allowModelSwitch: false, allowSourceSwitch: true, sourceIds: sourceIds ?? ["guide"] },
  };
}

function openNewChat(floating = false) {
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  window.history.replaceState({}, "", "/w/workspace/app");
  return render(<MemoryRouter><AppPageContent chatFloating={floating} workspaceDraft location={{ search: "", state: null }}
    modelsVersion={0} onSessionAccepted={() => {}} /></MemoryRouter>);
}

test.each([false, true])("a locked new chat sends with group defaults and no picker (floating %s)", async floating => {
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path === preferencePath) return fixedSelection();
    if (path.endsWith("/chat-sources")) return { sources: [{ id: "guide", name: "Guide", status: "ready" }] };
    if (path.endsWith("/messages")) return receiptFor(options);
    return initial(path, options);
  });
  const user = userEvent.setup();
  openNewChat(floating);
  expect(screen.queryByRole("button", { name: "appRoute.aiModel" })).toBeNull();
  await screen.findByText("Guide");
  expect(screen.queryByRole("button", { name: "appRoute.aiModel" })).toBeNull();
  expect(screen.queryByText(/managed|high/i)).toBeNull();
  expect(fixture.request.mock.calls.some(([path]) => path.startsWith("/api/models?"))).toBe(false);
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Question{Enter}");
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  const payload = JSON.parse(String(callsFor("/messages")[0][1]?.body));
  expect(payload.useDefaultSources).toBe(true);
  for (const key of ["modelConfigRef", "thinkingMode", "sourceIds"]) expect(payload).not.toHaveProperty(key);
});

test("removing the last default library stays empty after signing in on a fresh browser", async () => {
  let state = fixedSelection();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path === preferencePath) {
      if (options?.method === "PATCH") {
        expect(JSON.parse(String(options.body))).toEqual({ revision: 0, sourceIds: [] });
        state = fixedSelection([]);
      }
      return state;
    }
    if (path.endsWith("/chat-sources")) return { sources: [{ id: "guide", name: "Guide", status: "ready" }] };
    if (path.endsWith("/messages")) return receiptFor(options);
    return initial(path, options);
  });
  const user = userEvent.setup();
  const view = openNewChat();
  await screen.findByText("Guide");
  await user.click(screen.getByRole("button", { name: "composerSources.remove" }));
  expect(state.sourceIds).toEqual([]);
  view.unmount();
  sessionStorage.clear();
  localStorage.clear();
  openNewChat();
  await submitDraft(user, "Without sources");
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  const payload = JSON.parse(String(callsFor("/messages")[0][1]?.body));
  expect(payload).not.toHaveProperty("sourceIds");
  expect(payload).not.toHaveProperty("useDefaultSources");
});

test.each([true, false])("fixed libraries keep file uploads available (switch models %s)", async allowModelSwitch => {
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path === preferencePath) {
      const settings = { ...fixedSelection(), modelConfigRef: allowModelSwitch ? "model" : null };
      settings.effective = { ...settings.effective, allowModelSwitch, allowSourceSwitch: false, modelConfigRef: "model" };
      return settings;
    }
    if (path.endsWith("/messages")) return receiptFor(options);
    return initial(path, options);
  });
  const user = userEvent.setup();
  openNewChat();
  const draft = screen.getByRole("textbox", { name: "appRoute.message" });
  await user.type(draft, "Check");
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>("button", { name: "appRoute.send" }).disabled).toBe(false));
  expect(Boolean(screen.queryByRole("button", { name: "appRoute.aiModel" }))).toBe(allowModelSwitch);
  expect(screen.queryByRole("list", { name: "composerSources.selected" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "appRoute.add" }));
  await screen.findByRole("button", { name: "composerSources.uploadFiles" });
  expect(screen.queryByRole("button", { name: "composerSources.label" })).toBeNull();
  expect(fixture.request.mock.calls.some(([path]) => path.endsWith("/chat-sources"))).toBe(false);
  await user.keyboard("{Escape}");
  await user.type(draft, "{Enter}");
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  const payload = JSON.parse(String(callsFor("/messages")[0][1]?.body));
  expect(payload.useDefaultSources).toBe(true);
  if (allowModelSwitch) expect(payload.modelConfigRef).toBe("model");
  else expect(payload).not.toHaveProperty("modelConfigRef");
  expect(payload).not.toHaveProperty("sourceIds");
});

test("a failed local library import cannot silently send against the new group defaults", async () => {
  const initial = fixture.request.getMockImplementation()!;
  localStorage.setItem('centaeris:workspace-source-selection:v1:["user","workspace"]', '["lost"]');
  fixture.request.mockImplementation(async (path, options) => {
    if (path === preferencePath) {
      if (options?.method === "PATCH") throw new ApiError("chat_preferences_invalid", 409);
      return fixedSelection();
    }
    if (path.endsWith("/chat-sources")) return { sources: [{ id: "guide", name: "Guide", status: "ready" }] };
    return initial(path, options);
  });
  const user = userEvent.setup();
  openNewChat();
  await screen.findByText("composerSources.unavailable");
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Question{Enter}");
  await screen.findByText("composerSources.selectionUnavailable");
  expect(callsFor("/messages")).toHaveLength(0);
  expect(fixture.request.mock.calls.filter(([path, options]) => path === preferencePath && options?.method === "PATCH")).toHaveLength(1);
});

test("a stale preference edit reloads the current policy once and keeps the draft", async () => {
  const initial = fixture.request.getMockImplementation()!;
  let writes = 0;
  fixture.request.mockImplementation(async (path, options) => {
    if (path === preferencePath) {
      if (options?.method === "PATCH") {
        writes++;
        throw new ApiError("chat_preferences_changed", 409);
      }
      return writes ? fixedSelection([]) : chatPreferencesFixture()();
    }
    return initial(path, options);
  });
  const user = userEvent.setup();
  openNewChat();
  const draft = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "appRoute.message" });
  await user.type(draft, "unsent");
  await chooseModel();
  await screen.findByRole("alert");
  await waitFor(() => expect(screen.queryByRole("button", { name: "appRoute.aiModel" })).toBeNull());
  expect(writes).toBe(1);
  expect(callsFor("/messages")).toHaveLength(0);
  expect(draft.value).toBe("unsent");
});

test("retry after interruption sends only 继续 once and leaves the composer intact", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  const object = { id: "library-object", displayName: "draft.txt", contentType: "text/plain", sizeBytes: 0 };
  const asset = { id: "session-link", asset: object, assetKind: "userLibraryObject", displayName: object.displayName, contentType: object.contentType };
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/uploads")) return { libraryObjects: [object], assets: [asset] };
    if (path.endsWith("/assets")) return { assets: [asset] };
    if (path.endsWith("/messages")) return receiptFor(options);
    return initial(path, options);
  });
  await mountConversation(row, { ...page, sourceHighWater: "1", resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "1" }],
    blocks: [{ blockId: "interrupted", blockRevision: "1", orderKey: { sourceSequence: "1", ordinal: 0 },
      body: { kind: "notice", noticeType: "run_boundary", status: "completed", content: { inlineContent: "The model response was interrupted. Retry the request.", sourceRef: null } },
      presentation: { sourceType: "agent_run_interrupted", reasonType: "provider_interrupted", agentRunId: "previous-run", observedAtMs: 1000, displayTarget: null, durationMs: null, operation: null },
    }] });
  const draft = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "appRoute.message" });
  await user.type(draft, "unsent");
  await user.upload(screen.getByLabelText("appRoute.selectOneOrMoreMaterials"), new File([""], "draft.txt", { type: "text/plain" }));
  await screen.findByText("draft.txt");
  await user.dblClick(await screen.findByRole("button", { name: "agentChat.retry" }));
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  const [path, options] = callsFor("/messages")[0];
  expect(path).toBe("/api/workspaces/workspace/sessions/session/messages");
  expect(JSON.parse(String(options?.body))).toMatchObject({ text: "继续", attachmentRefs: [], modelConfigRef: "model" });
  expect(draft.value).toBe("unsent");
  expect(screen.getByText("draft.txt")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "agentChat.retry" })).toBeNull();
});

test("a new Run gets the selected sources and remembers them after acceptance", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  const accepted = deferred<ReturnType<typeof receiptFor>>();
  const sessionDetails = deferred<{ session: typeof row }>();
  const dispatched = deferred<RequestInit | undefined>();
  const composerCatalog = "/api/workspaces/workspace/chat-sources";
  let receivedPost = false;
  fixture.request.mockImplementation(async (path, options) => {
    if (path === composerCatalog) return { sources: [
      { id: "z", name: "Reference notes", status: "ready" },
      { id: "a", name: "Field guides", status: "ready" },
      { id: "unready", name: "Staging source", status: "pending" },
    ] };
    if (path.endsWith("/messages")) {
      receivedPost = true;
      dispatched.resolve(options);
      return accepted.promise;
    }
    if (receivedPost && path === "/api/sessions/session") return sessionDetails.promise;
    return initial(path, options);
  });
  await mountConversation();
  expect(fixture.request.mock.calls.some(([path]) => path === composerCatalog)).toBe(false);
  const add = screen.getByRole("button", { name: "appRoute.add" });
  const menu = await openWorkspaceSources(user);
  await waitFor(() => expect(document.activeElement).toBe(within(menu).getByRole("searchbox")));
  await user.type(within(menu).getByRole("searchbox"), "Field");
  expect(within(menu).queryByRole("button", { name: "Reference notes" })).toBeNull();
  await user.clear(within(menu).getByRole("searchbox"));
  expect((await within(menu).findByRole("button", { name: /Staging source/ }) as HTMLButtonElement).disabled).toBe(true);
  expect(fixture.request.mock.calls.some(([path]) => path.includes("/objects/index"))).toBe(false);
  await user.click(within(menu).getByRole("button", { name: "Reference notes" }));
  expect(within(menu).getByRole("button", { name: "Reference notes" }).getAttribute("aria-pressed")).toBe("true");
  await user.click(within(menu).getByRole("button", { name: "Field guides" }));
  const chips = screen.getByRole("list", { name: "composerSources.selected" });
  expect(within(chips).getAllByRole("listitem").map(item => item.textContent)).toEqual(["Field guides", "Reference notes"]);
  expect(within(chips).getAllByRole("button", { name: "composerSources.remove" })).toHaveLength(2);
  expect(fixture.request.mock.calls.some(([path]) => path.includes("/objects/index"))).toBe(false);
  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "composerSources.label" })).toBeNull());
  expect(document.activeElement).toBe(add);
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Use these references");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  const request = await dispatched.promise;
  expect(JSON.parse(String(request?.body))).toMatchObject({ text: "Use these references", sourceIds: ["a", "z"], attachmentRefs: [] });
  expect(screen.getByRole("list", { name: "composerSources.selected" })).toBeTruthy();
  await act(async () => accepted.resolve(receiptFor(request)));
  expect(await within(chips).findByText("Field guides")).toBeTruthy();
  expect(within(chips).getByText("Reference notes")).toBeTruthy();
  await act(async () => sessionDetails.resolve({ session: row }));
});

test("a saved workspace source that is no longer authorized stays removable and blocks a broadened send", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  let readable = true;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/chat-sources")) return { sources: readable ? [{ id: "source", name: "Private notes", status: "ready" }] : [] };
    if (path.endsWith("/source/objects/index")) return { objects: [], processingSpecDigest: "spec", nextCursor: null };
    if (path.endsWith("/messages")) return receiptFor(options);
    return initial(path, options);
  });
  await mountConversation();
  const picker = await openWorkspaceSources(user);
  await user.click(await within(picker).findByRole("button", { name: "Private notes" }));
  expect(await within(screen.getByRole("list", { name: "composerSources.selected" })).findByText("Private notes")).toBeTruthy();

  readable = false;
  cleanup();
  await mountConversation();
  const chips = screen.getByRole("list", { name: "composerSources.selected" });
  expect(await within(chips).findByText("composerSources.unavailable")).toBeTruthy();
  expect(screen.queryByText("Private notes")).toBeNull();
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Use my selected source");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  expect(await screen.findByText("composerSources.selectionUnavailable")).toBeTruthy();
  expect(callsFor("/messages")).toHaveLength(0);
  await user.click(within(chips).getByRole("button", { name: "composerSources.remove" }));
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "appRoute.add" }));
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  expect(JSON.parse(String(callsFor("/messages")[0][1]?.body))).not.toHaveProperty("sourceIds");
});

test("the active legacy selection migrates and an explicit removal survives reload and other tabs' updates", async () => {
  const user = userEvent.setup();
  const legacyPrefix = "centaeris:workspace-chat:v1:";
  const legacyKey = (sessionId: string) => legacyPrefix + JSON.stringify([
    "user", "workspace", "sourceIds", JSON.stringify(["workspace", false, sessionId, false, ""]),
  ]);
  sessionStorage.setItem(legacyKey("session"), JSON.stringify(["active"]));
  sessionStorage.setItem(legacyKey("other"), JSON.stringify(["other"]));
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/chat-sources")) return { sources: [
      { id: "active", name: "Active draft source", status: "ready" },
      { id: "other", name: "Other draft source", status: "ready" },
    ] };
    return initial(path, options);
  });

  await mountConversation();
  const chips = await screen.findByRole("list", { name: "composerSources.selected" });
  expect(await within(chips).findByText("Active draft source")).toBeTruthy();
  expect(within(chips).queryByText("Other draft source")).toBeNull();
  await user.click(within(chips).getByRole("button", { name: "composerSources.remove" }));
  cleanup();
  await mountConversation();
  expect(screen.queryByRole("list", { name: "composerSources.selected" })).toBeNull();

  const key = Object.keys(localStorage).find(name => name.startsWith("centaeris:chat-preferences:"))!;
  const existing = await initial("/api/workspaces/workspace/chat-preferences") as { revision: number; sourceIds: string[] };
  expect(existing.sourceIds).toEqual([]);
  await initial("/api/workspaces/workspace/chat-preferences", { method: "PATCH", body: JSON.stringify({
    revision: existing.revision, sourceIds: ["other"],
  }) });
  act(() => {
    localStorage.setItem(key, String(existing.revision + 1));
    window.dispatchEvent(new StorageEvent("storage", { key, storageArea: localStorage }));
  });
  expect(await screen.findByText("Other draft source")).toBeTruthy();
});

test("a recovered Run leaves a newer source selection intact", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  let originalReceipt: ReturnType<typeof receiptFor> | undefined;
  let recoverable = false;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/chat-sources")) return { sources: [
      { id: "original", name: "Original source", status: "ready" },
      { id: "next", name: "Next source", status: "ready" },
    ] };
    if (path.includes("/operations/submitMessage/")) {
      if (recoverable) return originalReceipt;
      throw new ApiError("operation_not_found", 404);
    }
    if (path.endsWith("/messages")) {
      originalReceipt = receiptFor(options);
      throw new TypeError("Receipt lost");
    }
    return initial(path, options);
  });
  await mountConversation();
  await openWorkspaceSources(user);
  await user.click(await screen.findByRole("button", { name: "Original source" }));
  await user.keyboard("{Escape}");
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "First request");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  expect(await screen.findByText("operations.deliveryUnconfirmed")).toBeTruthy();
  expect(screen.getByText("Original source")).toBeTruthy();
  expect(JSON.parse(String(callsFor("/messages")[0][1]?.body)).sourceIds).toEqual(["original"]);

  cleanup();
  recoverable = true;
  await mountConversation();
  const chips = screen.getByRole("list", { name: "composerSources.selected" });
  expect(await within(chips).findByText("Original source")).toBeTruthy();
  await user.click(within(chips).getByRole("button", { name: "composerSources.remove" }));
  await openWorkspaceSources(user);
  await user.click(await screen.findByRole("button", { name: "Next source" }));
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  expect(await screen.findByText("operations.inputUnconfirmed")).toBeTruthy();
  expect(callsFor("/messages")).toHaveLength(1);
  expect(within(screen.getByRole("list", { name: "composerSources.selected" })).getByText("Next source")).toBeTruthy();
});

test("an active Run receives text-only supplemental input with remembered sources", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/chat-sources")) return { sources: [{ id: "source", name: "Notes", status: "ready" }] };
    if (path.endsWith("/supplements")) return {
      sessionId: "session", agentRunId: "original-run", disposition: "accepted", queuedCount: 1,
      supplementId: JSON.parse(String(options?.body)).supplementId,
    };
    return initial(path, options);
  });
  await mountConversation();
  await openWorkspaceSources(user);
  await user.click(await screen.findByRole("button", { name: "Notes" }));
  await user.keyboard("{Escape}");
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await sendCheckpoint("running");
  await screen.findByRole("button", { name: "appRoute.stop" });
  await queueDraft(user, "Please continue with the current notes");
  expect(callsFor("/supplements")).toHaveLength(0);
  await user.click(screen.getByRole("button", { name: "chatQueue.sendNow" }));
  await waitFor(() => expect(callsFor("/supplements")).toHaveLength(1));
  const supplement = JSON.parse(String(callsFor("/supplements")[0][1]?.body));
  expect(supplement).toEqual({ supplementId: expect.any(String), message: "Please continue with the current notes", attachmentRefs: [] });
  expect(callsFor("/messages")).toHaveLength(0);
  expect(within(screen.getByRole("list", { name: "composerSources.selected" })).getByText("Notes")).toBeTruthy();
});

test("pending conversation metadata does not substitute loading text for the title", async () => {
  const details = deferred<{ session: typeof row }>();
  const navigation = deferred<{ sessions: typeof row[] }>();
  const request = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path === "/api/sessions/session" ? details.promise
    : path === "/api/workspaces/workspace/sessions" ? navigation.promise : request(path, options));
  const summary = { id: row.id, workspaceId: row.workspaceId, status: row.status, title: row.title };
  render(<MemoryRouter><AppPageContent initialSession={summary} workspaceDraft={false}
    location={{ search: "", state: null }} modelsVersion={0} onSessionAccepted={() => {}} /></MemoryRouter>);
  expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
  expect(screen.queryByText("agentChat.loading")).toBeNull();

  const updated = { ...row, title: "Updated title" };
  await act(async () => {
    details.resolve({ session: updated });
    navigation.resolve({ sessions: [updated] });
  });
  expect(await screen.findByRole("heading", { name: "Updated title", level: 1 })).toBeTruthy();
});

test("the home page opens an existing conversation from the sidebar", async () => {
  const user = userEvent.setup();
  const home = "/w/workspace/app";
  const previous = { ...row, id: "previous", title: "Older pinned conversation", isPinned: true, updatedAt: "2026-10-22T00:00:00Z" };
  const request = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path === "/api/workspaces/workspace/sessions"
    ? Promise.resolve({ sessions: [previous, row] })
    : request(path, options));

  function Workspace() {
    const location = useLocation();
    const workspaceDraft = location.pathname === home;
    return <AppPageContent initialSession={workspaceDraft ? null : row} workspaceDraft={workspaceDraft}
      location={location} modelsVersion={0} onSessionAccepted={() => {}} />;
  }

  render(<MemoryRouter initialEntries={[home]}><Workspace /></MemoryRouter>);
  const navigation = await screen.findByRole("navigation", { name: "Session navigation" });
  const link = await within(navigation).findByRole("link", { name: /^Synthetic/ });
  expect(screen.getAllByRole("link", { name: /^Synthetic/ })).toHaveLength(1);
  await user.click(link);
  expect(await screen.findByRole("heading", { name: /^Synthetic/, level: 1 })).toBeTruthy();
  expect(screen.queryByRole("region", { name: "shellSidebar.recentConversations" })).toBeNull();
  expect(callsFor("/messages")).toHaveLength(0);
});

test("refreshing workspace profile retains the current Run subscription and conversation draft", async () => {
  fixture.activeRun = { agentRunId: "active-run", status: "running", streamCursor: "0" };
  const user = userEvent.setup();
  const props = { initialSession: row, workspaceDraft: false, location: { search: "", state: null }, modelsVersion: 0, onSessionAccepted: () => {} };
  const view = render(<MemoryRouter><AppPageContent {...props} /></MemoryRouter>);
  await waitFor(() => expect(screen.queryByRole("button", { name: "appRoute.stop" })).not.toBeNull());
  await waitFor(() => expect(fixture.subscriptions.some(item => item.sessionId === "session" && !item.signal.aborted)).toBe(true));
  const current = fixture.subscriptions.findLast(item => item.sessionId === "session" && !item.signal.aborted)!;
  const count = fixture.subscriptions.length;
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Keep this draft");
  fixture.workspace = { ...fixture.workspace, name: "Renamed workspace", avatarUrl: `/api/workspaces/workspace/avatar/${"a".repeat(64)}` };
  view.rerender(<MemoryRouter><AppPageContent {...props} /></MemoryRouter>);
  expect(fixture.subscriptions).toHaveLength(count);
  expect(current.signal.aborted).toBe(false);
  expect((screen.getByRole("textbox", { name: "appRoute.message" }) as HTMLTextAreaElement).value).toBe("Keep this draft");
  expect(screen.getByRole("button", { name: "chatQueue.add" })).toBeTruthy();
});

test.each([false, true])("the queue hint follows the configured submit chord (Enter inserts a newline: %s)", async newline => {
  const user = userEvent.setup();
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  const preference = vi.mocked(useEnterStartsNewLine).mockReturnValue(newline);
  try {
    await mountConversation();
    const draft = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "appRoute.message" });
    expect(draft.placeholder).toBe(newline ? "chatQueue.ctrlEnterToQueue" : "chatQueue.enterToQueue");
    await user.type(draft, "Extra detail");
    if (newline) {
      await user.keyboard("{Enter}");
      expect(draft.value).toBe("Extra detail\n");
    }
    await user.keyboard(newline ? "{Control>}{Enter}{/Control}" : "{Enter}");
    await screen.findByRole("button", { name: "chatQueue.sendNow" });
    expect(draft.value).toBe("");
    expect(callsFor("/supplements")).toHaveLength(0);
    expect(callsFor("/messages")).toHaveLength(0);
  } finally {
    preference.mockReset();
  }
});

function adjustableDefaults() {
  const initial = fixture.request.getMockImplementation()!;
  const preferences = chatPreferencesFixture();
  fixture.request.mockImplementation(async (path, options) => {
    if (path === preferencePath) {
      const settings = preferences(options);
      return { ...settings, effective: { ...settings.effective,
        modelConfigRef: settings.modelConfigRef ?? "model", thinkingMode: settings.thinkingMode ?? "high",
        sourceIds: settings.sourceIds ?? ["guide"] } };
    }
    if (path.startsWith("/api/models?")) return { models: [
      { id: "model", providerId: "provider", modelName: "model", displayName: "Synthetic model", thinkingModes: ["low", "high"] },
      { id: "alternate", providerId: "provider", modelName: "alternate", displayName: "Alternate model", thinkingModes: ["high"] },
    ] };
    if (path.endsWith("/chat-sources")) return { sources: [{ id: "guide", name: "Guide", status: "ready" }] };
    if (path.endsWith("/messages")) return { ...receiptFor(options), agentRunId: "next-run", turnId: "next-turn" };
    return initial(path, options);
  });
}

test.each([false, true])("an adjustable default binds at acceptance until explicitly selected (selected %s)", async selected => {
  adjustableDefaults();
  const user = userEvent.setup();
  await mountUnchangedConversation();
  await screen.findByText("Guide");
  expect(screen.getByRole("button", { name: "appRoute.aiModel" }).textContent).toContain("High");
  if (selected) await chooseModel();
  await submitDraft(user, "Ask without refreshing");
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  const body = JSON.parse(String(callsFor("/messages")[0][1]?.body));
  if (selected) expect(body.modelConfigRef).toBe("model");
  else expect(body).not.toHaveProperty("modelConfigRef");
  expect(body).not.toHaveProperty("thinkingMode");
  expect(body.useDefaultSources).toBe(true);
  expect(body).not.toHaveProperty("sourceIds");
});

test.each([false, true])("a queued turn still inherits after later edits to model and libraries (reload %s)", async reload => {
  adjustableDefaults();
  const user = userEvent.setup();
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountUnchangedConversation();
  await screen.findByText("Guide");
  await queueDraft(user, "Inherit when ready");
  if (reload) {
    cleanup();
    await mountUnchangedConversation();
    await screen.findByText("Inherit when ready");
    await screen.findByText("Guide");
  }
  await user.click(screen.getByRole("button", { name: "appRoute.aiModel" }));
  await user.click(await screen.findByRole("menuitemradio", { name: "Alternate model" }));
  await user.click(screen.getByRole("button", { name: "composerSources.remove" }));
  fixture.activeRun = null;
  await sendCheckpoint("completed");
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  const body = JSON.parse(String(callsFor("/messages")[0][1]?.body));
  expect(body).toMatchObject({ text: "Inherit when ready", useDefaultSources: true });
  for (const key of ["modelConfigRef", "thinkingMode", "sourceIds"]) expect(body).not.toHaveProperty(key);
});

test("queue sends one normal message after a successful predecessor and leaves the draft alone", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/messages")) return { ...receiptFor(options), agentRunId: "next-run", turnId: "next-turn" };
    return initial(path, options);
  });
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountConversation();
  const draft = await queueDraft(user, "One more detail");
  expect(screen.getByRole("button", { name: "appRoute.stop" })).toBeTruthy();
  expect(screen.getByText("One more detail")).toBeTruthy();
  expect(draft.value).toBe("");
  expect(callsFor("/messages")).toHaveLength(0);
  expect(callsFor("/supplements")).toHaveLength(0);
  await user.type(draft, "Separate draft");
  fixture.activeRun = null;
  await sendCheckpoint("completed");
  await waitFor(() => expect(screen.queryByText("chatQueue.queued")).toBeNull());
  expect(callsFor("/messages")).toHaveLength(1);
  expect(JSON.parse(String(callsFor("/messages")[0][1]?.body))).toMatchObject({
    operationId: expect.stringMatching(/^queued-/), text: "One more detail", modelConfigRef: "model", attachmentRefs: [],
  });
  expect(screen.getAllByText("One more detail")).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "chatQueue.sendNow" })).toBeNull();
  expect(draft.value).toBe("Separate draft");
  expect(callsFor("/cancel")).toHaveLength(0);
});

test.each([
  { lockModel: true, lockSources: false, retry: false },
  { lockModel: false, lockSources: true, retry: false },
  { lockModel: true, lockSources: true, retry: true },
])("queued turns follow refreshed locks without replacing editable choices ($lockModel, $lockSources, retry $retry)",
  async ({ lockModel, lockSources, retry }) => {
    const user = userEvent.setup();
    const initial = fixture.request.getMockImplementation()!;
    let changed = false;
    fixture.request.mockImplementation(async (path, options) => {
      if (path === preferencePath) {
        const settings = { ...fixedSelection(changed ? null : ["old"]), revision: changed ? 2 : 1,
          modelConfigRef: changed ? null : "model", thinkingMode: changed ? null : "high" };
        settings.effective = { ...settings.effective, modelConfigRef: changed ? "managed" : "model",
          thinkingMode: changed ? "low" : "high", allowModelSwitch: !changed || !lockModel,
          allowSourceSwitch: !changed || !lockSources };
        return settings;
      }
      if (path.startsWith("/api/models?")) return { models: [
        { id: "model", providerId: "provider", modelName: "model", displayName: "Synthetic model", thinkingModes: ["high"] },
        { id: "managed", providerId: "provider", modelName: "managed", displayName: "Managed", thinkingModes: ["low"] },
      ] };
      if (path.endsWith("/chat-sources")) return { sources: ["old", "guide"].map(id => ({ id, name: id, status: "ready" })) };
      if (path.endsWith("/messages")) {
        if (retry && callsFor("/messages").length === 1) throw new ApiError("chat_policy_locked", 400);
        return { ...receiptFor(options), agentRunId: "next-run", turnId: "next-turn" };
      }
      return initial(path, options);
    });
    fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
    await mountConversation();
    const draft = await queueDraft(user, "Follow up");
    await user.type(draft, "Keep this draft");
    changed = true;
    if (!retry) await act(async () => { window.dispatchEvent(new Event("focus")); });
    fixture.activeRun = null;
    await sendCheckpoint("completed");
    if (retry) {
      const resume = await screen.findByRole("button", { name: "chatQueue.continue" });
      expect(callsFor("/messages")).toHaveLength(1);
      await user.click(resume);
    }
    await waitFor(() => expect(callsFor("/messages")).toHaveLength(retry ? 2 : 1));
    const bodies = callsFor("/messages").map(([, options]) => JSON.parse(String(options?.body)));
    const sent = bodies.at(-1);
    expect(sent).toMatchObject({ operationId: bodies[0].operationId, text: "Follow up" });
    if (lockModel) {
      expect(sent).not.toHaveProperty("modelConfigRef");
      expect(sent).not.toHaveProperty("thinkingMode");
    } else expect(sent).toMatchObject({ modelConfigRef: "model", thinkingMode: "high" });
    if (lockSources) {
      expect(sent.useDefaultSources).toBe(true);
      expect(sent).not.toHaveProperty("sourceIds");
    } else expect(sent.sourceIds).toEqual(["old"]);
    expect(screen.queryByRole("button", { name: "chatQueue.continue" })).toBeNull();
    expect(draft.value).toBe("Keep this draft");
  });

test("copy and removal act only on the selected queued message", async () => {
  const user = userEvent.setup();
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountConversation();
  await queueDraft(user, "Remove this message");
  const draft = await queueDraft(user, "Leave this one queued");
  await user.type(draft, "Keep this draft");
  const first = screen.getAllByRole("button", { name: "agentRunRow.copy" })[0];
  const remove = screen.getAllByRole("button", { name: "chatQueue.remove" })[0];
  const sendNow = screen.getByRole("button", { name: "chatQueue.sendNow" });
  expect(first.compareDocumentPosition(remove) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(remove.compareDocumentPosition(sendNow) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  await user.click(first);
  await waitFor(async () => expect(await navigator.clipboard.readText()).toBe("Remove this message"));
  await user.click(remove);
  expect(screen.queryByText("Remove this message")).toBeNull();
  expect(screen.getByText("Leave this one queued")).toBeTruthy();
  expect(draft.value).toBe("Keep this draft");
  expect(screen.getByRole("button", { name: "chatQueue.add" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "appRoute.stop" })).toBeNull();
  await user.clear(draft);
  expect(screen.getByRole("button", { name: "appRoute.stop" })).toBeTruthy();
  for (const path of ["/cancel", "/messages", "/supplements"]) expect(callsFor(path)).toHaveLength(0);
});

test.each([false, true])("preservation retries the same queued command without a supplement (inherited %s)", async inherited => {
  if (inherited) adjustableDefaults();
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  let attempts = 0;
  const firstResponse = deferred<void>();
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/messages")) {
      if (++attempts === 1) {
        await firstResponse.promise;
        throw new ApiError("session_workspace_preservation_pending", 409);
      }
      return { ...receiptFor(options), agentRunId: "next-run", turnId: "next-turn" };
    }
    return initial(path, options);
  });
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  if (inherited) {
    await mountUnchangedConversation();
    await screen.findByText("Guide");
  } else await mountConversation();
  await queueDraft(user, "Keep the handoff intact");
  fixture.activeRun = null;
  await sendCheckpoint("completed");
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  await act(async () => firstResponse.resolve());
  expect(screen.getByText("chatQueue.queued")).toBeTruthy();
  expect(screen.queryByText("appRoute.messageNotSent")).toBeNull();
  expect(screen.queryByText("appRoute.workspacePreservationPending")).toBeNull();
  expect(screen.getAllByText("Keep the handoff intact")).toHaveLength(1);
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(2), { timeout: 2500 });
  expect(callsFor("/messages")[0][1]?.body).toBe(callsFor("/messages")[1][1]?.body);
  const body = JSON.parse(String(callsFor("/messages")[0][1]?.body));
  if (inherited) {
    expect(body.useDefaultSources).toBe(true);
    for (const key of ["modelConfigRef", "thinkingMode", "sourceIds"]) expect(body).not.toHaveProperty(key);
  } else expect(body.modelConfigRef).toBe("model");
  expect(callsFor("/supplements")).toHaveLength(0);
  expect(screen.getAllByText("Keep the handoff intact")).toHaveLength(1);
});

test("Stop during a queued POST prevents retry after a pending workspace response", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  const firstResponse = deferred<void>();
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/messages")) {
      await firstResponse.promise;
      throw new ApiError("session_workspace_preservation_pending", 409);
    }
    return initial(path, options);
  });
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountConversation();
  await queueDraft(user, "Pause this follow-up");
  fixture.activeRun = null;
  await sendCheckpoint("completed");
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  await user.click(screen.getByRole("button", { name: "appRoute.stop" }));
  vi.useFakeTimers();
  try {
    await act(async () => firstResponse.resolve());
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(callsFor("/messages")).toHaveLength(1);
    expect(screen.getByText("chatQueue.paused")).toBeTruthy();
    expect(screen.getByRole("button", { name: "chatQueue.continue" })).toBeTruthy();
    expect(screen.getAllByText("Pause this follow-up")).toHaveLength(1);
    expect(screen.getByText("appRoute.messageNotSent")).toBeTruthy();
    expect(screen.getByText("appRoute.workspacePreservationPending")).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

test("a blocked handoff pauses the queued message and shows the rejection", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/messages")) throw new ApiError("session_workspace_preservation_blocked", 409);
    return initial(path, options);
  });
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountConversation();
  await queueDraft(user, "Keep until resumed");
  fixture.activeRun = null;
  await sendCheckpoint("completed");
  expect(await screen.findByText("appRoute.workspacePreservationBlocked")).toBeTruthy();
  expect(screen.getByText("appRoute.messageNotSent")).toBeTruthy();
  expect(screen.getByText("chatQueue.paused")).toBeTruthy();
  expect(screen.getAllByText("Keep until resumed")).toHaveLength(1);
  expect(callsFor("/messages")).toHaveLength(1);
});

const uploadBatch = () => {
  const libraryObjects = [
    { id: "notes", displayName: "notes.txt", contentType: "text/plain", sizeBytes: 4 },
    { id: "image", displayName: "photo.png", contentType: "image/png", sizeBytes: 4 },
  ];
  return { libraryObjects, assets: libraryObjects.map(asset => ({
    id: "link-" + asset.id, asset, assetKind: "userLibraryObject", displayName: asset.displayName, contentType: asset.contentType,
  })) };
};

test.each([
  { name: "content reused with its original name", names: ["renamed.txt"], values: ["alpha"], returned: ["alpha"], accepted: true },
  { name: "automatically numbered name", names: ["notes.txt"], values: ["beta"], returned: ["beta"], accepted: true },
  { name: "same content collapsed in first-occurrence order", names: ["notes.txt", "copy.txt", "other.txt"], values: ["alpha", "alpha", "beta"], returned: ["alpha", "beta"], accepted: true },
  { name: "partial response", names: ["notes.txt", "other.txt"], values: ["alpha", "beta"], returned: ["alpha"], accepted: false },
  { name: "wrong bytes under a different name", names: ["renamed.txt"], values: ["wrong"], returned: ["alpha"], accepted: false },
  { name: "unrelated session link", names: ["renamed.txt"], values: ["alpha"], returned: ["alpha"], accepted: false, wrongLink: true },
])("session uploads handle $name", async ({ names, values, returned, accepted, wrongLink }) => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  const libraryObjects = returned.map(value => ({
    id: value, displayName: value === "alpha" ? "notes.txt" : "notes (1).txt", contentType: "text/plain",
    sha256: "sha256:" + createHash("sha256").update(value).digest("hex"), sizeBytes: value.length,
  }));
  const assets = libraryObjects.map(asset => ({
    id: "link-" + asset.id, asset: wrongLink ? { ...asset, id: "unrelated" } : asset,
    assetKind: "userLibraryObject", displayName: asset.displayName, contentType: asset.contentType,
  }));
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/uploads")) return { libraryObjects, assets };
    if (path.endsWith("/supplements")) return {
      sessionId: "session", agentRunId: "original-run", disposition: "accepted", queuedCount: 1,
      supplementId: JSON.parse(String(options?.body)).supplementId,
    };
    return initial(path, options);
  });
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountConversation();
  const files = names.map((name, index) => Object.assign(new File([values[index]], name, { type: "text/plain" }), {
    arrayBuffer: async () => new TextEncoder().encode(values[index]).buffer,
  }));
  await user.upload(screen.getByLabelText("appRoute.selectOneOrMoreMaterials"), files);
  if (!accepted) {
    await screen.findByText("appRoute.attachmentUploadFailed");
    for (const item of libraryObjects) expect(screen.queryByText(item.displayName)).toBeNull();
    expect(callsFor("/supplements")).toHaveLength(0);
    return;
  }
  for (const item of libraryObjects) await screen.findByText(item.displayName);
  await user.click(screen.getByRole("button", { name: "chatQueue.add" }));
  await user.click(screen.getByRole("button", { name: "chatQueue.sendNow" }));
  await screen.findByText("chatQueue.accepted");
  expect(JSON.parse(String(callsFor("/supplements")[0][1]?.body)).attachmentRefs).toEqual(assets.map(asset => asset.id));
});

async function uploadNotesAndPhoto(user: ReturnType<typeof userEvent.setup>) {
  await user.upload(screen.getByLabelText("appRoute.selectOneOrMoreMaterials"), uploadBatch().libraryObjects.map(
    asset => new File(["data"], asset.displayName, { type: asset.contentType }),
  ));
  await screen.findByText("notes.txt");
}

test.each(["Read these", ""])("Send now keeps uploaded image and file with message %j across an uncertain retry", async text => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  let attempts = 0;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/uploads")) return uploadBatch();
    if (path.endsWith("/supplements")) {
      if (!attempts++) throw new ApiError("agent_run_supplement_unavailable", 503);
      return { sessionId: "session", agentRunId: "original-run", disposition: "duplicate", queuedCount: 1,
        supplementId: JSON.parse(String(options?.body)).supplementId };
    }
    return initial(path, options);
  });
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountConversation();
  await uploadNotesAndPhoto(user);
  if (text) await queueDraft(user, text);
  else await user.click(screen.getByRole("button", { name: "chatQueue.add" }));
  await user.click(screen.getByRole("button", { name: "chatQueue.sendNow" }));
  await screen.findByText("chatQueue.unconfirmed");
  await user.click(screen.getByRole("button", { name: "chatQueue.sendNow" }));
  await screen.findByText("chatQueue.accepted");
  const posts = callsFor("/supplements");
  expect(posts).toHaveLength(2);
  expect(posts[0]).toEqual(posts[1]);
  expect(posts[0][0]).toBe("/api/sessions/session/agent-runs/original-run/supplements");
  expect(JSON.parse(String(posts[0][1]?.body))).toEqual({
    supplementId: expect.stringMatching(/^queued-/), message: text, attachmentRefs: ["link-image", "link-notes"],
  });
  expect(callsFor("/uploads")).toHaveLength(1);
  expect(callsFor("/messages")).toHaveLength(0);
  expect(callsFor("/cancel")).toHaveLength(0);
});

test("a new session submits local files without requiring a text prompt", async ({ onTestFinished }) => {
  const user = userEvent.setup();
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  const preview = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:test-preview");
  const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  onTestFinished(() => { preview.mockRestore(); revoke.mockRestore(); });
  window.history.replaceState({}, "", "/w/workspace/app");
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/messages")) {
      const form = options?.body as FormData;
      return receiptFor({ body: JSON.stringify({ operationId: form.get("operationId") }) });
    }
    return initial(path, options);
  });
  render(<MemoryRouter><AppPageContent initialSession={null} workspaceDraft={true}
    location={{ search: "", state: null }} modelsVersion={0} onSessionAccepted={() => {}} /></MemoryRouter>);
  await chooseModel();
  expect(screen.queryByRole("button", { name: "appRoute.send" })).toBeNull();
  await user.click(screen.getByRole("textbox", { name: "appRoute.message" }));
  await user.keyboard("{Enter}");
  expect(callsFor("/messages")).toHaveLength(0);
  await uploadNotesAndPhoto(user);
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  const [path, options] = callsFor("/messages")[0];
  expect(path).toBe("/api/workspaces/workspace/sessions/new/messages");
  const form = options?.body as FormData;
  expect(form.get("text")).toBe("");
  expect(form.getAll("files").map(file => (file as File).name)).toEqual(["notes.txt", "photo.png"]);
  expect(callsFor("/uploads")).toHaveLength(0);
});

test.each(["Read my note", ""])("without Send now the next turn retains the attachment and message %j", async text => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  const object = { id: "library-object", displayName: "notes.txt", contentType: "text/plain", sizeBytes: 0 };
  const asset = { id: "session-link", asset: object, assetKind: "userLibraryObject", displayName: object.displayName, contentType: object.contentType };
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/uploads")) return { libraryObjects: [object], assets: [asset] };
    if (path.endsWith("/assets")) return { assets: [asset] };
    if (path.endsWith("/messages")) return { ...receiptFor(options), agentRunId: "next-run", turnId: "next-turn" };
    return initial(path, options);
  });
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountConversation();
  await user.upload(screen.getByLabelText("appRoute.selectOneOrMoreMaterials"), new File([""], "notes.txt", { type: "text/plain" }));
  await screen.findByText("notes.txt");
  if (text) await queueDraft(user, text);
  else await user.click(screen.getByRole("button", { name: "chatQueue.add" }));
  const sendNow = screen.getByRole<HTMLButtonElement>("button", { name: "chatQueue.sendNow" });
  expect(sendNow.disabled).toBe(false);
  expect(callsFor("/supplements")).toHaveLength(0);
  expect(callsFor("/messages")).toHaveLength(0);
  fixture.activeRun = null;
  await sendCheckpoint("completed");
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  expect(JSON.parse(String(callsFor("/messages")[0][1]?.body))).toMatchObject({ text, attachmentRefs: [asset.id] });
});

test("Stop pauses queued input even when the Run wins the race and completes", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/cancel")) return { agentRunId: "original-run", status: "running", disposition: "requested" };
    if (path.endsWith("/messages")) return { ...receiptFor(options), agentRunId: "next-run", turnId: "next-turn" };
    return initial(path, options);
  });
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountConversation();
  await queueDraft(user, "Wait until I resume");
  await user.click(screen.getByRole("button", { name: "appRoute.stop" }));
  fixture.activeRun = null;
  await sendCheckpoint("completed");
  const resume = await screen.findByRole("button", { name: "chatQueue.continue" });
  expect(callsFor("/cancel")).toHaveLength(1);
  expect(callsFor("/messages")).toHaveLength(0);
  await user.click(resume);
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
});

function supplementPresentation(agentRunId: string) {
  return { agentRunId, sourceType: "turn_supplement", observedAtMs: 1, displayTarget: null, durationMs: null, operation: null };
}

test("Send now retains one bubble through admission and durable input reconciliation", async () => {
  const user = userEvent.setup(); const accepted = deferred<unknown>();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path.endsWith("/messages") ? Promise.resolve(receiptFor(options))
    : path.endsWith("/supplements") ? accepted.promise : initial(path, options));
  await mountConversation();
  await submitDraft(user, "Original input");
  await screen.findByRole("button", { name: "appRoute.stop" });
  await queueDraft(user, "直接给结果");
  await user.click(screen.getByRole("button", { name: "chatQueue.sendNow" }));
  expect(screen.getByText("chatQueue.sending")).toBeTruthy();
  expect(within(screen.getByRole("region", { name: "Synthetic transcript" })).getByText("直接给结果")).toBeTruthy();
  const [path, request] = callsFor("/supplements")[0];
  expect(path).toBe("/api/sessions/session/agent-runs/original-run/supplements");
  expect(callsFor("/cancel")).toHaveLength(0);
  const supplementId = JSON.parse(String(request?.body)).supplementId;
  await act(async () => accepted.resolve({ sessionId: "session", agentRunId: "original-run", supplementId, disposition: "accepted", queuedCount: 1 }));
  expect(screen.getByText("chatQueue.accepted")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "chatQueue.sendNow" })).toBeNull();
  const subscription = fixture.subscriptions.findLast(item => item.sessionId === "session" && !item.signal.aborted)!;
  await act(async () => subscription.controller.acceptWithBackpressure({ cursor: null, item: {
    schema: "workspace.presentation.v1", workspaceId: "workspace", sessionId: "session", kind: "snapshot",
    page: { ...page, sourceHighWater: "2", resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "2" }], blocks: [{ blockId: `message:turn:supplement:${supplementId}`, blockRevision: "1", orderKey: { sourceSequence: "2", ordinal: 0 },
      presentation: supplementPresentation("original-run"),
      body: { kind: "notice", noticeType: "turn_supplement", content: { inlineContent: "直接给结果", sourceRef: null }, status: "completed" } }] },
  } }));
  expect(screen.getAllByText("直接给结果")).toHaveLength(1);
  expect(screen.queryByText("chatQueue.accepted")).toBeNull();
  const received = within(document.querySelector<HTMLElement>(`[data-block-id="message:turn:supplement:${supplementId}"]`)!);
  expect(received.getByRole("button", { name: "agentRunRow.copy" })).toBeTruthy();
  expect(callsFor("/messages")).toHaveLength(1);
});

test("refresh restores accepted Steer before Core consumes it, then reconciles the same identity", async () => {
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  fixture.pendingSupplements = [{ supplementId: "restored-steer", message: "立即给出结果", attachmentRefs: [] }];
  const props = { initialSession: row, workspaceDraft: false, location: { search: "", state: null }, modelsVersion: 0, onSessionAccepted: () => {} };
  const firstView = render(<MemoryRouter><AppPageContent {...props} /></MemoryRouter>);
  await screen.findByText("立即给出结果");
  firstView.unmount();
  render(<MemoryRouter><AppPageContent {...props} /></MemoryRouter>);
  await screen.findByText("立即给出结果");
  expect(screen.getAllByText("chatQueue.accepted")).toHaveLength(1);
  const subscription = fixture.subscriptions.findLast(item => item.sessionId === "session" && !item.signal.aborted)!;
  await act(async () => subscription.controller.acceptWithBackpressure({ cursor: null, item: {
    schema: "workspace.presentation.v1", workspaceId: "workspace", sessionId: "session", kind: "snapshot",
    page: { ...page, sourceHighWater: "1", resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "1" }], blocks: [{
      blockId: "message:previous-turn:supplement:restored-steer", blockRevision: "1", orderKey: { sourceSequence: "1", ordinal: 0 },
      presentation: supplementPresentation("previous-run"),
      body: { kind: "notice", noticeType: "turn_supplement", content: { inlineContent: "Previous instruction", sourceRef: null }, status: "completed" } }] },
  } }));
  expect(screen.getByText("Previous instruction")).toBeTruthy();
  expect(screen.getByText("立即给出结果")).toBeTruthy();
  expect(screen.getByText("chatQueue.accepted")).toBeTruthy();
  await act(async () => subscription.controller.acceptWithBackpressure({ cursor: null, item: {
    schema: "workspace.presentation.v1", workspaceId: "workspace", sessionId: "session", kind: "snapshot",
    page: { ...page, sourceHighWater: "2", resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "2" }], blocks: [{ blockId: "message:turn:supplement:restored-steer", blockRevision: "1", orderKey: { sourceSequence: "2", ordinal: 0 },
      presentation: supplementPresentation("original-run"),
      body: { kind: "notice", noticeType: "turn_supplement", content: { inlineContent: "立即给出结果", sourceRef: null }, status: "completed" } }] },
  } }));
  expect(screen.getAllByText("立即给出结果")).toHaveLength(1);
  expect(callsFor("/messages")).toHaveLength(0);
  expect(callsFor("/supplements")).toHaveLength(0);
});

test.each([false, true])("a late Steer restore survives a checkpoint but respects Session changes: %s", async changeSession => {
  const read = deferred<Awaited<NonNullable<typeof fixture.activeRead>>>();
  fixture.activeRead = read.promise;
  const props = { workspaceDraft: false, location: { search: "", state: null }, modelsVersion: 0, onSessionAccepted: () => {} };
  const view = render(<MemoryRouter><AppPageContent {...props} initialSession={row} /></MemoryRouter>);
  await waitFor(() => expect(fixture.subscriptions.some(item => !item.signal.aborted)).toBe(true));
  const subscription = fixture.subscriptions.findLast(item => item.sessionId === "session" && !item.signal.aborted)!;
  await act(async () => subscription.controller.acceptWithBackpressure({ cursor: null, item: {
    schema: "workspace.presentation.v1", workspaceId: "workspace", sessionId: "session", kind: "checkpoint",
    projectionGeneration: null, sourceHighWater: "0", agentRun: {
      agentRunId: "original-run", status: "running", startedAt: null, completedAt: null,
    },
  } }));
  if (changeSession) {
    view.rerender(<MemoryRouter><AppPageContent {...props} initialSession={{ ...row, id: "other", title: "Other Session" }} /></MemoryRouter>);
  }
  await act(async () => read.resolve({ agentRun: { agentRunId: "original-run", status: "running", streamCursor: "0" },
    pendingSupplements: [{ supplementId: "delayed-steer", message: "迟到的追加", attachmentRefs: [] }] }));
  if (changeSession) expect(screen.queryByText("迟到的追加")).toBeNull();
  else expect(await screen.findByText("迟到的追加")).toBeTruthy();
});

test.each(["cancelled", "completed", "failed"] as const)("a %s Run retires its pending Steer without refreshing", async status => {
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  fixture.pendingSupplements = [{ supplementId: "pending-steer", message: "Pending old instruction", attachmentRefs: [] }];
  await mountConversation();
  expect(screen.getByText("Pending old instruction")).toBeTruthy();
  await sendCheckpoint(status);
  expect(screen.queryByText("Pending old instruction")).toBeNull();
  expect(screen.queryByText("chatQueue.accepted")).toBeNull();
});

test("a late active Run read cannot restore Steer after its terminal checkpoint", async () => {
  const read = deferred<Awaited<NonNullable<typeof fixture.activeRead>>>();
  fixture.activeRead = read.promise;
  await mountConversation();
  await sendCheckpoint("cancelled");
  await act(async () => read.resolve({ agentRun: { agentRunId: "original-run", status: "running", streamCursor: "0" },
    pendingSupplements: [{ supplementId: "late-steer", message: "Already cancelled instruction", attachmentRefs: [] }] }));
  expect(screen.queryByText("Already cancelled instruction")).toBeNull();
  expect(screen.queryByRole("button", { name: "appRoute.stop" })).toBeNull();
});

test("an older Run terminal checkpoint preserves the newer Run's pending Steer", async () => {
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  fixture.pendingSupplements = [{ supplementId: "old-steer", message: "Old Run instruction", attachmentRefs: [] }];
  await mountConversation();
  fixture.activeRun = { agentRunId: "new-run", status: "running", streamCursor: "0" };
  fixture.pendingSupplements = [{ supplementId: "new-steer", message: "New Run instruction", attachmentRefs: [] }];
  await sendCheckpoint("running", "0", "new-run");
  await screen.findByText("New Run instruction");
  await sendCheckpoint("cancelled");
  expect(screen.queryByText("Old Run instruction")).toBeNull();
  expect(screen.getByText("New Run instruction")).toBeTruthy();
  expect(screen.getByRole("button", { name: "appRoute.stop" })).toBeTruthy();
});

test("an authoritative empty read retires old pending Steer and preserves input sent after the read began", async () => {
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  fixture.pendingSupplements = [{ supplementId: "old-steer", message: "Old queued instruction", attachmentRefs: [] }];
  const request = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path.endsWith("/supplements")
    ? Promise.resolve({ sessionId: "session", agentRunId: "original-run",
      supplementId: JSON.parse(String(options?.body)).supplementId, disposition: "accepted", queuedCount: 1 })
    : request(path, options));
  await mountConversation();
  const read = deferred<Awaited<NonNullable<typeof fixture.activeRead>>>();
  fixture.activeRead = read.promise;
  await sendCheckpoint(null);
  const user = userEvent.setup();
  await queueDraft(user, "Newly sent instruction");
  await user.click(screen.getByRole("button", { name: "chatQueue.sendNow" }));
  await waitFor(() => expect(screen.getAllByText("chatQueue.accepted")).toHaveLength(2));
  await act(async () => read.resolve({ agentRun: null, pendingSupplements: [] }));
  expect(screen.queryByText("Old queued instruction")).toBeNull();
  expect(screen.getByText("Newly sent instruction")).toBeTruthy();
});

test("a stale empty read cannot retire Steer after a newer active Run checkpoint", async () => {
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  fixture.pendingSupplements = [{ supplementId: "pending-steer", message: "Still queued instruction", attachmentRefs: [] }];
  await mountConversation();
  const read = deferred<Awaited<NonNullable<typeof fixture.activeRead>>>();
  fixture.activeRead = read.promise;
  await sendCheckpoint(null);
  await sendCheckpoint("running");
  await act(async () => read.resolve({ agentRun: null, pendingSupplements: [] }));
  expect(screen.getByText("Still queued instruction")).toBeTruthy();
  expect(screen.getByRole("button", { name: "appRoute.stop" })).toBeTruthy();
});

test("an unconfirmed Send now retries only the same input and never becomes a next turn", async () => {
  const user = userEvent.setup(); const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path.endsWith("/messages") ? Promise.resolve(receiptFor(options))
    : path.endsWith("/supplements") ? Promise.reject(new ApiError("agent_run_supplement_unavailable", 503)) : initial(path, options));
  await mountConversation();
  await submitDraft(user, "Original input");
  await screen.findByRole("button", { name: "appRoute.stop" });
  const draft = await queueDraft(user, "Keep this instruction");
  await user.type(draft, "Keep this draft too");
  for (let attempt = 0; attempt < 2; attempt++) {
    await user.click(screen.getByRole("button", { name: "chatQueue.sendNow" }));
    await screen.findByText("chatQueue.unconfirmed");
  }
  expect(callsFor("/supplements")).toHaveLength(2);
  expect(callsFor("/supplements")[0]).toEqual(callsFor("/supplements")[1]);
  await sendCheckpoint("completed");
  expect(screen.queryByRole("button", { name: "chatQueue.continue" })).toBeNull();
  expect(screen.getByText("Keep this instruction")).toBeTruthy();
  expect(screen.queryByText("chatQueue.accepted")).toBeNull();
  expect(draft.value).toBe("Keep this draft too");
  expect(callsFor("/messages")).toHaveLength(1);
  expect(callsFor("/cancel")).toHaveLength(0);
});

test("Send immediately exposes Stop and a deferred receipt cancels only its original Run", async () => {
  const user = userEvent.setup(), accepted = deferred<unknown>();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path.endsWith("/messages") ? accepted.promise
    : path.endsWith("/cancel") ? Promise.resolve({ agentRunId: "original-run", status: "queued", disposition: "requested" }) : initial(path, options));
  await mountConversation();
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Synthetic original input");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  const stop = screen.getByRole("button", { name: "appRoute.stop" });
  expect((stop as HTMLButtonElement).disabled).toBe(false);
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  await user.click(stop);
  expect(callsFor("/cancel")).toHaveLength(0);
  expect(screen.queryByRole("status")).toBeNull();
  await act(async () => { accepted.resolve(receiptFor(callsFor("/messages")[0][1])); });
  await waitFor(() => expect(callsFor("/cancel")).toHaveLength(1));
  expect(callsFor("/cancel")[0][0]).toBe("/api/sessions/session/agent-runs/original-run/cancel");
  expect(callsFor("/messages")).toHaveLength(1);
  expect(screen.queryByRole("status")).toBeNull();
});

test("repeated mouse and Space activation during cancellation keeps one request and the original compact controls", async () => {
  const user = userEvent.setup(), cancellation = deferred<unknown>();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path.endsWith("/messages") ? Promise.resolve(receiptFor(options))
    : path.endsWith("/cancel") ? cancellation.promise : initial(path, options));
  await mountConversation();
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Synthetic original input");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "appRoute.stop" })).not.toBeNull());
  const stop = screen.getByRole("button", { name: "appRoute.stop" });
  await user.click(stop);
  await waitFor(() => expect(callsFor("/cancel")).toHaveLength(1));
  await user.click(stop); stop.focus(); await user.keyboard(" ");
  expect(callsFor("/cancel")).toHaveLength(1);
  expect((stop as HTMLButtonElement).disabled).toBe(false);
  expect(stop.getAttribute("aria-busy")).toBe("true");
  expect(screen.queryByRole("status")).toBeNull();
  await act(async () => { cancellation.resolve({ agentRunId: "original-run", status: "queued", disposition: "requested" }); });
  expect(callsFor("/messages")).toHaveLength(1);
  expect(screen.queryByRole("status")).toBeNull();
});

test("a failed checkpoint without a Core message ends the pending submission while retaining its input", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path.endsWith("/messages") ? Promise.resolve(receiptFor(options)) : initial(path, options));
  await mountConversation();
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Synthetic original input");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "appRoute.stop" })).not.toBeNull());
  await sendCheckpoint("failed");
  const transcript = screen.getByRole("region", { name: "Synthetic transcript" });
  await waitFor(() => expect(transcript.getAttribute("data-running")).toBe("false"));
  const pending = screen.getByText("Synthetic original input");
  expect(pending.getAttribute("data-submission-status")).toBe("failed");
  expect(pending.getAttribute("data-completed-at")).toBe(String(Date.parse("2026-10-23T00:00:01Z")));
  expect(callsFor("/messages")).toHaveLength(1);
  expect(callsFor("/cancel")).toHaveLength(0);
});

test("workspace preservation stays out of the transcript when reopening after a failed run", async () => {
  await mountConversation();
  await sendCheckpoint("failed");
  const subscription = fixture.subscriptions.findLast(item => item.sessionId === "session" && !item.signal.aborted)!;
  await act(async () => subscription.controller.acceptWithBackpressure({ cursor: null, item: {
    schema: "workspace.presentation.v1", workspaceId: "workspace", sessionId: "session", kind: "activity",
    agentRunId: "original-run", sourceHighWater: "0", activity: "preserving",
  } }));
  expect(screen.getByRole("region", { name: "Synthetic transcript" }).getAttribute("data-activity")).toBeNull();
});

test.each([
  [409, "session_workspace_preservation_pending", "appRoute.workspacePreservationPending"],
  [409, "session_workspace_preservation_blocked", "appRoute.workspacePreservationBlocked"],
  [413, "upload_body_too_large", "appRoute.attachmentTooLarge"],
  [429, "upload_capacity_exhausted", "appRoute.sendingTemporarilyUnavailable"],
] as const)("a definite %i rejection restores the draft and keeps the failure visible until acceptance", async (status, code, feedback) => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  const operationIds: string[] = [];
  const acceptRetry = deferred<void>();
  fixture.request.mockImplementation(async (path, options) => {
    if (!path.endsWith("/messages")) return initial(path, options);
    operationIds.push(JSON.parse(String(options?.body)).operationId);
    if (operationIds.length === 1) throw new ApiError(code, status);
    await acceptRetry.promise;
    return receiptFor(options);
  });
  await mountConversation();
  const composer = screen.getByRole("textbox", { name: "appRoute.message" });
  await user.type(composer, "My unsent message");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  await waitFor(() => expect(composer).toHaveProperty("value", "My unsent message"));
  const transcript = screen.getByRole("region", { name: "Synthetic transcript" });
  expect(transcript.getAttribute("data-running")).toBe("false");
  expect(within(transcript).queryByText("My unsent message")).toBeNull();
  expect(within(transcript).getByRole("status").textContent).toBe("appRoute.messageNotSent");
  if (feedback) {
    const form = composer.closest("form")!;
    expect(within(form).getByRole("alert").textContent).toBe(feedback);
  } else {
    expect(screen.queryByRole("alert")).toBeNull();
  }
  expect(screen.queryByRole("button", { name: "appRoute.stop" })).toBeNull();
  expect(operationIds).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  await waitFor(() => expect(operationIds).toHaveLength(2));
  expect(within(transcript).getByRole("status").textContent).toBe("appRoute.messageNotSent");
  expect(operationIds[1]).not.toBe(operationIds[0]);
  await act(async () => acceptRetry.resolve());
  await waitFor(() => expect(within(transcript).queryByRole("status")).toBeNull());
});

test("a lost 500 submit response keeps its receipt identity without claiming the message was sent", async () => {
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  let operationId = "";
  const lookups: string[] = [];
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/messages")) {
      operationId = JSON.parse(String(options?.body)).operationId;
      throw new ApiError("request_failed:500", 500);
    }
    if (path.includes("/operations/submitMessage/")) {
      lookups.push(path.split("/").at(-1)!);
      throw new ApiError("operation_not_found", 404);
    }
    return initial(path, options);
  });
  await mountConversation();
  const composer = screen.getByRole("textbox", { name: "appRoute.message" });
  await user.type(composer, "Draft with unknown delivery");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  const form = composer.closest("form")!;
  expect((await within(form).findByRole("alert")).textContent).toContain("operations.deliveryUnconfirmed");
  expect(composer).toHaveProperty("value", "Draft with unknown delivery");
  const transcript = screen.getByRole("region", { name: "Synthetic transcript" });
  expect(transcript.getAttribute("data-running")).toBe("false");
  expect(within(transcript).queryByText("Draft with unknown delivery")).toBeNull();
  expect(within(transcript).queryByRole("status")).toBeNull();
  expect(lookups).toEqual([operationId]);
  expect(callsFor("/messages")).toHaveLength(1);
});



test("a retained Session displays its original history and continues with the user selected model", async () => {
  const user = userEvent.setup(), navigation = deferred<unknown>();
  window.history.replaceState({}, "", "/w/workspace/sessions/session");
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path === "/api/workspaces/workspace/sessions" ? navigation.promise
    : path.endsWith("/messages") ? Promise.resolve(receiptFor(options)) : initial(path, options));
  await mountConversation(row, { ...page, sourceHighWater: "1", resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "1" }], blocks: [{
    blockId: "original-history", blockRevision: "1", orderKey: { sourceSequence: "1", ordinal: 0 },
    body: { kind: "userText", content: { inlineContent: "Original retained Session history", sourceRef: null } },
  }] }, true);
  expect(screen.getByText("Original retained Session history")).not.toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fixture.subscriptions.every(item => item.sessionId === "session")).toBe(true);
  await act(async () => { navigation.resolve({ sessions: [row] }); });
  const historyLink = screen.getByRole("link", { name: /^Synthetic/ });
  expect(historyLink.getAttribute("href")).toBe("/w/workspace/sessions/session");
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Continue this original Session");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  const [path, options] = callsFor("/messages")[0];
  const body = JSON.parse(String(options?.body));
  expect(path).toBe("/api/workspaces/workspace/sessions/session/messages");
  expect(body).not.toHaveProperty("agentId");
  expect(body.modelConfigRef).toBe("model");
  expect(body.thinkingMode).toBeUndefined();
  expect(screen.getByText("Original retained Session history")).not.toBeNull();
});

test("a new Session submits the model and thinking mode chosen by its user", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  const user = userEvent.setup();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path === "/api/models?workspaceId=workspace"
    ? Promise.resolve({ models: [
      { id: "model", providerId: "provider", modelName: "model", displayName: "Synthetic model", thinkingModes: [] },
      { id: "alternate", providerId: "provider", modelName: "alternate", displayName: "Alternate model", thinkingModes: ["low", "high"] },
    ] })
    : path.endsWith("/messages") ? Promise.resolve(receiptFor(options)) : initial(path, options));
  render(<MemoryRouter><AppPageContent workspaceDraft={false} location={{ search: "?new=1", state: null }} modelsVersion={0} onSessionAccepted={() => {}} /></MemoryRouter>);
  const modelPicker = await screen.findByRole("button", { name: "appRoute.aiModel" });
  await waitFor(() => expect(modelPicker.textContent).toContain("appRoute.selectModel"));
  expect((modelPicker as HTMLButtonElement).disabled).toBe(false);
  await user.click(modelPicker);
  await user.click(await screen.findByRole("menuitemradio", { name: "Alternate model" }));
  expect(modelPicker.textContent).toContain("Alternate model");
  expect(modelPicker.textContent).toContain("High");
  await user.click(modelPicker);
  (await screen.findByRole("menuitem", { name: /Effort/ })).focus();
  await user.keyboard("{ArrowRight}");
  (await screen.findByRole("menuitemradio", { name: "Low" })).focus();
  await user.keyboard("{Enter}");
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Use my selected model");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  const [path, options] = callsFor("/messages")[0];
  const body = JSON.parse(String(options?.body));
  expect(path).toBe("/api/workspaces/workspace/sessions/new/messages");
  expect(body).not.toHaveProperty("agentId");
  expect(body.modelConfigRef).toBe("alternate");
  expect(body.thinkingMode).toBe("low");
});

test("sending immediately after opening a Session targets that Session while navigation data is pending", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  const user = userEvent.setup(), navigation = deferred<unknown>(), accepted = deferred<unknown>();
  window.history.replaceState({}, "", "/w/workspace/app");
  const initial = fixture.request.getMockImplementation()!;
  render(<MemoryRouter initialEntries={["/w/workspace/app"]}><WorkspaceChatLayout /></MemoryRouter>);
  await chooseModel();
  const oldSession = await screen.findByRole("link", { name: /^Synthetic/ });
  fixture.request.mockImplementation((path, options) => path === "/api/workspaces/workspace/sessions" ? navigation.promise
    : path.endsWith("/messages") ? accepted.promise : initial(path, options));
  fixture.selectedSession = row;
  await user.click(oldSession);
  await waitFor(() => expect(fixture.subscriptions.some(item => item.sessionId === "session" && !item.signal.aborted)).toBe(true));
  const subscription = fixture.subscriptions.findLast(item => item.sessionId === "session" && !item.signal.aborted)!;
  await act(async () => {
    await subscription.controller.acceptWithBackpressure({ cursor: null, item: {
      schema: "workspace.presentation.v1", workspaceId: "workspace",  sessionId: "session", kind: "snapshot", page,
    } });
  });
  await user.type(screen.getByRole("textbox", { name: "appRoute.message" }), "Continue the Session I just opened");
  await user.click(screen.getByRole("button", { name: "appRoute.send" }));
  await waitFor(() => expect(callsFor("/messages")).toHaveLength(1));
  expect(callsFor("/messages")[0][0]).toBe("/api/workspaces/workspace/sessions/session/messages");
});


test("Stop blocks responses while cancelling and a late question cannot reopen the card", async () => {
  const user = userEvent.setup();
  const cancellation = deferred<unknown>();
  const initial = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation((path, options) => path.endsWith("/cancel") ? cancellation.promise : initial(path, options));
  fixture.activeRun = { agentRunId: "original-run", status: "running", streamCursor: "0" };
  await mountConversation();
  await sendCheckpoint("running");
  const subscription = fixture.subscriptions.findLast(item => item.sessionId === "session" && !item.signal.aborted)!;
  const ask = () => act(async () => {
    await subscription.controller.acceptWithBackpressure({ cursor: null, item: {
      schema: "workspace.presentation.v1", workspaceId: "workspace", sessionId: "session", kind: "question",
      agentRunId: "original-run", sourceHighWater: "0", question: {
        questionId: "question", continuationId: "continuation", turnId: "later-turn", question: "Choose delivery", options: ["Summary", "Full"],
      },
    } });
  });
  await ask();
  expect(screen.getByRole("button", { name: /1 Summary/ })).toHaveProperty("disabled", false);
  await user.click(screen.getByRole("button", { name: "appRoute.stop" }));
  expect(screen.getByRole("button", { name: /1 Summary/ })).toHaveProperty("disabled", true);
  expect(screen.getByRole("button", { name: "sessionQuestion.skip" })).toHaveProperty("disabled", true);
  await act(async () => cancellation.resolve({ agentRunId: "original-run", status: "running", disposition: "requested" }));
  await ask();
  expect(screen.queryByRole("region", { name: "Choose delivery" })).toBeNull();
  fixture.activeRun = null;
  await sendCheckpoint("cancelled");
  await ask();
  expect(screen.queryByRole("region", { name: "Choose delivery" })).toBeNull();
  expect(callsFor("/responses")).toHaveLength(0);
});

test("restored questions from a later turn accept the original Run receipt and never leak across Session selection", async () => {
  const user = userEvent.setup();
  const originalRequest = fixture.request.getMockImplementation()!;
  fixture.request.mockImplementation(async (path, options) => {
    if (path.endsWith('/questions/question/responses')) return {
      operationId: JSON.parse(String(options?.body)).operationId, command: 'respondQuestion', status: 'accepted',
      sessionId: 'session', agentRunId: 'original-run', turnId: 'original-turn',
    };
    if (path === '/api/sessions/other') return { session: { ...row, id: 'other', title: 'Other Session' } };
    return originalRequest(path, options);
  });
  fixture.activeRun = { agentRunId: 'original-run', status: 'running', streamCursor: '0' };
  const props = { workspaceDraft: false, location: { search: '', state: null }, modelsVersion: 0, onSessionAccepted: () => {} };
  const mount = () => render(<MemoryRouter><AppPageContent {...props} initialSession={row} /></MemoryRouter>);
  let view = mount();
  const restore = async () => {
    await waitFor(() => expect(screen.queryByRole('button', { name: 'appRoute.stop' })).not.toBeNull());
    const subscription = fixture.subscriptions.findLast(item => item.sessionId === 'session' && !item.signal.aborted)!;
    await act(async () => {
      await subscription.controller.acceptWithBackpressure({ cursor: null, item: { schema: 'workspace.presentation.v1', workspaceId: 'workspace', sessionId: 'session', kind: 'snapshot', page } });
      await subscription.controller.acceptWithBackpressure({ cursor: null, item: { schema: 'workspace.presentation.v1', workspaceId: 'workspace', sessionId: 'session', kind: 'checkpoint',
        projectionGeneration: 'generation', sourceHighWater: '0', agentRun: { agentRunId: 'original-run', status: 'running', startedAt: null, completedAt: null } } });
      await subscription.controller.acceptWithBackpressure({ cursor: null, item: { schema: 'workspace.presentation.v1', workspaceId: 'workspace', sessionId: 'session', kind: 'question',
        agentRunId: 'original-run', sourceHighWater: '0', question: { questionId: 'question', continuationId: 'continuation', turnId: 'later-question-turn', question: 'Choose delivery', options: ['Summary'] } } });
    });
    expect(screen.getByRole('region', { name: 'Choose delivery' })).toBeTruthy();
    return subscription;
  };
  const oldSubscription = await restore();
  view.unmount();
  view = mount();
  const currentSubscription = await restore();
  await user.click(screen.getByRole('button', { name: /1 Summary/ }));
  await waitFor(() => expect(screen.queryByRole('region', { name: 'Choose delivery' })).toBeNull());
  const responses = callsFor('/responses');
  expect(responses).toHaveLength(1);
  expect(responses[0][0]).toBe('/api/sessions/session/agent-runs/original-run/questions/question/responses');
  expect(JSON.parse(String(responses[0][1]?.body))).toMatchObject({ continuationId: 'continuation', action: 'answer', answer: '1. Summary' });
  expect(callsFor('/messages')).toHaveLength(0);
  await act(async () => currentSubscription.controller.acceptWithBackpressure({ cursor: null, item: {
    schema: 'workspace.presentation.v1', workspaceId: 'workspace', sessionId: 'session', kind: 'question', agentRunId: 'original-run', sourceHighWater: '0',
    question: { questionId: 'question', continuationId: 'next-continuation', turnId: 'next-question-turn', question: 'Choose next step', options: ['Check documents', 'Finish'] },
  } }));
  expect(screen.getByRole('region', { name: 'Choose next step' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'sessionQuestion.send' })).toHaveProperty('disabled', true);
  fixture.activeRun = null;
  view.rerender(<MemoryRouter><AppPageContent {...props} initialSession={{ ...row, id: 'other', title: 'Other Session' }} /></MemoryRouter>);
  await act(async () => oldSubscription.controller.acceptWithBackpressure({ cursor: null, item: {
    schema: 'workspace.presentation.v1', workspaceId: 'workspace', sessionId: 'session', kind: 'question', agentRunId: 'original-run', sourceHighWater: '0',
    question: { questionId: 'old-question', continuationId: 'continuation', turnId: 'original-turn', question: 'Stale question', options: [] },
  } }));
  expect(screen.queryByText('Stale question')).toBeNull();
  expect(screen.queryByText('Choose delivery')).toBeNull();
});
