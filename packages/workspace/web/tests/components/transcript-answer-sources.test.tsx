// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { configureApi } from "../../src/api";
import { attachmentCanPreview, attachmentPreviewUrl, attachmentDownloadUrl } from "../../src/chat/attachments.mjs";
import { readCitationDetail } from "../../src/chat/citationDetail";
import { changeLanguage } from "../../src/i18n";
import { TranscriptBlockList } from "../../src/chat/TranscriptBlockList";
import { CitationLocationPicker } from "../../src/chat/CitationLocationPicker";
import type { CitationLocator } from "../../src/chat/citationDetail";
import type { TranscriptBlock } from "../../src/chat/transcriptContract";
import { createTranscriptViewStore } from "../../src/chat/transcriptViewStore";

vi.mock("../../src/chat/MarkdownContent", () => ({ MarkdownContent: ({ text }: { text: string }) => <p>{text}</p> }));
vi.mock("../../src/chat/useTranscriptTurnMetadata", () => ({ useTranscriptTurnMetadata: () => ({ times: new Map() }) }));

beforeEach(async () => {
  configureApi({ apiBaseUrl: "https://example.test" });
  await changeLanguage("en");
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const reference = (id: string, call = "shared-call") => ({
  citationId: `citation:${id}`, inputRef: `library:${id}`, displayName: `${id}.docx`,
  sourceToolCallId: call, sourceUrl: `/api/citations/citation:${id}`,
});

const runSnapshot = (sessionId: string, agentRunId: string, citations: ReturnType<typeof reference>[]) => ({
  schema: "workspace.citations.v1", sessionId, agentRunId, throughSequence: 8, citations,
});

const detailResponse = (row: ReturnType<typeof reference>, locator: CitationLocator) => Response.json({ citation: {
  ...row, originLabel: "Operations", locator, previewUrl: `${row.sourceUrl}/preview`, downloadUrl: `${row.sourceUrl}/download`,
} });

test("file previews and downloads keep the original attachment or citation identity", async () => {
  const link = { id: "link:1", assetKind: "userLibraryObject", displayName: "data.json", contentType: "application/json",
    asset: { id: "file" } };
  expect(attachmentCanPreview(link)).toBe(true);
  expect(attachmentPreviewUrl(link)).toBe("https://example.test/api/library/file/preview?attachmentId=link%3A1");
  expect(attachmentDownloadUrl(link)).toBe("https://example.test/api/library/file/download?attachmentId=link%3A1");
  const row = reference("pinned");
  const signal = new AbortController().signal;
  vi.stubGlobal("fetch", vi.fn(async () => detailResponse(row, { startLine: 1, endLine: 2 })));
  expect((await readCitationDetail(row, signal, { includeDownload: true })).downloadUrl).toBe(`${row.sourceUrl}/download`);
  for (const downloadUrl of ["/api/citations/another/download", "/api/library/current/download"]) {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ citation: {
      ...row, originLabel: "Library", locator: { startLine: 1, endLine: 2 }, previewUrl: `${row.sourceUrl}/preview`, downloadUrl,
    } })));
    expect((await readCitationDetail(row, signal, { includeDownload: true })).downloadUrl).toBeUndefined();
  }
});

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

