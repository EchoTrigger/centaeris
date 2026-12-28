// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { configureApi } from "../../src/api";
import { attachmentCanPreview, attachmentPreviewUrl, attachmentDownloadUrl } from "../../src/chat/attachments.mjs";
import { readCitationDetail, readCitationPassage, readInlinePassage, type PreviewLine } from "../../src/chat/citationDetail";
import { CitationPassagePreview } from "../../src/components/CitationPassagePreview";
import { changeLanguage } from "../../src/i18n";
import { TranscriptBlockList } from "../../src/chat/TranscriptBlockList";
import { TranscriptLiveTail } from "../../src/chat/TranscriptBlockContent";
import { CitationLocationPicker } from "../../src/chat/CitationLocationPicker";
import type { CitationPassage } from "../../src/chat/citationSnapshot";
import type { CitationLocator } from "../../src/chat/citationDetail";
import type { TranscriptBlock } from "../../src/chat/transcriptContract";
import { createTranscriptViewStore } from "../../src/chat/transcriptViewStore";

const readRange = vi.hoisted(() => vi.fn());
vi.mock(import("../../src/chat/transcriptContentRanges"), async load => ({ ...await load(), loadTranscriptContentRange: readRange }));
vi.mock("../../src/chat/useTranscriptTurnMetadata", () => ({ useTranscriptTurnMetadata: () => ({ times: new Map() }) }));

