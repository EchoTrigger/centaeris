import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import "../../src/globals.css";
import { i18n } from "../../src/i18n";
import { configureApi } from "../../src/api";
import { TranscriptToolOperationRegistry } from "../../src/chat/transcriptToolOperations";
import { TranscriptBlockRow, TranscriptToolGroupCard } from "../../src/chat/TranscriptBlockContent";
import { createTranscriptViewStore } from "../../src/chat/transcriptViewStore";
import { clearTranscriptContentRangeCache } from "../../src/chat/transcriptContentRanges";
import type { TranscriptBlock } from "../../src/chat/transcriptContract";

const parameters = new URLSearchParams(location.search);
configureApi({ apiBaseUrl: location.origin });
document.documentElement.dataset.theme = parameters.get("theme") ?? "light";
void i18n.changeLanguage(parameters.get("language") ?? "en");
const host = document.getElementById("host")!;
host.className = "workspaceTranscriptBlocks";
host.style.padding = "24px";
const root = createRoot(host);
const store = createTranscriptViewStore();
const encoder = new TextEncoder();
const parts = ["第一段 **完整**\n" + "中".repeat(21000), "文".repeat(21000), "结".repeat(6000) + "\n原文末尾"];
const rawReference = parts.join("");
const reference = { refId: "session-event:long:modelMarkdown", revision: "1", byteLength: String(encoder.encode(rawReference).byteLength) };
let clipboardError = false;
const copied: string[] = [];
Object.defineProperty(navigator, "clipboard", { configurable: true, value: {
  async writeText(text: string) {
    if (clipboardError) throw new DOMException("Clipboard unavailable", "NotAllowedError");
    copied.push(text);
  },
} });
const requests: { url: URL; signal: AbortSignal; resolve(value: Response): void }[] = [];
const source = (id: string, startLine: number, endLine = startLine) => ({ citationId: id, sourceUrl: `/api/citations/${id}`, inputRef: "library:guide",
  passage: { startLine, endLine, pageStart: 1, pageEnd: 1 },
  sourceToolCallId: "read-guide", displayName: "Guide.docx" });
const opened: string[] = [];
window.fetch = ((input: RequestInfo | URL, options?: RequestInit) => {
  const url = new URL(String(input), location.href);
  if (url.pathname === "/api/citations/first") return Promise.resolve(Response.json({ citation: {
    ...source("first", 3), originLabel: "Library", previewUrl: "/api/citations/first/preview", locator: { pageStart: 1, pageEnd: 1 },
  } }));
  if (!url.pathname.endsWith("/transcript/content") && !url.pathname.endsWith("/presentation/operation")) {
    throw new Error(`Unexpected request: ${url.pathname}`);
  }
  return new Promise<Response>((resolve, reject) => {
    const signal = options?.signal as AbortSignal;
    signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
    requests.push({ url, signal, resolve });
  });
}) as typeof fetch;

function block(id: string, sequence: number, body: TranscriptBlock["body"], atMs: number | null = 1791095700000): TranscriptBlock {
  return { blockId: id, blockRevision: "1", orderKey: { sourceSequence: String(sequence), ordinal: 0 }, body,
    presentation: atMs === null ? null : { sourceType: body.kind === "userText" ? "user_message" : body.kind === "notice" ? "phase_event" : "assistant_message", observedAtMs: atMs,
      agentRunId: "fixture-run", displayTarget: null, durationMs: null, operation: null } };
}
const inline = (text: string) => ({ inlineContent: text, sourceRef: null });
const initial = [
  block("user", 1, { kind: "userText", content: inline("你好") }),
  block("answer", 2, { kind: "assistantText", content: inline("**回答**\n完整原文"), status: "completed" }),
  block("stage", 3, { kind: "notice", noticeType: "review", content: inline("阶段总结 **原文**[[cite:S201]]"), status: "running" }),
  block("reasoning", 4, { kind: "reasoning", requestId: "private-request", content: inline("内部思考不可复制"), status: "completed" }),
  block("running", 5, { kind: "assistantText", content: inline("流式未完成"), status: "running" }),
  block("no-time", 6, { kind: "assistantText", content: inline("无时间历史消息"), status: "completed" }, null),
];
function page(blocks: TranscriptBlock[], highWater = "20", olderCursor: string | null = null) {
  return { schema: "transcript.page.v1", sessionId: "fixture-session", projectionVersion: "transcript.projection.v1", projectionGeneration: "generation-1",
    sourceHighWater: highWater, blocks, olderCursor, hasOlder: olderCursor !== null, resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: highWater }] };
}
let epoch = store.openTail(page(initial));
function render() { flushSync(() => root.render(<StrictMode>{store.getListSnapshot().blockIds.map(id => <TranscriptBlockRow key={id} store={store} blockId={id} />)}</StrictMode>)); }
render();

function row(id: string) { return host.querySelector<HTMLElement>(`[data-block-id="${id}"]`)!; }
function resolve(index: number, failure = false) {
  const request = requests[index];
  if (failure) { request.resolve(Response.json({ error: "forbidden" }, { status: 403 })); return; }
  const start = request.url.searchParams.get("offset")!;
  let offset = 0;
  const content = parts.find(part => { if (String(offset) === start) return true; offset += encoder.encode(part).byteLength; return false; });
  if (content === undefined) throw new Error(`Unknown offset ${start}`);
  const end = Number(start) + encoder.encode(content).byteLength;
  request.resolve(Response.json({ schema: "transcript.content.range.v1", sessionId: "fixture-session", projectionVersion: "transcript.projection.v1",
    projectionGeneration: "generation-1", refId: reference.refId, revision: "1", byteLength: reference.byteLength,
    startOffset: start, endOffset: String(end), content, hasMore: end < Number(reference.byteLength) }));
}
const write = { toolName: "write", callId: "write", resultState: "successWithOutput", status: "ok",
  path: "workspace/notes.txt", added: 101, removed: 0 };
