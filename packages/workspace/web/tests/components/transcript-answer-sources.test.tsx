// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { configureApi } from "../../src/api";
import { changeLanguage } from "../../src/i18n";
import { TranscriptBlockList } from "../../src/chat/TranscriptBlockList";
import type { CitationLocator } from "../../src/chat/citationDetail";
import type { TranscriptBlock } from "../../src/chat/transcriptContract";
import { createTranscriptViewStore } from "../../src/chat/transcriptViewStore";

vi.mock("../../src/chat/MarkdownContent", () => ({ MarkdownContent: ({ text }: { text: string }) => <p>{text}</p> }));
vi.mock("../../src/chat/useTranscriptTurnMetadata", () => ({ useTranscriptTurnMetadata: () => new Map() }));

beforeEach(async () => {
  configureApi({ apiBaseUrl: "https://example.test" });
  await changeLanguage("en");
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const reference = (id: string, call = "shared-call") => ({
  citationId: `citation:${id}`, inputRef: "library:document", displayName: `${id}.docx`,
  sourceToolCallId: call, sourceUrl: `/api/citations/citation:${id}`,
});

const runSnapshot = (sessionId: string, agentRunId: string, citations: ReturnType<typeof reference>[]) => ({
  schema: "workspace.citations.v1", sessionId, agentRunId, throughSequence: 8, citations,
});

const detailResponse = (row: ReturnType<typeof reference>, locator: CitationLocator) => Response.json({ citation: {
  ...row, originLabel: "Operations", locator, previewUrl: `${row.sourceUrl}/preview`, downloadUrl: "/api/library/current/download",
} });

function block(sequence: string, body: TranscriptBlock["body"], agentRunId: string | null = "run"): TranscriptBlock {
  return { blockId: sequence, blockRevision: "1", orderKey: { sourceSequence: sequence, ordinal: 0 }, body,
    presentation: { agentRunId, sourceType: "event", observedAtMs: 1, displayTarget: null, durationMs: null, operation: null } };
}

const user = block("1", { kind: "userText", content: { inlineContent: "Question", sourceRef: null } });
const tool = block("2", { kind: "tool", callId: "shared-call", toolName: "read_material", status: "completed", summary: "Read material", summaryRef: null, outputRef: null });
const answer = (runId: string | null = "run") => block("3", { kind: "assistantText", status: "completed", content: { inlineContent: "Final answer", sourceRef: null } }, runId);

function chat(sessionId: string, blocks: TranscriptBlock[], hasOlder = false, available = true) {
  const store = createTranscriptViewStore();
  store.openTail({ schema: "transcript.page.v1", sessionId, projectionVersion: "transcript.projection.v1",
    projectionGeneration: "generation", sourceHighWater: "8", olderCursor: hasOlder ? "older" : null, hasOlder,
    resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "8" }], blocks });
  const show = vi.fn();
  return { show, view: <TranscriptBlockList store={store} sessionId={sessionId} loadingHistory={false} loadingOlderHistory={false}
    onLoadOlderHistory={async () => {}} answerPreviewAvailable={available} onShowCitation={show} /> };
}