beforeEach(async () => {
  configureApi({ apiBaseUrl: "https://example.test" });
  await changeLanguage("en");
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const reference = (id: string, call = "shared-call", passage: CitationPassage | null = null) => ({
  passage,
  citationId: `citation:${id}`, inputRef: `library:${id}`, displayName: `${id}.docx`,
  sourceToolCallId: call, sourceUrl: `/api/citations/citation:${id}`,
});

const runSnapshot = (sessionId: string, agentRunId: string, citations: ReturnType<typeof reference>[]) => ({
  schema: "workspace.citations.v3", answer: null, sessionId, agentRunId, throughSequence: 8, citations,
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
  const shared = { ...link, assetKind: "sourceObject" };
  expect(attachmentDownloadUrl(shared)).toBe("https://example.test/api/source-objects/file/download?attachmentId=link%3A1");
  for (const file of [link, shared]) {
    for (const displayName of ["table.xlsx", "file.docx"]) {
      expect(attachmentPreviewUrl({ ...file, displayName })).toBe(
        `https://example.test/api/office-preview/${file.assetKind}/file?lang=en&attachmentId=link%3A1`,
      );
    }
  }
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

test("answer links open exact locations and only selected file versions appear below the answer", async () => {
  const first = reference("Guide", "shared-call", { pageStart: 4, pageEnd: 4, startLine: 12, endLine: 14 });
  const next = { ...reference("other-page", "shared-call", { pageStart: 4, pageEnd: 4, startLine: 14, endLine: 15 }),
    inputRef: first.inputRef, displayName: first.displayName };
  const unused = reference("Unused");
  const snapshot = { ...runSnapshot("session", "run", [unused, next, first]), answer: { sourceSequence: "3", references: [
    { ref: "S403", citationId: first.citationId, number: 1 }, { ref: "S201", citationId: next.citationId, number: 2 },
  ] } };
  const requests = vi.fn(async (input: string) => {
    const { pathname } = new URL(input);
    if (pathname.endsWith("transcript/citations")) return Response.json({ sessionId: "session", bindings: [
      { sourceSequence: "2", sourceToolCallId: first.sourceToolCallId, snapshot },
    ] });
    if (pathname === first.sourceUrl) return detailResponse(first, { pageStart: 4, pageEnd: 4 });
    throw new Error(`Unexpected request ${pathname}`);
  });
  vi.stubGlobal("fetch", requests);
  const raw = "**Result**[[cite:S403,S201]] again[[cite:S403]] invalid[[cite:S201, S403]][[cite:S099]][[cite:S500]][[cite:**S201**]].";
  const response = block("3", { ...answer().body, content: { inlineContent: raw, sourceRef: null } });
  const fixture = chat("session", [user, tool, response]);
  const interaction = userEvent.setup();
  const { container } = render(fixture.view);
  await screen.findByRole("button", { name: "Guide.docx", description: "Operations" });
  expect(screen.queryByRole("button", { name: "Unused.docx" })).toBeNull();
  expect(container.textContent).not.toContain("[[cite:");
  expect(screen.getAllByRole("button", { name: /Guide\.docx · Page/ }).map(button => button.textContent)).toEqual([
    "Guide · Page 4 · Lines 12–15", "Guide · Page 4 · Lines 12–14",
  ]);
  const location = screen.getByRole("button", { name: "Guide.docx · Page 4 · Lines 12–15" });
  location.focus();
  await interaction.keyboard("{Enter}");
  expect(fixture.show).toHaveBeenCalledWith(first, { elementId: location.id, inline: true,
    range: { citations: [first, next], passage: { ...first.passage, endLine: 15 } } });
  expect(requests).toHaveBeenCalledTimes(2);
  await interaction.click(screen.getByRole("button", { name: "Copy answer" }));
  expect(await navigator.clipboard.readText()).toBe("**Result** again invalid.");
});

test("adjacent markers share a filename and merge only contiguous ranges within each page and version", async () => {
  const ranges = [[5, 104, 104], [6, 115, 118], [6, 118, 120], [6, 121, 124], [6, 125, 128], [6, 129, 136],
    [7, 143, 147], [7, 148, 149], [7, 151, 153], [7, 154, 156], [7, 157, 159]];
  const citations = ranges.map(([page, startLine, endLine], i) => ({
    ...reference(String(i), "shared-call", { pageStart: page, pageEnd: page, startLine, endLine }),
    displayName: "Guide.docx", inputRef: i === 10 ? "other-version" : "guide",
  }));
  const references = citations.map(({ citationId }, i) => ({ ref: "S" + (i + 1), number: i + 1, citationId }));
  const snapshot = { ...runSnapshot("session", "run", citations), answer: { sourceSequence: "3", references } };
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    const { pathname } = new URL(input);
    if (pathname.endsWith("transcript/citations")) return Response.json({ sessionId: "session", bindings: [
      { sourceSequence: "2", sourceToolCallId: "shared-call", snapshot },
    ] });
    const source = citations.find(item => item.sourceUrl + "/passage" === pathname);
    if (source?.passage) {
      const { startLine, endLine } = source.passage;
      const lines = Array.from({ length: endLine - startLine + 3 }, (_, i) => {
        const number = startLine + i - 1;
        const selected = number >= startLine && number <= endLine;
        return { number, text: String(number), highlightStart: selected ? 0 : null, highlightEnd: selected ? 3 : null };
      });
      return Response.json({ citationId: source.citationId, lines });
    }
    const row = citations.find(item => item.sourceUrl === pathname);
    if (!row) throw new Error(pathname);
    return detailResponse(row, { startLine: row.passage!.startLine, endLine: row.passage!.endLine });
  }));
  const raw = "Plan[[cite:S1]]\n[[cite:S2]]  \n[[cite:S3,S4,S5]][[cite:S6]] [[cite:S7,S8,S9,S10,S10,S11]]\n\n- Next[[cite:S10]]";
  const response = block("3", { ...answer().body, content: { inlineContent: raw, sourceRef: null } });
  const fixture = chat("session", [user, tool, response]);
  render(fixture.view);
  const links = await screen.findAllByRole("button", { name: /Guide\.docx · Page/ });
  expect(links.map(link => link.textContent)).toEqual([
    "Guide · Page 5 · Line 104", "Page 6 · Lines 115–136", "Page 7 · Lines 143–149", "Lines 151–156",
    "Guide · Page 7 · Lines 157–159", "Guide · Page 7 · Lines 154–156",
  ]);
  await userEvent.click(links[1]);
  const [citation, origin] = fixture.show.mock.calls[0];
  const preview = await readInlinePassage(citation, new AbortController().signal, origin.range);
  expect(preview.lines.map(line => line.number)).toEqual(Array.from({ length: 24 }, (_, i) => i + 114));
  render(<CitationPassagePreview title="Guide" {...preview} />);
  const article = screen.getByRole("article", { name: "Page 6 · Lines 115–136" });
  expect(Array.from(article.querySelectorAll("mark"), mark => mark.textContent).join("")).toBe(
    Array.from({ length: 22 }, (_, i) => String(115 + i)).join(""));
});

test("passages reflow wrapped text without visible line numbers while highlighting only the selected clause", async () => {
  const lines: PreviewLine[] = [
    { number: 190, text: "园区受理相关", highlights: [[0, 6]] },
    { number: 191, text: "申请。办理时间为工作日。", highlights: [[0, 3]] },
    { number: 192, text: "请携带证件。", highlights: [] },
  ];
  const passage = { pageStart: 8, pageEnd: 8, startLine: 190, endLine: 191 };
  const view = render(<CitationPassagePreview title="办理指南" passage={passage} lines={lines} />);
  const highlights = () => Array.from(view.container.querySelectorAll("mark"), mark => mark.textContent).join("");
  expect(screen.getByRole("article", { name: "Page 8 · Lines 190–191" }).textContent).toBe(lines.map(row => row.text).join(""));
  const paragraphs = screen.getAllByRole("paragraph");
  expect(paragraphs.map(row => row.textContent)).toEqual([lines[0].text + lines[1].text, lines[2].text]);
  expect(highlights()).toBe("园区受理相关申请。");
  view.rerender(<CitationPassagePreview title="办理指南" passage={{ ...passage, startLine: 191 }} lines={[
    { ...lines[0], highlights: [] },
    { ...lines[1], highlights: [[3, lines[1].text.length]] }, lines[2],
  ]} />);
  expect(highlights()).toBe("办理时间为工作日。");
});

test("merged previews render overlapping context once and keep uncited characters unmarked", async () => {
  const passage = { startLine: 118, endLine: 118, pageStart: 6, pageEnd: 6 };
  const offsets = [[4, 7], [0, 2], [1, 3], [0, 2]];
  const citations = offsets.map((_, i) => ({
    ...reference(String(i), "read", passage), inputRef: "guide",
  }));
  const fetch = vi.fn(async (input: string) => {
    const i = citations.findIndex(item => new URL(input).pathname === item.sourceUrl + "/passage");
    const [highlightStart, highlightEnd] = offsets[i];
    return Response.json({ citationId: citations[i].citationId, lines: [
      { number: 117, text: "before", highlightStart: null, highlightEnd: null },
      { number: 118, text: "abc def", highlightStart, highlightEnd },
    ] });
  });
  vi.stubGlobal("fetch", fetch);
  const preview = await readInlinePassage(citations[0], new AbortController().signal, { passage, citations });
  render(<CitationPassagePreview title="Guide" {...preview} />);
  const article = screen.getByRole("article", { name: "Page 6 · Line 118" });
  expect(article.textContent).toBe("beforeabc def");
  expect(Array.from(article.querySelectorAll("mark"), mark => mark.textContent).join("")).toBe("abcdef");
  expect(fetch).toHaveBeenCalledTimes(4);
});

test("passage reads require the bound identity, ordered lines and UTF-16 boundaries", async () => {
  const citation = reference("Guide", "read", { pageStart: null, pageEnd: null, startLine: 8, endLine: 8 });
  const line = { number: 8, text: "📄内容", highlightStart: 2, highlightEnd: 4 };
  const body = { citationId: citation.citationId, lines: [line] };
  const read = (value: unknown) => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json(value)));
    return readCitationPassage(citation, new AbortController().signal);
  };
  expect(await read(body)).toEqual(body.lines);
  for (const bad of [{ ...body, extra: true }, { ...body, citationId: "unrelated" }, { ...body, lines: [] },
    { ...body, lines: [line, line] }, ...[{ highlightStart: 1 }, { number: 9 }, { highlightEnd: 5 },
      { highlightStart: null }, { highlightStart: 4 }, { unknown: true }].map(change => ({ ...body, lines: [{ ...line, ...change }] }))]) {
    await expect(read(bad)).rejects.toThrow();
  }
});