const result = { kind: "result" as const, toolName: write.toolName, callId: write.callId, resultState: write.resultState,
  sourceEventId: "write-event", previewTruncated: false, normalizedInput: null };
Object.assign(window, { messageActionsFixture: {
  opened,
  citedAnswer() {
    store.openTail(page([block("cited", 1, { kind: "assistantText", status: "completed",
      content: inline("The first chapter covers setup[[cite:S201]]. More details follow[[cite:S403,S201]] [[cite:S404]]\n[[cite:S405]].") })]));
    flushSync(() => root.render(<TranscriptBlockRow store={store} blockId="cited" answerSources={{
      onShowCitation(citation) { opened.push(citation.citationId); },
      sources: [
        { citation: source("first", 3), reference: { ref: "S201", number: 1, citationId: "first" } },
        { citation: source("second", 4, 5), reference: { ref: "S403", number: 2, citationId: "second" } },
        { citation: source("overlap", 5, 6), reference: { ref: "S404", number: 3, citationId: "overlap" } },
        { citation: source("later", 8), reference: { ref: "S405", number: 4, citationId: "later" } },
      ],
    }} />));
  },
  change() {
    const operations = new TranscriptToolOperationRegistry();
    store.openTail(page([block("write", 1, {
      kind: "tool", callId: write.callId, toolName: write.toolName, summary: "write", status: "completed",
      summaryRef: null, outputRef: null,
    })]));
    operations.applyPresentationDetail({ ...result, operations: [{ ...write, diffDeferred: true, created: true }] });
    flushSync(() => root.render(<TranscriptToolGroupCard key="change" store={store} blockIds={["write"]}
      reveal toolOperations={operations} />));
  },
  resolveChange() {
    const diffPreview = "--- /dev/null\n+++ workspace/notes.txt\n@@ -0,0 +1,101 @@\n"
      + "+a long line for the change preview\n".repeat(100) + "+last line\n";
    requests.at(-1)!.resolve(Response.json({ ...result, operations: [{ ...write, diffPreview }] }));
  },
  activity(state: "initial" | "reading" | "thinking" | "done") {
    const operations = new TranscriptToolOperationRegistry();
    const file = "workspace/" + "LongFilename".repeat(12) + ".tsx";
    const reading = state === "reading";
    const blocks = state === "initial" ? [] : [block("read", 1, {
      kind: "tool", callId: "call", toolName: "read", summary: "read", status: reading ? "running" : "completed",
      summaryRef: null, outputRef: null,
    })];
    store.openTail(page(blocks));
    operations.applyPresentationDetail({ kind: "call", callId: "call", toolName: "read", normalizedInput: { path: file },
      resultState: null, operations: [], previewTruncated: false, sourceEventId: "call-event" });
    if (!reading) operations.applyPresentationDetail({ kind: "result", callId: "call", toolName: "read", normalizedInput: null,
      resultState: "successWithOutput", previewTruncated: false, sourceEventId: "result-event",
      operations: [{ callId: "call", toolName: "read", status: "completed", resultState: "successWithOutput",
        path: file, startLine: 7, endLine: 9, totalLines: 10 }] });
    flushSync(() => root.render(<TranscriptToolGroupCard store={store} blockIds={blocks.map(item => item.blockId)}
      active={state !== "done"} activity={state === "thinking" ? "thinking" : "working"}
      startedAtMs={Date.now() - 65000} toolOperations={operations} />));
  },
  ready: true, row, copied, requests, rawReference, parts, resolve,
  messages() {
    store.openTail(page([
      block("timed", 1, { kind: "userText", content: inline("Hi") }),
      block("untimed", 2, { kind: "userText", content: inline("Hi") }, null),
      block("attachment", 3, { kind: "userText", content: inline(""), attachmentRefs: ["link-1"] }, null),
      block("lengthy", 4, { kind: "userText", content: inline("example".repeat(50)) }),
    ]));
    flushSync(() => root.render(<StrictMode>{store.getListSnapshot().blockIds.map(id =>
      <TranscriptBlockRow key={id} store={store} blockId={id}
        userAttachments={id === "attachment" ? <span>notes.txt</span> : null} />)}</StrictMode>));
  },
  clipboardFailure(value: boolean) { clipboardError = value; },
  completeRunning() {
    const next = { ...initial[4], blockRevision: "2", body: { kind: "assistantText", content: inline("流式完成 **完整回答**"), status: "completed" } };
    flushSync(() => store.applyPatchPage({ schema: "transcript.patch.page.v1", sessionId: "fixture-session", projectionVersion: "transcript.projection.v1", projectionGeneration: "generation-1",
      throughSourceHighWater: "21", patches: [{ schema: "transcript.patch.v1", sessionId: "fixture-session", projectionVersion: "transcript.projection.v1", projectionGeneration: "generation-1",
        sourceHighWater: "21", streamId: "workspace-transcript.v1", appliedCursor: "21", upserts: [next], removals: [] }], nextSourceHighWater: "21", hasMore: false }, epoch));
  },
  loadHistory() { flushSync(() => store.prependPage(page([block("history", 0, { kind: "assistantText", content: inline("较早 **历史原文**"), status: "completed" }, 1791009300000)]), epoch)); render(); },
  reference() { clearTranscriptContentRangeCache(); epoch = store.openTail(page([block("long", 1, { kind: "assistantText", content: { inlineContent: null, sourceRef: reference }, status: "completed" })])); render(); },
  replace() { flushSync(() => { store.clear(); }); render(); },
} });