test("answer attachments are listed without disclosure and retain verified positions through a retry", async () => {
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
  const attachments = await screen.findByRole("region", { name: "Attachments" });
  expect(screen.getByText("Final answer").compareDocumentPosition(attachments) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Attachments" })).toBeNull();
  const userInteraction = userEvent.setup();
  const row = await screen.findByRole("button", { name: "Cedar.docx", description: "Operations · Page 1 · Lines 5–7" });
  const unavailable = await screen.findByRole("button", { name: "Maple.docx", description: "Material unavailable" });
  expect((unavailable as HTMLButtonElement).disabled).toBe(true);
  expect(requests).toHaveBeenCalledTimes(3);
  expect(screen.queryByText("Different-run.docx")).toBeNull();
  await userInteraction.click(row);
  expect(fixture.show).toHaveBeenCalledWith(first, { elementId: row.id }, expect.objectContaining({ previewUrl: `${first.sourceUrl}/preview` }), [first]);
  expect(fixture.show.mock.calls[0][2]).not.toHaveProperty("downloadUrl");

  mapleAvailable = true;
  await userInteraction.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("button", { name: "Maple.docx", description: "Operations · Pages 3–4" });
  expect(screen.getByRole("button", { name: /Cedar\.docx/ })).toBe(row);
  expect(requests).toHaveBeenCalledTimes(4);
});

test("answer cards use the first verified location per version, not per citation or filename", async () => {
  const first = reference("Guide");
  const next = { ...reference("second-location"), inputRef: first.inputRef, displayName: first.displayName };
  const later = { ...reference("third-location"), inputRef: first.inputRef, displayName: first.displayName };
  const otherVersion = { ...reference("second-version"), displayName: first.displayName };
  const requests = vi.fn(async (input: string) => {
    const { pathname } = new URL(input);
    if (pathname.endsWith("transcript/citations")) return Response.json({ sessionId: "session", bindings: [
      { sourceSequence: "2", sourceToolCallId: first.sourceToolCallId, snapshot: runSnapshot("session", "run", [first, next, later, otherVersion]) },
    ] });
    if (pathname === next.sourceUrl) return detailResponse(next, { pageStart: 2, pageEnd: 2 });
    if (pathname === otherVersion.sourceUrl) return detailResponse(otherVersion, { pageStart: 1, pageEnd: 1 });
    return Response.json({ error: "citation_not_found" }, { status: 404 });
  });
  vi.stubGlobal("fetch", requests);
  const fixture = chat("session", [user, tool, answer()]);
  render(fixture.view);
  const row = await screen.findByRole("button", { name: "Guide.docx", description: "Operations · Page 2" });
  await screen.findByRole("button", { name: "Guide.docx", description: "Operations · Page 1" });
  expect(screen.getAllByRole("button", { name: "Guide.docx" })).toHaveLength(2);
  expect(requests).toHaveBeenCalledTimes(4);
  await userEvent.click(row);
  expect(fixture.show).toHaveBeenCalledWith(next, { elementId: row.id }, expect.objectContaining({ previewUrl: `${next.sourceUrl}/preview` }), [first, next, later]);
});

test("the original preview lists each verified location once and can retry a missing location", async () => {
  const first = reference("Guide");
  const peer = (id: string) => ({ ...reference(id), inputRef: first.inputRef, displayName: first.displayName });
  const duplicate = peer("duplicate");
  const next = peer("next");
  const retry = peer("retry");
  const locator = { pageStart: 1, pageEnd: 1 };
  let available = false;
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    const { pathname } = new URL(input);
    if (pathname === duplicate.sourceUrl) return detailResponse(duplicate, { pageEnd: 1, pageStart: 1 });
    if (pathname === next.sourceUrl) return detailResponse(next, { startLine: 9, endLine: 12 });
    if (pathname === retry.sourceUrl && available) return detailResponse(retry, { pageStart: 3, pageEnd: 4 });
    return Response.json({ error: "citation_not_found" }, { status: 404 });
  }));
  const change = vi.fn();
  render(<CitationLocationPicker currentId={first.citationId} onChange={change} navigation={{
    citations: [first, duplicate, next, retry], allowDownload: false,
    initial: { citation: first, detail: { displayName: first.displayName, originLabel: "Operations", locator, previewUrl: `${first.sourceUrl}/preview` } },
  }} />);
  const picker = screen.getByRole("combobox", { name: "Citation location" });
  await screen.findByRole("option", { name: "Lines 9–12" });
  expect(screen.getAllByRole("option").map(option => option.textContent)).toEqual(["Page 1", "Lines 9–12"]);
  await userEvent.selectOptions(picker, next.citationId);
  expect(change).toHaveBeenCalledWith(next);
  available = true;
  await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
  await screen.findByRole("option", { name: "Pages 3–4" });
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
  expect(screen.queryByRole("region", { name: "Attachments" })).toBeNull();
  expect(requests).not.toHaveBeenCalled();
  view.rerender(chat("partial", [answer()], true).view);
  await screen.findByRole("region", { name: "Attachments" });
  await waitFor(() => expect(outstanding?.aborted).toBe(false));
  view.rerender(chat("another", [answer()], true, false).view);
  expect(outstanding?.aborted).toBe(true);
  await act(async () => finish(detailResponse(row, { startLine: 3, endLine: 3 })));
  expect(screen.queryByRole("region", { name: "Attachments" })).toBeNull();
  expect(requests).toHaveBeenCalledTimes(2);
});

test("a failed partial-run snapshot can be retried without reopening the conversation", async () => {
  const row = reference("Older", "older-call");
  const path = "https://example.test/api/sessions/partial/agent-runs/run/citations";
  const requests = vi.fn().mockResolvedValueOnce(Response.json({ error: "internal_error" }, { status: 500 }))
    .mockResolvedValueOnce(Response.json(runSnapshot("partial", "run", [row])))
    .mockResolvedValueOnce(detailResponse(row, { startLine: 3, endLine: 3 }));
  vi.stubGlobal("fetch", requests);
  render(chat("partial", [answer()], true).view);

  const retry = await screen.findByRole("button", { name: "Retry" });
  expect(screen.queryByRole("region", { name: "Attachments" })).toBeNull();
  await userEvent.click(retry);
  await screen.findByRole("region", { name: "Attachments" });
  await screen.findByRole("button", { name: "Older.docx", description: "Operations · Line 3" });
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(requests.mock.calls.map(([input]) => input)).toEqual([path, path, `https://example.test${row.sourceUrl}`]);
});