test("a referenced partial answer binds to the committed event and keeps code examples literal", async () => {
  const citation = reference("Maple");
  const raw = "Text[[cite:S201]] and `[[cite:S201]]`\n\n~~~\n[[cite:S201]]\n~~~";
  const sourceRef = { refId: "session-event:answer", revision: "1", byteLength: String(raw.length) };
  readRange.mockImplementation(async (_identity, offset) => {
    const end = offset === "0" ? 9 : raw.length;
    return { content: raw.slice(Number(offset), end), hasMore: end < raw.length, startOffset: offset, endOffset: String(end) };
  });
  const response = block("3", { ...answer().body, content: { inlineContent: null, sourceRef } });
  const requests = vi.fn(async (input: string) => new URL(input).pathname === citation.sourceUrl
    ? detailResponse(citation, { startLine: 1, endLine: 2 })
    : Response.json({ ...runSnapshot("partial", "run", [citation, reference("unused")]),
      answer: { sourceSequence: "3", references: [{ ref: "S201", citationId: citation.citationId, number: 1 }] } }));
  vi.stubGlobal("fetch", requests);
  const interaction = userEvent.setup();
  const { container } = render(chat("partial", [response], true).view);
  const link = await screen.findByText("Maple");
  expect(link.closest("button")?.textContent).toBe("Maple");
  expect(container.textContent?.match(/\[\[cite:S201\]\]/g)).toHaveLength(2);
  expect(screen.queryByText("unused.docx")).toBeNull();
  await interaction.click(screen.getByRole("button", { name: "Copy answer" }));
  expect(await navigator.clipboard.readText()).toBe(raw.replace("[[cite:S201]]", ""));
});

