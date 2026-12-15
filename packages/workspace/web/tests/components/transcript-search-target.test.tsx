// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { TranscriptBlockList } from "../../src/chat/TranscriptBlockList";
import { createTranscriptViewStore } from "../../src/chat/transcriptViewStore";
import { useTranscriptSearchTarget } from "../../src/chat/useTranscriptSearchTarget";
import type { createWorkspaceTranscriptTransport } from "../../src/chat/transcriptTransport";

vi.mock("../../src/i18n", () => ({ useTranslation: () => ({ t: (key: string) => key, i18n: { language: "en" } }) }));
vi.mock("../../src/chat/useTranscriptCitations", () => ({ useTranscriptCitations: () => ({ bindings: new Map(), error: false }) }));
vi.mock("../../src/chat/useTranscriptTurnMetadata", () => ({ useTranscriptTurnMetadata: () => ({ times: new Map() }) }));

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("CSS", { escape: (value: string) => value });
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

function page() {
  return { schema: "transcript.page.v1", sessionId: "session", projectionVersion: "transcript.projection.v1",
    projectionGeneration: "generation", sourceHighWater: "1000", olderCursor: null, hasOlder: false,
    resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "1000" }], blocks: [
      { blockId: "user", blockRevision: "1", orderKey: { sourceSequence: "1", ordinal: 0 }, body: { kind: "userText", content: { inlineContent: "权限问题", sourceRef: null } } },
      { blockId: "stage", blockRevision: "1", orderKey: { sourceSequence: "2", ordinal: 0 }, body: { kind: "notice", noticeType: "model_process_summary", status: "running", content: { inlineContent: "正在核对 **权限** 和 `权限`，见 [权限说明](/help)。", sourceRef: null } } },
      { blockId: "answer", blockRevision: "1", orderKey: { sourceSequence: "3", ordinal: 0 }, body: { kind: "assistantText", status: "completed", content: { inlineContent: "最终权限答复", sourceRef: null } } },
    ] };
}

test("attachment-only input and pending or restored supplements each render their own files", () => {
  const store = createTranscriptViewStore();
  const initial = page();
  const text = { inlineContent: "", sourceRef: null };
  const original = { ...initial.blocks[0], body: { kind: "userText", attachmentRefs: ["original.txt"], content: text } };
  const received = { ...initial.blocks[1], blockId: "message:turn:supplement:photo",
    presentation: { agentRunId: "run", sourceType: "event", observedAtMs: 1, displayTarget: null, durationMs: null, operation: null },
    body: { kind: "notice", noticeType: "turn_supplement", status: "completed", attachmentRefs: ["photo.png"], content: text } };
  store.openTail({ ...initial, blocks: [original, received] });
  render(<TranscriptBlockList store={store} sessionId="session" loadingHistory={false} loadingOlderHistory={false}
    onLoadOlderHistory={async () => {}} pendingSupplements={[
      { supplementId: "photo", agentRunId: "run", sessionId: "session", text: "", attachmentRefs: ["photo.png"] },
      { supplementId: "notes", agentRunId: "run", sessionId: "session", text: "Read this", attachmentRefs: ["notes.txt"] },
    ]}
    renderUserAttachments={(_, message) => message?.attachmentRefs?.map(ref => <span key={ref}>{ref}</span>)} />);
  expect(screen.getAllByText("original.txt")).toHaveLength(1);
  expect(screen.getAllByText("photo.png")).toHaveLength(1);
  expect(screen.getAllByText("chatQueue.accepted")).toHaveLength(1);
  const block = (id: string) => within(document.querySelector<HTMLElement>(`[data-block-id="${id}"]`)!);
  expect(block("message:turn:supplement:photo").getByText("photo.png")).toBeTruthy();
  expect(block("message:turn:supplement:photo").queryByRole("button")).toBeNull();
  expect(block("pending:supplement:run:notes").getByText("chatQueue.accepted")).toBeTruthy();
  expect(block("pending:supplement:run:notes").getByText("notes.txt")).toBeTruthy();
  expect(block("pending:supplement:run:notes").getByText("Read this")).toBeTruthy();
});