test("verified rows load on expansion, retain locator and origin, and survive another row's failure", async () => {
  const first = reference("Cedar");
  const second = reference("Maple");
  const mismatch = reference("Different-run");
  const hiddenTool = block("6", tool.body, "other-run");
  let mapleAvailable = false;
  const requests = vi.fn(async (input: string) => {
    const { pathname } = new URL(input);
    if (pathname.endsWith("transcript/citations")) return Response.json({ sessionId: "session", bindings: [
      { sourceSequence: "2", sourceToolCallId: first.sourceToolCallId, snapshot: runSnapshot("session", "run", [first, second]) },
      { sourceSequence: "6", sourceToolCallId: first.sourceToolCallId, snapshot: runSnapshot("session", "other-run", [mismatch]) },
    ] });
    if (pathname === first.sourceUrl) return detailResponse(first, { kind: "textSpan", pageStart: 1, pageEnd: 1, startByte: 9, endByte: 15, startLine: 5, endLine: 7 });
    if (pathname === second.sourceUrl && mapleAvailable) return detailResponse(second, { pageStart: 3, pageEnd: 4 });
    return Response.json({ error: "citation_not_found" }, { status: 404 });
  });
  vi.stubGlobal("fetch", requests);
  const fixture = chat("session", [user, tool, answer(), hiddenTool]);
  render(fixture.view);
  const disclosure = await screen.findByRole("button", { name: "Consulted materials", expanded: false });
  expect(screen.getByText("Final answer").compareDocumentPosition(disclosure) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(requests).toHaveBeenCalledTimes(1);
  const userInteraction = userEvent.setup();
  await userInteraction.click(disclosure);
  const row = await screen.findByRole("button", { name: "Cedar.docx", description: "Operations · Page 1 · Lines 5–7" });
  await screen.findByText("Material unavailable");
  expect(requests).toHaveBeenCalledTimes(3);
  expect(screen.queryByText("Different-run.docx")).toBeNull();
  await userInteraction.click(row);
  expect(fixture.show).toHaveBeenCalledWith(first, { elementId: row.id }, expect.objectContaining({ previewUrl: `${first.sourceUrl}/preview` }));
  expect(fixture.show.mock.calls[0][2]).not.toHaveProperty("downloadUrl");

  mapleAvailable = true;
  await userInteraction.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("button", { name: "Maple.docx", description: "Operations · Pages 3–4" });
  expect(screen.getByRole("button", { name: /Cedar\.docx/ })).toBe(row);
  expect(requests).toHaveBeenCalledTimes(4);
});

test("a leading partial answer uses its committed run and cancels detail reads when changing sessions", async () => {
  const row = reference("Older", "older-call");
  let outstanding: AbortSignal | undefined;
  let finish: (value: Response) => void = () => {};
  const requests = vi.fn(async (input: string, options: RequestInit) => {
    const { pathname } = new URL(input);
    if (pathname === "/api/sessions/partial/agent-runs/run/citations") return Response.json(runSnapshot("partial", "run", [row]));
    if (pathname === row.sourceUrl) {
      outstanding = options.signal ?? undefined;
      return new Promise<Response>(resolve => { finish = resolve; });
    }
    throw new Error(`Unexpected request ${pathname}`);
  });
  vi.stubGlobal("fetch", requests);
  const view = render(chat("without-run", [answer(null)], true).view);
  expect(screen.queryByRole("button", { name: "Consulted materials" })).toBeNull();
  expect(requests).not.toHaveBeenCalled();
  view.rerender(chat("partial", [answer()], true).view);
  await userEvent.click(await screen.findByRole("button", { name: "Consulted materials" }));
  await waitFor(() => expect(outstanding?.aborted).toBe(false));
  view.rerender(chat("another", [answer()], true, false).view);
  expect(outstanding?.aborted).toBe(true);
  await act(async () => finish(detailResponse(row, { startLine: 3, endLine: 3 })));
  expect(screen.queryByRole("button", { name: "Consulted materials" })).toBeNull();
  expect(requests).toHaveBeenCalledTimes(2);
});

test("a failed partial-run snapshot can be retried without reopening the conversation", async () => {
  const row = reference("Older", "older-call");
  const path = "https://example.test/api/sessions/partial/agent-runs/run/citations";
  const requests = vi.fn().mockResolvedValueOnce(Response.json({ error: "internal_error" }, { status: 500 }))
    .mockResolvedValueOnce(Response.json(runSnapshot("partial", "run", [row])));
  vi.stubGlobal("fetch", requests);
  render(chat("partial", [answer()], true).view);

  const retry = await screen.findByRole("button", { name: "Retry" });
  expect(screen.queryByRole("button", { name: "Consulted materials" })).toBeNull();
  await userEvent.click(retry);
  await screen.findByRole("button", { name: "Consulted materials", expanded: false });
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(requests.mock.calls.map(([input]) => input)).toEqual([path, path]);
});