test("an unselected tool source never becomes an answer attachment while loading or after refresh", async () => {
  const row = reference("Unselected");
  const snapshot = { ...runSnapshot("session", "run", [row]), answer: { sourceSequence: "3", references: [] } };
  const response = block("3", { ...answer().body, content: { inlineContent: "Result[[cite:S201]].", sourceRef: null } });
  let finish!: (result: Response) => void;
  const requests = vi.fn(() => new Promise<Response>(resolve => { finish = resolve; }));
  vi.stubGlobal("fetch", requests);
  const { container } = render(chat("session", [user, tool, response]).view);
  await waitFor(() => expect(requests).toHaveBeenCalledTimes(1));
  expect(screen.getByText("Result.")).toBeTruthy();
  await act(async () => finish(Response.json({ sessionId: "session", bindings: [
    { sourceSequence: "2", sourceToolCallId: row.sourceToolCallId, snapshot },
  ] })));
  expect(requests).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("region", { name: "Attachments" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(container.textContent).not.toContain("[[cite:");
  expect(screen.queryByRole("button", { name: /Unselected/ })).toBeNull();
});

test("streamed marker prefixes stay hidden, while user text and user copy stay literal", async () => {
  const raw = "[[cite:S201,S403]]";
  const interaction = userEvent.setup();
  for (let i = 1; i <= raw.length; i++) {
    const live = { messageId: "answer", turnId: "turn", afterSourceHighWater: "0", revision: i,
      text: "Result" + raw.slice(0, i), reasoning: null };
    const view = render(<TranscriptLiveTail live={live} />);
    expect(view.container.textContent).toBe("Result");
    view.unmount();
  }
  render(chat("session", [block("1", { ...user.body, content: { inlineContent: raw, sourceRef: null } })]).view);
  expect(screen.getByText(raw)).toBeTruthy();
  await interaction.click(screen.getByRole("button", { name: "Copy" }));
  expect(await navigator.clipboard.readText()).toBe(raw);
});

test("answer attachments omit coarse ranges and retain verified files through a retry", async () => {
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
  const row = await screen.findByRole("button", { name: "Cedar.docx", description: "Operations" });
  const unavailable = await screen.findByRole("button", { name: "Maple.docx", description: "Material unavailable" });
  expect((unavailable as HTMLButtonElement).disabled).toBe(true);
  expect(requests).toHaveBeenCalledTimes(3);
  expect(screen.queryByText("Different-run.docx")).toBeNull();
  await userInteraction.click(row);
  expect(fixture.show).toHaveBeenCalledWith(first, { elementId: row.id }, expect.objectContaining({ previewUrl: `${first.sourceUrl}/preview` }), [first]);
  expect(fixture.show.mock.calls[0][2]).not.toHaveProperty("downloadUrl");

  mapleAvailable = true;
  await userInteraction.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("button", { name: "Maple.docx", description: "Operations" });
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
  await waitFor(() => expect(screen.getAllByRole("button", { name: "Guide.docx", description: "Operations" })).toHaveLength(2));
  const [row] = screen.getAllByRole("button", { name: "Guide.docx" });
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
  await screen.findByRole("button", { name: "Older.docx", description: "Operations" });
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(requests.mock.calls.map(([input]) => input)).toEqual([path, path, `https://example.test${row.sourceUrl}`]);
});
