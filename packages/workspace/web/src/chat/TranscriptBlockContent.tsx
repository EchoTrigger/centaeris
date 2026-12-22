import { AnimatedDisclosure } from "./AnimatedDisclosure";
import { TranscriptSearchQuery, HighlightedTranscriptText } from "./TranscriptSearchHighlight";
import type { CitationSummary } from "./citationSnapshot";
import type { ShowCitation } from "./citationDetail";
import { groupCitationFiles } from "./citationFiles";
import type { CitationBindings } from "./transcriptCitations";
import { TranscriptAnswerSources } from "./TranscriptAnswerSources";
import { AnswerCitations, type AnswerSources } from "./AnswerCitations";
import {
  memo,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import {
  ChevronRight,
  CircleAlert,
  FileText,
} from "lucide-react";
import { useTranslation } from "../i18n";
import { apiUrl } from "../api";
import { isRetryableModelFailure, modelFailureDetail } from "../modelErrors";
import { MarkdownContent } from "./MarkdownContent";
import { CodeBlock } from "./markdown/CodeBlock";
import { ToolCodePreview, toolLanguage } from "./ToolCodePreview";
import { DeferredDiff, operationDetailPath, type DiffSource } from "./DeferredDiff";
import { TranscriptActivity, type TranscriptActivityState } from "./TranscriptActivity";
import { TranscriptContentReader } from "./transcriptContentReader";
import { loadTranscriptContentRange } from "./transcriptContentRanges";
import { TranscriptReferencedContent } from "./TranscriptReferencedContent";
import { TranscriptMessageMeta } from "./TranscriptMessageMeta";
import { formatCompletedActivity, isSuccessfulOperation, TOOL_ACTIONS } from "./toolGroupTitle";
import type { TranscriptContentRef } from "./transcriptContract";
import type { TranscriptToolOperationRegistry } from "./transcriptToolOperations";
import type { TranscriptLiveOverlay, TranscriptViewStore } from "./transcriptViewStore";
import { SessionSubagentProgress, SessionSubagentTags } from "./SessionSubagentPresentation";
import { matchedSubagentWait, type SessionSubagent } from "./sessionSubagents";
export function TranscriptFailureNotice({ blockId, message, onRetry }: Readonly<{ blockId?: string; message: string; onRetry?(): void }>) {
  const { t } = useTranslation();
  const reference = /\r?\n(?:request|trace)[ _-]?id:[ \t]*\S+$/i.exec(message);
  return <div className="workspaceTranscriptBlock workspaceRunError" data-block-id={blockId} role="status">
    <div className="workspaceRunErrorBody">
      <span className="workspaceRunErrorIcon" aria-hidden="true"><CircleAlert /></span>
      <div className="workspaceRunErrorText">
        {reference ? message.slice(0, reference.index) : message}
        {reference && <span className="workspaceRunErrorReference">{reference[0]}</span>}
      </div>
    </div>
    {onRetry ? <button type="button" className="secondary workspaceRunRetry" onClick={onRetry}>{t("agentChat.retry")}</button> : null}
  </div>;
}

function useTranscriptIdentity(store: TranscriptViewStore) {
  const subscribe = useCallback((listener: () => void) => store.subscribeList(listener), [store]);
  const snapshot = useCallback(() => store.getListSnapshot(), [store]);
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}

function useTranscriptBlock(store: TranscriptViewStore, blockId: string) {
  const subscribe = useCallback(
    (listener: () => void) => store.subscribeBlock(blockId, listener),
    [blockId, store],
  );
  const snapshot = useCallback(() => store.getBlockSnapshot(blockId), [blockId, store]);
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}

function useTranscriptViewEpoch(store: TranscriptViewStore) {
  const snapshot = useCallback(() => store.getListSnapshot().viewEpoch, [store]);
  return useSyncExternalStore(store.subscribeList, snapshot, snapshot);
}

function contentText(content: unknown) {
  if (typeof content !== "object" || content === null || !("inlineContent" in content)) return null;
  return typeof content.inlineContent === "string" ? content.inlineContent : null;
}

function contentReference(value: unknown): TranscriptContentRef | null {
  if (typeof value !== "object" || value === null) return null;
  const reference = value as Record<string, unknown>;
  if (typeof reference.refId !== "string"
    || typeof reference.revision !== "string"
    || typeof reference.byteLength !== "string") return null;
  return reference as TranscriptContentRef;
}

function opObject(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null ? value as Record<string, unknown> : null;
}

function opText(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function textSource(body: Record<string, unknown>) {
  const content = body.content;
  return {
    text: contentText(content),
    reference: contentReference((content as { sourceRef?: unknown } | undefined)?.sourceRef),
  };
}

function ReferencedContent({ store, reference, mode = "markdown", allowVisuals = false }: Readonly<{
  store: TranscriptViewStore; reference: TranscriptContentRef; mode?: "markdown" | "plain"; allowVisuals?: boolean;
}>) {
  const identity = useTranscriptIdentity(store);
  useSyncExternalStore(store.subscribePresentationContent, store.getPresentationContentVersion, store.getPresentationContentVersion);
  const { t } = useTranslation();
  const pushed = store.getPresentationContentSnapshot(reference);
  const live = useSyncExternalStore(store.subscribeLive, store.getLiveSnapshot, store.getLiveSnapshot);
  const sameReference = (blockId: string) => {
    const body = store.getBlockSnapshot(blockId)?.body;
    const candidate = body ? textSource(body).reference : null;
    return candidate?.refId === reference.refId && candidate.revision === reference.revision
      && candidate.byteLength === reference.byteLength;
  };
  const coveredByLive = live !== null && ((Boolean(live.text) && (sameReference(live.messageId)
    || sameReference(store.getLiveTextReplacementBlockId() ?? "")))
    || (Boolean(live.reasoning?.text) && sameReference(live.reasoning?.blockId ?? "")));
  const evicted = store.isPresentationContentEvicted(reference);
  const streamedBody = useRef<HTMLDivElement>(null);
  const retainedHeight = useRef(0);
  useLayoutEffect(() => {
    if (pushed !== null && streamedBody.current) retainedHeight.current = streamedBody.current.getBoundingClientRect().height;
  }, [pushed]);
  if (!identity.sessionId || !identity.projectionGeneration) return null;
  if (pushed !== null && !pushed.complete && coveredByLive) return null;
  if (pushed !== null) return <div ref={streamedBody}>
    {pushed.content ? (mode === "markdown" ? <MarkdownContent text={pushed.content} allowVisuals={allowVisuals} isStreaming={!pushed.complete} /> : <HighlightedTranscriptText text={pushed.content} />) : null}
    {pushed.limited ? <span role="status">{t("transcriptBlockContent.contentPreviewLimited")}</span> : null}
  </div>;
  if (evicted) return <div style={retainedHeight.current ? { minHeight: retainedHeight.current } : undefined}>
    <TranscriptReferencedContent sessionId={identity.sessionId} projectionGeneration={identity.projectionGeneration}
      reference={reference} mode={mode} allowVisuals={allowVisuals} deferUntilVisible />
  </div>;
  return <TranscriptReferencedContent
    key={`${identity.viewEpoch}:${identity.sessionId}:${identity.projectionGeneration}:${reference.refId}:${reference.revision}`}
    sessionId={identity.sessionId} projectionGeneration={identity.projectionGeneration} reference={reference} mode={mode} allowVisuals={allowVisuals}
  />;
}

function positiveInteger(value: unknown) {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? value : null;
}

type FileExcerpt = Readonly<{ startLine: number; startByte: number; endByte: number; language: string | null }>;

function fileExcerpt(operation: Record<string, unknown>, reference: TranscriptContentRef | null, path: string): FileExcerpt | undefined {
  const startLine = positiveInteger(operation.startLine);
  const startByte = operation.contentStartByte;
  const length = positiveInteger(operation.contentByteLength);
  if (!reference || reference.refId !== `tool-output:${operation.callId}` || !startLine || !length
    || typeof startByte !== "number" || !Number.isSafeInteger(startByte) || startByte < 0) return;
  const endByte = startByte + length;
  if (Number.isSafeInteger(endByte) && BigInt(endByte) <= BigInt(reference.byteLength)) {
    return { startLine, startByte, endByte, language: toolLanguage(path) };
  }
}

function TranscriptToolOutput({ store, reference, failed, excerpt, preview }: Readonly<{
  store: TranscriptViewStore; reference: TranscriptContentRef; failed: boolean; excerpt?: FileExcerpt; preview?: string;
}>) {
  const identity = useTranscriptIdentity(store);
  const { refId, revision, byteLength } = reference;
  const sessionId = identity.sessionId;
  const projectionGeneration = identity.projectionGeneration;
  const [reader, setReader] = useState<TranscriptContentReader | null>(null);

  useEffect(() => {
    if (!sessionId || !projectionGeneration) return undefined;
    const next = new TranscriptContentReader((offset, signal) =>
      loadTranscriptContentRange({ sessionId, projectionGeneration, reference: { refId, revision, byteLength } }, offset, signal));
    setReader(next);
    void next.loadMore();
    return () => { next.dispose(); };
  }, [sessionId, projectionGeneration, refId, revision, byteLength]);

  if (!reader) return preview ? <pre className="agent-tool-output-block">{preview}</pre> : null;
  return <ToolOutputBody reader={reader} failed={failed} excerpt={excerpt} preview={preview} />;
}

function ToolOutputBody({ reader, failed, excerpt, preview }: Readonly<{ reader: TranscriptContentReader; failed: boolean; excerpt?: FileExcerpt; preview?: string }>) {
  const { t } = useTranslation();
  const state = useSyncExternalStore(reader.subscribe, reader.getSnapshot, reader.getSnapshot);
  const scrollRef = useRef<HTMLDivElement>(null);
  const bytes = excerpt ? new TextEncoder().encode(state.content) : null;
  const content = excerpt && bytes ? new TextDecoder().decode(bytes.subarray(excerpt.startByte, excerpt.endByte)) : state.content;
  const hasMore = state.hasMore && (!excerpt || !bytes || bytes.length < excerpt.endByte);
  const loadedLength = state.content.length;

  useEffect(() => {
    const element = scrollRef.current;
    if (!element || !hasMore || state.loading || loadedLength === 0) return;
    if (element.scrollHeight <= element.clientHeight + 1) void reader.loadMore();
  }, [reader, loadedLength, hasMore, state.loading]);

  function handleScroll() {
    const element = scrollRef.current;
    if (!element || !hasMore || state.loading) return;
    if (element.scrollHeight - element.clientHeight - element.scrollTop <= 24) void reader.loadMore();
  }

  return (
    <div className="workspaceToolOutput">
      <div ref={scrollRef} className={`workspaceToolOutputScroll${failed ? " isError" : ""}`} onScroll={handleScroll}>
        {excerpt && content && content.length <= 32768
          ? <ToolCodePreview content={content} language={excerpt.language} startLine={excerpt.startLine} />
          : excerpt && content ? <div className="toolLargeExcerpt">
            <pre aria-hidden="true">{content.replace(/\r?\n$/, "").split("\n").map((_, i) => excerpt.startLine + i).join("\n")}</pre>
            <pre>{content}</pre>
          </div> : <pre>{content || preview}</pre>}
      </div>
      {state.unavailable ? <span className="workspaceToolOutputStatus isError" role="alert">
        {t("transcriptBlockContent.unableToLoadContent")}
      </span> : null}
    </div>
  );
}

function pathName(path: string) {
  return path.split(/[\\/]/).filter(Boolean).at(-1) ?? path;
}

function toolMetadata(toolName: string, operation: Record<string, unknown>) {
  const start = positiveInteger(operation.startLine);
  const end = positiveInteger(operation.endLine);
  const matchCount = operation.matchCount;
  const range = toolName === "read" && start && end && end >= start ? `(${start}–${end})` : "";
  const matches = toolName === "grep" && typeof matchCount === "number" && Number.isSafeInteger(matchCount) && matchCount >= 0
    ? `${matchCount} ${matchCount === 1 ? "match" : "matches"}` : "";
  return range || (matches ? `· ${matches}` : "");
}

function mutationVerb(name: string, operation?: Record<string, unknown>) {
  if (name !== "write") return undefined;
  if (operation?.diffDeferred === true) return operation.created ? "Created" : "Edited";
  if (typeof operation?.diffPreview !== "string") return undefined;
  if (operation.diffPreview.startsWith("--- /dev/null\n")) return "Created";
  return operation.diffPreview.startsWith("--- ") ? "Edited" : undefined;
}

function ChangeCounts({ operations }: { operations: readonly Record<string, unknown>[] }) {
  let added = 0, removed = 0;
  for (const op of operations) {
    if (op.toolName !== "write" && op.toolName !== "edit") continue;
    added += positiveInteger(op.added) ?? 0;
    removed += positiveInteger(op.removed) ?? 0;
  }
  if (!added && !removed) return null;
  return <span className="toolChangeCounts">
    {added > 0 && <span>+{added}</span>}
    {added > 0 && removed > 0 ? " " : null}
    {removed > 0 && <span className="toolRemovedCount">−{removed}</span>}
  </span>;
}

export type ToolDisplayStatus = "running" | "completed" | "failed" | "interrupted" | "unconfirmed";

function ToolCitationFiles({ citations, onShowCitation }: { citations: readonly CitationSummary[]; onShowCitation: ShowCitation }) {
  const { t } = useTranslation();
  const id = useId();
  return <ul className="workspaceToolCitationFiles" aria-label={t("transcriptBlockContent.toolSources")}>
    {groupCitationFiles(citations).map(file => {
      const [first] = file;
      const elementId = `${id}-${first.citationId}`;
      return <li key={first.inputRef}>
        <button type="button" id={elementId} onClick={() => onShowCitation(first, { elementId }, undefined, file)}>
          <FileText aria-hidden="true" /><span>{first.displayName}</span>
        </button>
      </li>;
    })}
  </ul>;
}

export function TranscriptToolNode({ store, call, operation, outputRef, status, sources, sourceName, diffSource }: Readonly<{
  call: Record<string, unknown>;
  operation: Record<string, unknown>;
  status: ToolDisplayStatus;
  sources?: ReactNode;
  sourceName?: string;
  diffSource?: DiffSource;
} & ({ store: TranscriptViewStore; outputRef: TranscriptContentRef | null } | { store?: never; outputRef: null })>) {
  const { t } = useTranslation();
  const failed = status === "failed" || status === "interrupted";
  const [expanded, setExpanded] = useState(false);
  const input = opObject(call.normalizedInput);
  const command = typeof input?.command === "string" ? input.command : "";
  const kind = opText(operation.kind) || opText(operation.toolName) || opText(call.toolName);
  const isCommand = kind === "command" || kind === "bash" || Boolean(command);
  const toolName = opText(call.toolName) || opText(operation.toolName);
  const delivery = opText(input?.delivery);
  const executionFile = toolName === "read_material" && delivery === "execution_file";
  const path = opText(operation.path) || opText(input?.path);
  const description = opText(input?.description);
  const target = (isCommand ? description || command.trim() : "") || (path && pathName(path)) || opText(operation.query) || opText(input?.query)
    || opText(input?.pattern) || opText(input?.displayName) || (toolName === "read_material" ? sourceName : "")
    || opText(call.displayTarget) || description;
  const action = TOOL_ACTIONS.get(toolName);
  const succeeded = status === "completed" && !["failed", "denied", "aborted"].includes(opText(operation.resultState));
  const completedVerb = (succeeded ? mutationVerb(toolName, operation) : undefined) ?? action?.completed;
  const verb = executionFile ? (succeeded ? "Original available for execution" : "Fetch original")
    : (status === "running" ? action?.running : completedVerb) ?? toolName;
  const metadata = toolMetadata(toolName, operation);
  const diff = typeof operation.diffPreview === "string" ? operation.diffPreview : "";
  const text = opText(operation.modelContent) || opText(operation.outputPreview);
  const commandPreview = isCommand && !operation.modelContent && outputRef ? text : undefined;
  const error = opText(operation.error);
  const excerpt = toolName === "read" && path && !failed ? fileExcerpt(operation, outputRef, path) : undefined;
  const hasDetail = Boolean((isCommand && command) || diff || diffSource || text || error || outputRef || sources);
  const Header = hasDetail ? "button" : "div";
  const summary = opText(operation.text);
  const fallback = !target && !executionFile && !["read_material", "search_materials", "list_materials"].includes(toolName) && summary !== toolName ? summary : "";
  return (
    <div className={`agent-operation-group agent-tool-node ${status}${failed ? " error" : ""}`}>
      <Header
        className="agent-operation-summary agent-tool-node-summary"
        {...(hasDetail ? { type: "button", "aria-expanded": expanded, onClick: () => setExpanded((value) => !value) } : {})}
      >
        <span className="agent-tool-node-action">
          {isCommand && description ? <span className="workspaceToolRowVerb isOnly" title={description}>{description}</span> : fallback ? <>
            {!action && verb ? <span className="workspaceToolRowVerb">{verb}</span> : null}{" "}
            <span className="workspaceToolRowTarget" title={fallback}>{fallback}</span>
          </> : <>
            <span className={`workspaceToolRowVerb${target ? "" : " isOnly"}`}>{verb}</span>
            {target ? <> <span className="workspaceToolRowTarget" title={path || target}>{target}</span></> : null}
          </>}
          {succeeded ? <> <ChangeCounts operations={[operation]} /></> : null}
          {metadata ? <> <span className="workspaceToolRowMeta">{metadata}</span></> : null}
        </span>
        {status !== "completed" ? <span className="agent-tool-node-status">{status === "running" ? "Running" : t(`transcriptTool.status.${status}`)}</span> : null}
        {hasDetail ? <ChevronRight className="workspaceToolRowChevron" aria-hidden="true" /> : null}
      </Header>
      <AnimatedDisclosure expanded={hasDetail && expanded}>
        <div className="agent-operation-body agent-tool-node-body">
          <div className="agent-tool-command-card agent-tool-detail-card">
            {isCommand && command ? <section className="agent-tool-detail-section is-command" aria-label="Command">
              <div className="agent-tool-command-viewport workspaceToolExcerpt">
                <span aria-hidden="true">$</span>
                {command.length <= 32768
                  ? <CodeBlock code={command} language="shell" streaming={false} showToolbar={false} />
                  : <pre>{command}</pre>}
              </div>
            </section> : null}
            {diff || diffSource ? <section className="workspaceToolFilePreview" aria-label="Diff">
              {path && <div className="workspaceToolFilePath">{path}</div>}
              <div className="workspaceToolOutputScroll">
                {diffSource
                  ? <DeferredDiff key={JSON.stringify([diffSource.sessionId, diffSource.eventId, diffSource.index])}
                      source={diffSource} operation={operation} path={path} />
                  : <ToolCodePreview content={diff} language={toolLanguage(path)} />}
              </div>
            </section> : null}
            {excerpt && outputRef ? <section className="workspaceToolFilePreview" aria-label={path}>
              <div className="workspaceToolFilePath">{path}</div>
              <TranscriptToolOutput store={store} reference={outputRef} failed={false} excerpt={excerpt} />
            </section> : null}
            {text || error || (outputRef && !excerpt) ? <section className="agent-tool-detail-section is-output" aria-label="Output">
              {!command && !diff && !diffSource && !excerpt ? <div className="agent-tool-detail-section-header">
                <span className="agent-tool-detail-section-title">Output</span>
              </div> : null}
              {text && !commandPreview ? <pre className={`agent-tool-output-block${failed ? " is-error" : ""}`}>{text}</pre> : null}
              {error ? <pre className="agent-tool-output-block is-error" role="alert">{error}</pre> : null}
              {outputRef && !excerpt ? <TranscriptToolOutput store={store} reference={outputRef} failed={failed} preview={commandPreview} /> : null}
            </section> : null}
            {sources}
          </div>
        </div>
      </AnimatedDisclosure>
    </div>
  );
}

function useToolOperationsSnapshot(registry: TranscriptToolOperationRegistry | undefined) {
  const subscribe = useCallback(
    (listener: () => void) => (registry ? registry.subscribe(listener) : () => {}),
    [registry],
  );
  const snapshot = useCallback(
    () => (registry ? registry.getSnapshot() : null),
    [registry],
  );
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}

export function TranscriptToolGroupCard({ store, blockIds, toolOperations, citations, onShowCitation, runEnded = false, subagents = [], progressJobs, onOpenSubagent,
  active = false, activity = "working", startedAtMs, reveal = false }: Readonly<{
  store: TranscriptViewStore;
  blockIds: readonly string[];
  citations?: CitationBindings;
  onShowCitation?: ShowCitation;
  toolOperations?: TranscriptToolOperationRegistry;
  runEnded?: boolean;
  subagents?: readonly SessionSubagent[];
  progressJobs?: readonly SessionSubagent[];
  active?: boolean;
  activity?: TranscriptActivityState;
  startedAtMs?: number;
  reveal?: boolean;
  onOpenSubagent?(agent: SessionSubagent, origin: { elementId: string }): void;
}>) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(reveal);
  useEffect(() => { if (reveal) setExpanded(true); }, [reveal]);
  const listIdentity = useTranscriptIdentity(store);
  const registrySnapshot = useToolOperationsSnapshot(toolOperations);
  const subscribeTools = useCallback((listener: () => void) => {
    const unsubscribe = blockIds.map(id => store.subscribeBlock(id, listener));
    return () => unsubscribe.forEach(stop => stop());
  }, [blockIds, store]);
  const readToolRevisions = useCallback(() => blockIds.map(id => store.getBlockSnapshot(id)?.blockRevision ?? "").join(":"), [blockIds, store]);
  useSyncExternalStore(subscribeTools, readToolRevisions, readToolRevisions);
  const entries = blockIds
    .map((blockId) => {
      const block = store.getBlockSnapshot(blockId);
      if (!block) return null;
      const body = block.body as Record<string, unknown>;
      const callId = opText(body.callId);
      const record = registrySnapshot ? registrySnapshot.records.get(callId) ?? null : null;
      return {
        body,
        sourceSequence: block.orderKey.sourceSequence,
        callId,
        call: (record?.call ?? {}) as Record<string, unknown>,
        resultState: opText(record?.result?.resultState),
        operations: (record?.operations ?? []) as readonly Record<string, unknown>[],
        outputRef: contentReference(body.outputRef),
        detailSourceEventId: record?.detailSourceEventId,
        previewTruncated: record?.previewTruncated,
        unconfirmed: (runEnded || !active) && (body.status === "running" || body.status === "queued"),
      };
    })
    .filter((entry): entry is NonNullable<typeof entry> => entry !== null);
  const groupAgents = onOpenSubagent ? subagents.filter(agent => entries.some(entry => entry.callId === agent.callId)) : [];
  const agentCalls = new Set(groupAgents.map(agent => agent.callId));
  const visibleEntries = entries.filter(entry => {
    if (agentCalls.has(entry.callId)) return false;
    if (!["task_output", "wait_agent"].includes(opText(entry.body.toolName)) || entry.body.status === "failed"
      || entry.body.status === "interrupted" || ["failed", "denied", "aborted"].includes(entry.resultState)) return true;
    const waitingFor = matchedSubagentWait(entry.call.normalizedInput, subagents);
    return !waitingFor || !onOpenSubagent || !listIdentity.blockIds.some(blockId => store.getBlockSnapshot(blockId)?.body.callId === waitingFor.callId);
  });
  const hasDetails = visibleEntries.length > 0 || groupAgents.length > 0;
  if (!hasDetails && !active) return null;
  const runningTool = activity === "working" ? entries.filter(entry => entry.body.status === "running").at(-1) : undefined;
  const single = !active && entries.length === 1 && entries[0].body.status === "completed"
    && !["failed", "denied", "aborted"].includes(entries[0].resultState) ? entries[0] : undefined;
  const current = runningTool ?? single;
  const toolName = opText(current?.body.toolName);
  const input = opObject(current?.call.normalizedInput);
  const action = TOOL_ACTIONS.get(toolName);
  const operation = single?.operations.find(op => isSuccessfulOperation(op, single.callId, toolName));
  const target = toolName === "bash" ? opText(input?.description) || opText(input?.command)
    : pathName(opText(operation?.path) || opText(input?.path)) || opText(operation?.query) || opText(input?.query)
      || opText(input?.pattern) || opText(input?.displayName);
  const verb = active ? action?.running : mutationVerb(toolName, operation) ?? action?.completed;
  const summaryLabel = verb && target && (active || (operation && single?.operations.length === 1))
    ? <>{verb} <strong>{target}</strong> {operation ? toolMetadata(toolName, operation) : null}</>
    : active ? (runningTool ? verb ?? `Running ${toolName}` : undefined)
    : formatCompletedActivity((progressJobs ? visibleEntries : entries).map(entry => ({ callId: entry.callId, status: opText(entry.body.status),
      toolName: opText(entry.body.toolName), resultState: entry.resultState, operations: entry.operations })));
  const changes = active ? [] : entries.flatMap(entry => {
    const name = opText(entry.body.toolName);
    if ((name !== "write" && name !== "edit") || entry.body.status !== "completed"
      || ["failed", "denied", "aborted"].includes(entry.resultState)) return [];
    return entry.operations.filter(op => isSuccessfulOperation(op, entry.callId, name));
  });
  const label = progressJobs || changes.length ? <>
    {progressJobs ? <SessionSubagentProgress jobs={progressJobs} /> : null}
    {progressJobs && visibleEntries.length && summaryLabel ? " · " : null}
    {!progressJobs || visibleEntries.length ? summaryLabel : null}
    {changes.length ? <ChangeCounts operations={changes} /> : null}
  </> : summaryLabel;
  return (
    <div className={`workspaceActivityGroupRecord${active ? " isActive" : ""}`}>
      <TranscriptActivity activity={activity} label={label} active={active} startedAtMs={startedAtMs} expanded={expanded}
        onToggle={hasDetails ? () => setExpanded(value => !value) : undefined} />
      <AnimatedDisclosure expanded={hasDetails && expanded}>
      <div className="workspaceActivityGroupDetails">
      {groupAgents.length && onOpenSubagent ? <SessionSubagentTags agents={groupAgents} onOpen={onOpenSubagent} /> : null}
      {visibleEntries.length ? <div className="agent-tool-node-list">
              {visibleEntries.flatMap((entry) => {
                const evidence = citations?.get(entry.sourceSequence)?.citations;
                const citationFiles = evidence ? groupCitationFiles(evidence) : [];
                const sourceName = citationFiles.length === 1 ? citationFiles[0]?.[0]?.displayName : undefined;
                const sources = evidence?.length && onShowCitation
                  ? <ToolCitationFiles citations={evidence} onShowCitation={onShowCitation} /> : undefined;
                const sourceIndex = Math.max(0, entry.operations.findIndex(operation => opText(operation.callId) === entry.callId));
                if (entry.operations.length === 0) {
                  return [
                    <TranscriptToolNode
                      store={store}
                      call={{ ...entry.call, toolName: opText(entry.body.toolName) }}
                      operation={{ callId: entry.callId, toolName: opText(entry.body.toolName), text: opText(entry.body.summary), resultState: entry.resultState }}
                      outputRef={entry.outputRef}
                      sources={sources}
                      sourceName={sourceName}
                      status={entry.unconfirmed ? "unconfirmed" : (entry.body.status === "queued" ? "running" : entry.body.status) as ToolDisplayStatus}
                      key={entry.callId}
                    />,
                  ];
                }
                return entry.operations.map((operation, index) => (
                  <TranscriptToolNode
                    store={store}
                    call={{ ...entry.call, toolName: opText(entry.body.toolName) }}
                    operation={operation}
                    diffSource={operation.diffDeferred && listIdentity.sessionId && entry.detailSourceEventId
                      ? { sessionId: listIdentity.sessionId, eventId: entry.detailSourceEventId, index } : undefined}
                    outputRef={opText(operation.callId) === entry.callId ? entry.outputRef : null}
                    sources={index === sourceIndex ? sources : undefined}
                    sourceName={index === sourceIndex ? sourceName : undefined}
                    status={entry.unconfirmed ? "unconfirmed" : (entry.body.status === "queued" ? "running" : entry.body.status) as ToolDisplayStatus}
                    key={`${entry.callId}:${opText(operation.toolName)}:${index}`}
                  />
                ));
              })}
      </div> : null}
      {listIdentity.sessionId ? entries.map(entry => entry.previewTruncated && entry.detailSourceEventId && <a key={entry.callId}
              href={apiUrl(operationDetailPath(listIdentity.sessionId as string, entry.detailSourceEventId))} download>
              {t("libraryObjectRoute.downloadFile")}
            </a>) : null}
      </div>
      </AnimatedDisclosure>
    </div>
  );
}

export const TranscriptBlockRow = memo(function TranscriptBlockRow({
  store,
  blockId,
  onRetryModel,
  searchQuery,
  answerSources,
  userAttachments,
}: Readonly<{
  store: TranscriptViewStore;
  blockId: string;
  onRetryModel?(blockId: string): void;
  searchQuery?: string;
  answerSources?: AnswerSources;
  userAttachments?: ReactNode;
}>) {
  return <TranscriptSearchQuery value={searchQuery ?? ""}><TranscriptBlockBody store={store} blockId={blockId} onRetryModel={onRetryModel}
    searchHit={searchQuery !== undefined} answerSources={answerSources} userAttachments={userAttachments} /></TranscriptSearchQuery>;
});

function TranscriptBlockBody({ store, blockId, searchHit, answerSources, userAttachments, onRetryModel }: {
  store: TranscriptViewStore; blockId: string; searchHit: boolean; answerSources?: AnswerSources; userAttachments?: ReactNode;
  onRetryModel?(blockId: string): void;
}) {
  const { t } = useTranslation();
  const block = useTranscriptBlock(store, blockId);
  const viewEpoch = useTranscriptViewEpoch(store);
  const identity = store.getListSnapshot();
  if (block === null) return null;
  const body = block.body as Record<string, unknown>;
  const kind = typeof body.kind === "string" ? body.kind : "";
  const { text, reference } = textSource(body);
  const failedRun = block.presentation?.sourceType === "agent_run_failed"
    || block.presentation?.sourceType === "agent_run_interrupted";
  if (kind === "notice" && body.noticeType === "run_boundary" && failedRun) {
    const reason = block.presentation?.reasonType;
    return <TranscriptFailureNotice blockId={block.blockId} message={modelFailureDetail(text, t, reason)}
      onRetry={onRetryModel && block.presentation?.agentRunId && isRetryableModelFailure(reason, text)
        ? () => onRetryModel(blockId) : undefined} />;
  }
  if (kind === "userText" || (kind === "notice" && body.noticeType === "turn_supplement")) {
    return (
      <div className="workspaceTranscriptBlock workspaceTranscriptUser" data-block-id={block.blockId} data-search-hit={searchHit || undefined} tabIndex={searchHit ? -1 : undefined}>
        {userAttachments}
        {text || reference ? <div className="workspaceUserMessage">
          {text !== null ? <HighlightedTranscriptText text={text} /> : (reference ? <ReferencedContent store={store} reference={reference} mode="plain" /> : null)}
        </div> : null}
        <TranscriptMessageMeta key={`${viewEpoch}:${block.blockRevision}`} user text={text} reference={reference}
          sessionId={identity.sessionId} projectionGeneration={identity.projectionGeneration} observedAtMs={block.presentation?.observedAtMs} />
      </div>
    );
  }
  if (kind === "assistantText") {
    return (
      <div className="workspaceTranscriptBlock workspaceTranscriptAssistant" data-block-id={block.blockId} data-search-hit={searchHit || undefined} tabIndex={searchHit ? -1 : undefined}>
        <div className="workspaceTerminalAnswer">
          <AnswerCitations value={answerSources ?? null}>{text === null
            ? (reference ? <ReferencedContent store={store} reference={reference} mode="markdown" allowVisuals /> : null)
            : <MarkdownContent text={text} allowVisuals isStreaming={body.status === "queued" || body.status === "running"} />}</AnswerCitations>
          {answerSources?.sources.length ? <TranscriptAnswerSources citations={answerSources.sources.map(row => row.citation)}
            onShowCitation={answerSources.onShowCitation} /> : null}
        </div>
        {body.status !== "queued" && body.status !== "running" ? <TranscriptMessageMeta key={`${viewEpoch}:${block.blockRevision}`} answer text={text} reference={reference}
          sessionId={identity.sessionId} projectionGeneration={identity.projectionGeneration} observedAtMs={block.presentation?.observedAtMs} /> : null}
      </div>
    );
  }
  if (kind === "reasoning") return null;
  return (
    <div className="workspaceTranscriptBlock workspaceStageSummary" data-block-id={block.blockId} data-search-hit={searchHit || undefined} tabIndex={searchHit ? -1 : undefined}>
      <AnswerCitations value={null}>{text === null
        ? (reference ? <ReferencedContent store={store} reference={reference} mode="markdown" allowVisuals /> : null)
        : <MarkdownContent text={text} allowVisuals />}</AnswerCitations>
      {kind === "notice" && body.noticeType !== "run_boundary" ? <TranscriptMessageMeta key={`${viewEpoch}:${block.blockRevision}`} text={text} reference={reference}
        sessionId={identity.sessionId} projectionGeneration={identity.projectionGeneration} observedAtMs={block.presentation?.observedAtMs} /> : null}
    </div>
  );
}

export const TranscriptLiveTail = memo(function TranscriptLiveTail({ live }: Readonly<{ live: TranscriptLiveOverlay }>) {
  if (!live.text) return null;
  return <div className="workspaceTranscriptLive workspaceTranscriptAssistant workspaceTerminalAnswer" data-block-id={`live:${live.messageId}`}>
    <AnswerCitations value={null}><MarkdownContent text={live.text} allowVisuals isStreaming /></AnswerCitations>
  </div>;
});