test("accepted supplements stay before the next queued message and the running indicator", () => {
  const store = createTranscriptViewStore();
  const initial = page();
  store.openTail({ ...initial, blocks: [initial.blocks[0]] });
  const pending = { supplementId: "now", agentRunId: "run", sessionId: "session", text: "Current instruction", attachmentRefs: [] };
  const props = { store, sessionId: "session", loadingHistory: false, loadingOlderHistory: false,
    onLoadOlderHistory: async () => {}, pendingSupplements: [pending], running: true, activity: "thinking" as const };
  const view = render(<TranscriptBlockList {...props} />);
  const expectBeforeStatus = (text: string) => {
    const status = screen.getByRole("status", { name: "Thinking" });
    expect(screen.getByText(text).compareDocumentPosition(status) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  };
  expectBeforeStatus("Current instruction");
  view.rerender(<TranscriptBlockList {...props} queuedMessages={[{
    id: "later", text: "Next instruction", state: "queued", attachmentRefs: [], sourceIds: [],
    modelId: "model", thinkingMode: "low", waitForRunId: "run",
  }]} />);
  expect(screen.getByText("Current instruction").compareDocumentPosition(screen.getByText("Next instruction")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expectBeforeStatus("Next instruction");
});

test("pending history reserves the conversation without substituting loading or empty text", () => {
  const store = createTranscriptViewStore();
  const props = { store, sessionId: "session", loadingHistory: true, loadingOlderHistory: false,
    onLoadOlderHistory: async () => {}, emptyState: <p>Authoritative empty conversation</p> };
  const view = render(<TranscriptBlockList {...props} />);
  const region = screen.getByRole("region", { name: "virtualAgentRunList.conversationMessages" });
  expect(region.getAttribute("aria-busy")).toBe("true");
  expect(region.textContent).toBe("");
  view.rerender(<TranscriptBlockList {...props} loadingHistory={false} />);
  expect(region.getAttribute("aria-busy")).toBe("false");
  expect(screen.getByText("Authoritative empty conversation")).toBeTruthy();
});

test("an inline stage hit highlights only the hit block and pauses latest reading", async () => {
  const store = createTranscriptViewStore();
  store.openTail(page());
  const reading = vi.fn();
  const returnLatest = vi.fn();
  const view = render(<TranscriptBlockList store={store} sessionId="session" loadingHistory={false} loadingOlderHistory={false}
    onLoadOlderHistory={async () => {}} onReadingLatestChange={reading}
    searchTarget={{ blockId: "stage", query: "权限", onReturnLatest: returnLatest }} />);
  const target = view.container.querySelector<HTMLElement>('[data-block-id="stage"]')!;
  await waitFor(() => expect(document.activeElement).toBe(target));
  expect(within(target).getAllByText("权限", { selector: "mark" })).toHaveLength(3);
  expect(within(target).getByRole("link", { name: "权限说明" }).getAttribute("href")).toBe("/help");
  expect(view.container.querySelector('[data-block-id="answer"] mark')).toBeNull();
  expect(screen.queryByRole("button", { expanded: true })).toBeNull();
  expect(reading.mock.calls.every(([, latest]) => latest === false)).toBe(true);
  screen.getByRole("button", { name: "virtualAgentRunList.jumpToLatest" }).focus();
  const retried = createTranscriptViewStore();
  retried.openTail(page());
  view.rerender(<TranscriptBlockList store={retried} sessionId="session" loadingHistory={false} loadingOlderHistory={false}
    onLoadOlderHistory={async () => {}} onReadingLatestChange={reading}
    searchTarget={{ blockId: "stage", query: "权限", onReturnLatest: returnLatest }} />);
  await waitFor(() => expect(document.activeElement).toBe(view.container.querySelector('[data-block-id="stage"]')));
  await userEvent.click(screen.getByRole("button", { name: "virtualAgentRunList.jumpToLatest" }));
  expect(returnLatest).toHaveBeenCalledOnce();
});

test("a late target response does not replace a newer target window", async () => {
  let oldSignal!: AbortSignal;
  let finishOld!: (value: unknown) => void;
  const transport = { loadTarget: vi.fn((_session: string, event: string, signal: AbortSignal) => {
    if (event === "old") { oldSignal = signal; return new Promise(resolve => { finishOld = resolve; }); }
    return Promise.resolve({ page: page(), targetBlockId: "answer" });
  }) } as unknown as ReturnType<typeof createWorkspaceTranscriptTransport>;
  function Target({ event }: { event: string }) {
    const target = useTranscriptSearchTarget("session", event, transport);
    return <span>{target.blockId || "loading"}</span>;
  }
  const view = render(<Target event="old" />);
  view.rerender(<Target event="new" />);
  await screen.findByText("answer");
  expect(oldSignal.aborted).toBe(true);
  finishOld({ page: page(), targetBlockId: "stage" });
  await waitFor(() => expect(screen.queryByText("stage")).toBeNull());
});
