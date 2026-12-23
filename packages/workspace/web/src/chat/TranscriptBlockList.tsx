import { AnimatePresence } from "@centaeris/ui/motion-react";
import { useTranscriptCitations } from "./useTranscriptCitations";
import { useAnswerRunCitations } from "./useAnswerRunCitations";
import { citationsForAnswer } from "./transcriptCitations";
import { useTranscriptMemoryPressure } from "./useTranscriptMemoryPressure";
import type { ShowCitation } from "./citationDetail";
import { createMessageScroll } from "./messageScroll";
import {
  memo,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
  type Ref,
} from "react";
import { useTranscriptTurnMetadata } from "./useTranscriptTurnMetadata";
import { TranscriptQueuedMessage } from "./TranscriptQueuedMessage";
import { TranscriptSupplement } from "./TranscriptSupplement";
import { TranscriptTaskPlan } from "./TranscriptTaskPlan";
import { visibleTaskPlan } from "./taskPlan";
import { FileLinkCard } from "./FileLinkCard";
import { TranscriptActivity, type TranscriptActivityState } from "./TranscriptActivity";
import type { QueuedMessage } from "../shell/workspaceChatState";
import { groupTranscriptTurns, hasCommittedPendingMessage, hasCommittedSupplement, shouldLoadEarlier, shouldReleaseLoadedHistory, type PendingTranscriptMessage, type PendingSupplement } from "./transcriptTurns";
import { ChevronDown } from "lucide-react";
import { useTranslation } from "../i18n";
import { TranscriptBlockRow, TranscriptFailureNotice, TranscriptLiveTail, TranscriptToolGroupCard } from "./TranscriptBlockContent";
import type { TranscriptToolOperationRegistry } from "./transcriptToolOperations";
import type { TranscriptViewStore } from "./transcriptViewStore";
import { useSessionSubagents } from "./useSessionSubagents";
import type { SessionSubagent } from "./sessionSubagents";


type Props = Readonly<{
  ref?: Ref<{ preserveReadingPosition(originElementId?: string, keepOriginVisible?: boolean): void }>;
  store: TranscriptViewStore;
  toolOperations?: TranscriptToolOperationRegistry;
  sessionId: string | null;
  subagentsRevision?: string;
  loadingHistory: boolean;
  loadingOlderHistory: boolean;
  onLoadOlderHistory(): Promise<void>;
  olderHistoryError?: boolean;
  emptyState?: ReactNode;
  pendingUserMessage?: PendingTranscriptMessage | null;
  pendingSupplements?: readonly PendingSupplement[];
  queuedMessages?: readonly QueuedMessage[];
  renderUserAttachments?(agentRunId?: string | null, message?: { attachmentRefs?: readonly string[]; localAttachments?: readonly File[] }): ReactNode;
  queueBusy?: boolean;
  queueCanSendNow?: boolean;
  queueCanContinue?: boolean;
  queueRunId?: string;
  onSendQueuedNow?(item: QueuedMessage): void;
  onContinueQueued?(item: QueuedMessage): void;
  onRemoveQueued?(id: string): void;
  onRetryModel?(blockId: string): void;
  submissionRejected?: boolean;
  historyMemoryPressure?: boolean;
  onReleaseLoadedHistory?(): void;
  onReadingLatestChange?(sessionId: string | null, readingLatest: boolean): void;
  onShowCitation?: ShowCitation;
  answerPreviewAvailable?: boolean;
  onShowArtifact?(artifact: import("./useTranscriptTurnMetadata").PublishedArtifact, origin: { elementId: string }): void;
  onOpenSubagent?(agent: SessionSubagent, origin: { elementId: string }): void;
  running?: boolean;
  activity?: TranscriptActivityState;
  startedAtMs?: number;
  completedAtMs?: number;
  searchTarget?: Readonly<{ blockId: string; query: string; onReturnLatest(): void }>;
}>;

function useTranscriptList(store: TranscriptViewStore) {
  return useSyncExternalStore(store.subscribeList, store.getListSnapshot, store.getListSnapshot);
}

function useTranscriptLive(store: TranscriptViewStore) {
  return useSyncExternalStore(store.subscribeLive, store.getLiveSnapshot, store.getLiveSnapshot);
}

function measuredContentEnd(element: HTMLElement, content: HTMLElement) {
  return content.getBoundingClientRect().bottom - element.getBoundingClientRect().top
    + element.scrollTop + parseFloat(getComputedStyle(element).paddingBottom || "0");
}

function innerCanScroll(target: EventTarget | null, outer: HTMLElement | null, direction: number) {
  for (let node = target instanceof Element ? target : null; node && node !== outer; node = node.parentElement) {
    if (!(node instanceof HTMLElement) || !["auto", "scroll"].includes(getComputedStyle(node).overflowY)) continue;
    const maximum = node.scrollHeight - node.clientHeight;
    if (maximum > 0 && (direction < 0 ? node.scrollTop > 0 : node.scrollTop < maximum)) return true;
  }
  return false;
}

type TranscriptListEntry =
  | Readonly<{ kind: "live" }>
  | Readonly<{ kind: "plan" }>
  | Readonly<{ kind: "block"; blockId: string; attachmentRefs?: readonly string[] }>
  | Readonly<{ kind: "tool"; blockIds: string[]; anchor: string | null }>;

function groupTranscriptBlocks(store: TranscriptViewStore, blockIds: readonly string[], active: boolean): TranscriptListEntry[] {
  const entries: TranscriptListEntry[] = [];
  let pendingTools: string[] = [];
  let anchor: string | null = null;
  const flushTools = () => {
    if (pendingTools.length) {
      entries.push({ kind: "tool", blockIds: pendingTools, anchor });
      pendingTools = [];
    }
  };
  for (const blockId of blockIds) {
    const body = store.getBlockSnapshot(blockId)?.body;
    if (!body || body.kind === "reasoning") continue;
    if (body.kind === "tool") {
      if (body.toolName === "update_plan" && !["failed", "interrupted"].includes(String(body.status))) continue;
      pendingTools.push(blockId);
      continue;
    }
    flushTools();
    const attachmentRefs = body.noticeType === "turn_supplement" && Array.isArray(body.attachmentRefs)
      ? body.attachmentRefs : undefined;
    entries.push({ kind: "block", blockId, attachmentRefs });
    anchor = blockId;
  }
  flushTools();
  if (active && entries.at(-1)?.kind !== "tool") entries.push({ kind: "tool", blockIds: [], anchor });
  return entries;
}

export const TranscriptBlockList = memo(function TranscriptBlockList({
  ref,
  store,
  toolOperations,
  sessionId,
  subagentsRevision = "0",
  loadingHistory,
  loadingOlderHistory,
  onLoadOlderHistory,
  olderHistoryError = false,
  emptyState,
  pendingUserMessage,
  pendingSupplements = [],
  queuedMessages = [],
  renderUserAttachments,
  queueBusy = false,
  queueCanSendNow = false,
  queueCanContinue = false,
  queueRunId,
  onSendQueuedNow,
  onContinueQueued,
  onRemoveQueued,
  onRetryModel,
  submissionRejected = false,
  historyMemoryPressure: reportedMemoryPressure = false,
  onReleaseLoadedHistory,
  onReadingLatestChange,
  onShowArtifact,
  onShowCitation,
  answerPreviewAvailable = true,
  onOpenSubagent,
  running = false,
  activity,
  startedAtMs,
  completedAtMs,
  searchTarget,
}: Props) {
  const { t } = useTranslation();
  const measuredMemoryPressure = useTranscriptMemoryPressure(store);
  const historyMemoryPressure = reportedMemoryPressure || measuredMemoryPressure;
  const list = useTranscriptList(store);
  const { blockIds, hasOlder, viewEpoch, sourceHighWater, appliedSourceHighWater } = list;
  const hasAgentTools = blockIds.some(blockId => {
    const body = store.getBlockSnapshot(blockId)?.body;
    return body?.kind === "tool" && ["agent", "task_output", "spawn_agent", "followup_task", "wait_agent"].includes(String(body.toolName));
  });
  const { agents: subagents, unavailable: subagentsUnavailable, refresh: refreshSubagents } = useSessionSubagents(hasAgentTools ? sessionId : null, `${sourceHighWater}:${subagentsRevision}`, running);
  const jobsByRun = useMemo(() => {
    const byRun = new Map<string, SessionSubagent[]>();
    for (const job of subagents) {
      const jobs = byRun.get(job.parentAgentRunId);
      if (jobs) jobs.push(job);
      else byRun.set(job.parentAgentRunId, [job]);
    }
    return byRun;
  }, [subagents]);
  const targetBlockId = searchTarget?.blockId ?? "";
  const targetQuery = searchTarget?.query ?? "";
  const locatedTarget = useRef({ store, key: "", block: false, word: false });
  const live = useTranscriptLive(store);
  const citations = useTranscriptCitations(store, sessionId);
  const turns = useMemo(() => groupTranscriptTurns(blockIds, store.getBlockSnapshot), [store, blockIds]);
  const leadingPartial = hasOlder && turns[0]?.userBlockId === null ? turns[0] : null;
  const leadingAnswerId = leadingPartial?.answerIds.at(-1);
  const showAnswerCitation = answerPreviewAvailable ? onShowCitation : undefined;
  const partialAnswerRunId = showAnswerCitation && leadingAnswerId ? store.getBlockSnapshot(leadingAnswerId)?.presentation?.agentRunId ?? null : null;
  const partialAnswerCitations = useAnswerRunCitations(sessionId, partialAnswerRunId, viewEpoch,
    leadingPartial === turns.at(-1) ? appliedSourceHighWater : "");
  const turnAnchors = turns.map((turn) => store.getBlockSnapshot(turn.userBlockId ?? turn.processIds[0] ?? turn.answerIds[0])?.orderKey.sourceSequence ?? "");
  const { times: workTimes, lastTaskPlan } = useTranscriptTurnMetadata(sessionId, turnAnchors.filter(Boolean).join(","), running);
  const plan = useMemo(() => searchTarget ? null : visibleTaskPlan(list.blockIds, store.getBlockSnapshot,
    list.hasOlder ? lastTaskPlan : undefined), [list, store, lastTaskPlan, searchTarget]);
  const scrollRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const spacerRef = useRef<HTMLDivElement>(null);
  const controllerRef = useRef<ReturnType<typeof createMessageScroll> | null>(null);
  const lastSentRef = useRef<number | null>(null);
  const submittedTurnsRef = useRef(new Map<string, { key: string; startedAtMs: number }>());
  const userScrollInputRef = useRef(0);
  const observedScrollTopRef = useRef(0);
  const scrollbarDragRef = useRef(false);
  const touchYRef = useRef<number | null>(null);
  const upwardIntentRef = useRef(false);
  const loadingOlderRef = useRef(false);
  const anchorRef = useRef<{ blockId: string; offset: number } | null>(null);
  const recoveryAnchorRef = useRef<{ blockId: string; offset: number } | null>(null);
  const readingAnchorRef = useRef<{
    element: HTMLElement;
    keepVisible?: boolean;
    offset: number;
    detail: Element | null;
    closingContentEnd: number | null;
  } | null>(null);
  const readingPaddingRef = useRef(0);
  const renderedViewEpochRef = useRef(viewEpoch);
  const followingLatestRef = useRef(true);
  const previousCountRef = useRef(blockIds.length);
  const setProgrammaticScrollTop = useCallback((element: HTMLElement, top: number) => {
    element.scrollTop = top;
    observedScrollTopRef.current = element.scrollTop;
  }, []);
  const [followingLatest, setFollowingLatest] = useState(true);
  const [latestContentVisible, setLatestContentVisible] = useState(false);
  const observeReadingLatest = useCallback(() => {
    const element = scrollRef.current;
    const content = contentRef.current;
    if (!element || !content) return;
    // Pausing auto-follow preserves a reading anchor; it does not mean the
    // latest reply is unseen. Observe natural content, excluding tail padding,
    // and tolerate fractional scroll positions just as the scroll controller does.
    setLatestContentVisible(element.clientHeight > 0
      && measuredContentEnd(element, content) <= element.scrollTop + element.clientHeight + 2);
  }, []);
  useEffect(() => { if (!loadingHistory) onReadingLatestChange?.(sessionId, !searchTarget && latestContentVisible); }, [latestContentVisible, loadingHistory, onReadingLatestChange, sessionId, searchTarget]);
  useEffect(() => {
    if (shouldReleaseLoadedHistory(historyMemoryPressure, followingLatest, loadingOlderHistory)) onReleaseLoadedHistory?.();
  }, [historyMemoryPressure, followingLatest, loadingOlderHistory, onReleaseLoadedHistory]);
  const resetIdentity = sessionId ?? "";
  const pendingVisible = pendingUserMessage
    && (pendingUserMessage.sessionId === null || pendingUserMessage.sessionId === sessionId)
    && !hasCommittedPendingMessage(pendingUserMessage, sessionId, blockIds, store.getBlockSnapshot);
  const pendingTerminal = pendingUserMessage?.status === "completed" || pendingUserMessage?.status === "failed" || pendingUserMessage?.status === "cancelled";
  const visibleSupplements = pendingSupplements.filter(item => item.sessionId === sessionId
    && !hasCommittedSupplement(item, sessionId, blockIds, store.getBlockSnapshot));
  const renderedTurns = [...turns,
    ...(pendingVisible ? [{ id: "pending:user", userBlockId: null, processIds: [], answerIds: [] }] : []),
    ...visibleSupplements.map(supplement => ({ supplement })),
    ...queuedMessages.filter(item => item.id !== pendingUserMessage?.queueId).map(queued => ({ queued })),
  ];

  const applyTailPadding = useCallback(() => {
    if (spacerRef.current) spacerRef.current.style.height = `${readingPaddingRef.current}px`;
  }, []);

  const reclaimReadingPadding = useCallback(() => {
    const element = scrollRef.current;
    const content = contentRef.current;
    if (!element || !content) return;
    // Reclaim only below the reader's viewport, never by clamping their position.
    readingPaddingRef.current = Math.min(readingPaddingRef.current,
      Math.max(0, element.scrollTop + element.clientHeight - measuredContentEnd(element, content)));
    applyTailPadding();
  }, [applyTailPadding]);

  const restoreReadingAnchor = useCallback(() => {
    const element = scrollRef.current;
    const content = contentRef.current;
    const anchor = readingAnchorRef.current;
    if (!element || !content) return;
    if (!anchor?.element.isConnected) {
      readingAnchorRef.current = null;
      reclaimReadingPadding();
      return;
    }
    const target = anchor.element.getBoundingClientRect();
    // Stacked previews reduce the chat viewport. Keep the activated link
    // visible, retaining its original offset for when the preview closes.
    const offset = anchor.keepVisible
      ? Math.max(0, Math.min(anchor.offset, element.clientHeight - target.height - 56))
      : anchor.offset;
    const top = element.scrollTop + target.top - element.getBoundingClientRect().top - offset;
    if (!anchor.detail?.getAnimations().some(animation => animation.playState === "running")) {
      anchor.closingContentEnd = null;
    }
    const contentEnd = measuredContentEnd(element, content);
    readingPaddingRef.current = Math.max(0, top + element.clientHeight
      - Math.min(contentEnd, anchor.closingContentEnd ?? contentEnd));
    applyTailPadding();
    setProgrammaticScrollTop(element, top);
  }, [applyTailPadding, reclaimReadingPadding, setProgrammaticScrollTop]);

  const getController = useCallback(() => {
    controllerRef.current ??= createMessageScroll({
      measure: () => {
        const element = scrollRef.current;
        const content = contentRef.current;
        if (!element || !content) return null;
        return { height: element.clientHeight, scrollTop: element.scrollTop,
          contentEnd: measuredContentEnd(element, content) };
      },
      scrollTo: (top) => { if (scrollRef.current) setProgrammaticScrollTop(scrollRef.current, top); },
      requestFrame: (callback) => requestAnimationFrame(callback),
      cancelFrame: (id) => cancelAnimationFrame(id),
      reducedMotion: () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false,
      onFollowingChange: (value) => {
        followingLatestRef.current = value;
        if (value) {
          recoveryAnchorRef.current = null;
          readingAnchorRef.current = null;
          readingPaddingRef.current = 0;
          applyTailPadding();
        }
        setFollowingLatest(value);
      },
    });
    return controllerRef.current;
  }, [applyTailPadding, setProgrammaticScrollTop]);

  useImperativeHandle(ref, () => ({
    preserveReadingPosition(originElementId, keepOriginVisible) {
      const viewport = scrollRef.current;
      const content = contentRef.current;
      if (!viewport?.clientHeight || !content) return;
      if (!originElementId && (followingLatestRef.current || readingAnchorRef.current?.element.isConnected
        || recoveryAnchorRef.current)) return;
      const bounds = viewport.getBoundingClientRect();
      const firstVisible = (elements: NodeListOf<HTMLElement>) => Array.from(elements).find(element => {
        const rect = element.getBoundingClientRect();
        return rect.height > 0 && rect.bottom > bounds.top && rect.top < bounds.bottom;
      });
      const block = firstVisible(content.querySelectorAll<HTMLElement>("[data-block-id]"));
      const origin = originElementId ? document.getElementById(originElementId) : null;
      // Anchor to the visible paragraph rather than the top of a long answer.
      const element = keepOriginVisible && origin ? origin
        : block ? firstVisible(block.querySelectorAll<HTMLElement>("p, li, pre, table, blockquote")) ?? block : origin;
      if (!element || !content.contains(element)) return;
      readingAnchorRef.current = {
        element,
        keepVisible: keepOriginVisible,
        offset: element.getBoundingClientRect().top - bounds.top,
        detail: null,
        closingContentEnd: null,
      };
      if (originElementId) {
        // Keyboard navigation to a source can move the viewport after its disclosure captured an anchor.
        recoveryAnchorRef.current = null;
        userScrollInputRef.current = Number.NEGATIVE_INFINITY;
        restoreReadingAnchor();
        getController().pause();
      }
    },
  }), [getController, restoreReadingAnchor]);
  const pendingStartedAt = pendingUserMessage?.startedAtMs;
  const pendingQueueId = pendingUserMessage?.queueId;
  const pendingTurnKey = pendingStartedAt === undefined ? null : pendingQueueId ?? `pending:${pendingStartedAt}`;
  const pendingRunKey = pendingUserMessage?.agentRunId && pendingUserMessage.sessionId
    ? `${pendingUserMessage.sessionId}:${pendingUserMessage.agentRunId}` : null;

  // Admission changes the input's identity, not the work period that began on send.
  // Retain its local clock only for loaded turns and the current submission.
  useLayoutEffect(() => {
    if (pendingRunKey && pendingTurnKey && pendingStartedAt !== undefined) {
      submittedTurnsRef.current.set(pendingRunKey, { key: pendingTurnKey, startedAtMs: pendingStartedAt });
    }
    const loaded = new Set(turns.flatMap((turn) => {
      const runId = turn.userBlockId && store.getBlockSnapshot(turn.userBlockId)?.presentation?.agentRunId;
      return runId ? [`${sessionId}:${runId}`] : [];
    }));
    if (pendingRunKey) loaded.add(pendingRunKey);
    for (const key of submittedTurnsRef.current.keys()) {
      if (!loaded.has(key)) submittedTurnsRef.current.delete(key);
    }
  }, [pendingRunKey, pendingTurnKey, pendingStartedAt, sessionId, store, turns]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: only identity changes reset scrolling; admission must respect ongoing scroll input.
  useLayoutEffect(() => {
    void resetIdentity;
    anchorRef.current = null;
    recoveryAnchorRef.current = null;
    readingAnchorRef.current = null;
    upwardIntentRef.current = false;
    if (pendingStartedAt === undefined) {
      getController().reset();
      getController().update();
    }
    // A newly created session can acquire its durable ID during this send.
    // Preserve its ongoing animation until the pending message is admitted.
  }, [resetIdentity, getController]);

  useLayoutEffect(() => {
    if (pendingStartedAt !== undefined && lastSentRef.current !== pendingStartedAt) {
      lastSentRef.current = pendingStartedAt;
      if (!pendingQueueId || followingLatestRef.current) getController().followSend();
    }
  }, [pendingStartedAt, pendingQueueId, getController]);

  // Managed content is published before row/list subscribers render. Capture
  // the old DOM against the new authoritative identity while it is still visible.
  useLayoutEffect(() => {
    const unsubscribe = store.subscribeManagedContent(() => {
      const snapshot = store.getListSnapshot();
      if (snapshot.sessionId !== sessionId || snapshot.viewEpoch === renderedViewEpochRef.current || followingLatestRef.current) return;
      readingAnchorRef.current = null;
      const element = scrollRef.current;
      if (!element) return;
      const bounds = element.getBoundingClientRect();
      const anchor = [...element.querySelectorAll<HTMLElement>("[data-block-id]")].find((node) => {
        const rect = node.getBoundingClientRect();
        return rect.bottom > bounds.top && rect.top < bounds.bottom
          && store.getBlockSnapshot(node.dataset.blockId ?? "") !== null;
      });
      recoveryAnchorRef.current = anchor ? {
        blockId: anchor.dataset.blockId ?? "",
        offset: anchor.getBoundingClientRect().top - bounds.top,
      } : null;
    });
    return () => { unsubscribe(); };
  }, [store, sessionId]);

  const restoreRecoveryAnchor = useCallback(() => {
    const element = scrollRef.current;
    const anchor = recoveryAnchorRef.current;
    if (!element || !anchor) return;
    const node = element.querySelector(`[data-block-id="${CSS.escape(anchor.blockId)}"]`);
    if (node) setProgrammaticScrollTop(element, element.scrollTop + node.getBoundingClientRect().top
      - element.getBoundingClientRect().top - anchor.offset);
  }, [setProgrammaticScrollTop]);

  useLayoutEffect(() => {
    if (renderedViewEpochRef.current === viewEpoch) return;
    renderedViewEpochRef.current = viewEpoch;
    anchorRef.current = null;
    restoreRecoveryAnchor();
    getController().update();
  }, [viewEpoch, restoreRecoveryAnchor, getController]);

  useLayoutEffect(() => {
    const element = scrollRef.current;
    const anchor = anchorRef.current;
    if (!element || previousCountRef.current === blockIds.length) return;
    previousCountRef.current = blockIds.length;
    if (anchor !== null) {
      const node = element.querySelector(`[data-block-id="${CSS.escape(anchor.blockId)}"]`);
      if (node !== null) {
        setProgrammaticScrollTop(element, element.scrollTop + node.getBoundingClientRect().top
          - element.getBoundingClientRect().top - anchor.offset);
      }
      anchorRef.current = null;
    } else getController().update();
  }, [blockIds, getController, setProgrammaticScrollTop]);

  useLayoutEffect(() => {
    if (!targetBlockId || !blockIds.includes(targetBlockId)) return undefined;
    const viewport = scrollRef.current;
    const content = contentRef.current;
    if (!viewport || !content) return undefined;
    const key = `${viewEpoch}:${targetBlockId}:${targetQuery}`;
    if (locatedTarget.current.store !== store || locatedTarget.current.key !== key) locatedTarget.current = { store, key, block: false, word: false };
    if (locatedTarget.current.word) return undefined;
    const initialInput = userScrollInputRef.current;
    getController().pause();
    const locate = () => {
      if (userScrollInputRef.current !== initialInput) return;
      const node = content.querySelector<HTMLElement>(`[data-block-id="${CSS.escape(targetBlockId)}"]`);
      if (!node) return;
      const mark = node.querySelector<HTMLElement>("mark");
      if (locatedTarget.current.block && !mark) return;
      const target = mark ?? node;
      setProgrammaticScrollTop(viewport, Math.max(0, viewport.scrollTop + target.getBoundingClientRect().top
        - viewport.getBoundingClientRect().top - viewport.clientHeight / 3));
      if (!locatedTarget.current.block) node.focus({ preventScroll: true });
      locatedTarget.current.block = true;
      locatedTarget.current.word = Boolean(mark) || !targetQuery;
      readingAnchorRef.current = { element: target,
        offset: target.getBoundingClientRect().top - viewport.getBoundingClientRect().top,
        detail: null, closingContentEnd: null };
    };
    let frame = window.requestAnimationFrame(locate);
    // Referenced long text arrives asynchronously through the existing reader.
    const observer = new MutationObserver(() => {
      if (locatedTarget.current.word) return;
      window.cancelAnimationFrame(frame);
      frame = window.requestAnimationFrame(locate);
    });
    observer.observe(content, { childList: true, subtree: true, characterData: true });
    return () => { observer.disconnect(); window.cancelAnimationFrame(frame); };
  }, [store, blockIds, targetBlockId, targetQuery, viewEpoch, getController, setProgrammaticScrollTop]);

  // Read visibility follows the committed layout, independently of whether
  // anchoring, streamed content or a disclosure caused that layout to change.
  useLayoutEffect(observeReadingLatest);

  useEffect(() => {
    const content = contentRef.current;
    const element = scrollRef.current;
    if (!content || !element) return undefined;
    const observer = new ResizeObserver(() => {
      // Deferred content layout can finish after the replacement commit.
      // Retain the recovered pixel anchor until the reader provides new input.
      restoreRecoveryAnchor();
      restoreReadingAnchor();
      getController().update();
      observeReadingLatest();
    });
    observer.observe(content);
    observer.observe(element);
    return () => { observer.disconnect(); controllerRef.current?.dispose(); };
  }, [getController, restoreRecoveryAnchor, restoreReadingAnchor, observeReadingLatest]);

  async function requestOlder() {
    const element = scrollRef.current;
    if (!element || !hasOlder || loadingOlderHistory || loadingOlderRef.current) return;
    const listTop = element.getBoundingClientRect().top;
    const anchor = [...element.querySelectorAll<HTMLElement>("[data-block-id]")]
      .find((node) => node.getBoundingClientRect().bottom > listTop);
    if (anchor) {
      anchorRef.current = {
        blockId: anchor.dataset.blockId || "",
        offset: anchor.getBoundingClientRect().top - listTop,
      };
    }
    loadingOlderRef.current = true;
    try {
      await onLoadOlderHistory();
    } finally {
      loadingOlderRef.current = false;
    }
  }

  function recordUpwardIntent() {
    upwardIntentRef.current = true;
    const element = scrollRef.current;
    if (element && !olderHistoryError && shouldLoadEarlier(element.scrollTop, hasOlder, loadingOlderHistory)) {
      upwardIntentRef.current = false;
      // Loading earlier content is an actual reading action even at the top
      // boundary. Preserve that anchor; other input waits for real movement.
      getController().pause();
      void requestOlder();
    }
  }

  function handleScroll() {
    const element = scrollRef.current;
    if (!element) return;
    const previousScrollTop = observedScrollTopRef.current;
    observedScrollTopRef.current = element.scrollTop;
    observeReadingLatest();
    // Ignore scroll events with no recent user input (browser scroll anchoring,
    // expand/collapse layout shifts) so they never detach following by themselves.
    if (!scrollbarDragRef.current && performance.now() - userScrollInputRef.current > 150) return;
    if (element.scrollTop === previousScrollTop) return;
    const movedUpward = element.scrollTop < previousScrollTop;
    recoveryAnchorRef.current = null;
    readingAnchorRef.current = null;
    reclaimReadingPadding();
    if (movedUpward) getController().pause();
    else getController().userScroll();
    if (!olderHistoryError && shouldLoadEarlier(element.scrollTop, hasOlder, loadingOlderHistory) && upwardIntentRef.current) {
      upwardIntentRef.current = false;
      void requestOlder();
    }
  }

  function scrollToLatest() {
    if (searchTarget) { searchTarget.onReturnLatest(); return; }
    getController().jump();
  }

  function recordScrollInput() {
    userScrollInputRef.current = performance.now();
  }

  const lastTurn = turns.at(-1);
  const tailEntry = lastTurn && groupTranscriptBlocks(store, lastTurn.processIds, true).at(-1);
  const activeTailBelowQueue = running && !loadingHistory && !pendingVisible && !lastTurn?.answerIds.length
    && renderedTurns.some(turn => "queued" in turn || "supplement" in turn)
    && (!tailEntry || (tailEntry.kind === "tool" && tailEntry.blockIds.length === 0));

  return (
    <div className="workspaceAgentRunList">
      <div
        className="workspaceMessages"
        ref={scrollRef}
        onScroll={handleScroll}
        onClickCapture={(event) => {
          const button = event.target instanceof Element ? event.target.closest<HTMLElement>("button[aria-expanded]") : null;
          const element = scrollRef.current;
          const content = contentRef.current;
          if (!button || !element || !content) return;
          recoveryAnchorRef.current = null;
          // Button activation is not reader scrolling. Ignore the layout's own
          // scroll events, including keyboard activation's recent input window.
          userScrollInputRef.current = Number.NEGATIVE_INFINITY;
          const detail = button.nextElementSibling;
          const contentEnd = measuredContentEnd(element, content);
          // Include the detail's surrounding margins/grid gap: display:none
          // removes that occupied space along with the animated height.
          const childMargins = detail ? [detail.firstElementChild, detail.lastElementChild]
            .map((child, index) => child ? Math.max(0, parseFloat(getComputedStyle(child)[index === 0 ? "marginTop" : "marginBottom"]) || 0) : 0) : [];
          const detailExtent = detail ? Math.max(detail.getBoundingClientRect().height + childMargins.reduce((sum, margin) => sum + margin, 0),
            (button.parentElement?.getBoundingClientRect().bottom ?? button.getBoundingClientRect().bottom)
              - button.getBoundingClientRect().bottom) : 0;
          const closingContentEnd = button.getAttribute("aria-expanded") === "true"
            ? contentEnd - detailExtent : null;
          readingAnchorRef.current = { element: button,
            offset: button.getBoundingClientRect().top - element.getBoundingClientRect().top,
            detail, closingContentEnd };
          // Reserve the closed layout before Chrome can shrink its scroll range.
          readingPaddingRef.current = Math.max(readingPaddingRef.current,
            element.scrollTop + element.clientHeight - (closingContentEnd ?? contentEnd), 0);
          applyTailPadding();
          getController().pause();
        }}
        onPointerDown={(event) => {
          if (!(event.target as HTMLElement).closest("button, a, [role=button]")) {
            scrollbarDragRef.current = true;
            recordScrollInput();
          }
        }}
        onPointerUp={() => { scrollbarDragRef.current = false; }}
        onPointerCancel={() => { scrollbarDragRef.current = false; }}
        onWheel={(event) => {
          if (!event.deltaY || innerCanScroll(event.target, scrollRef.current, event.deltaY)) return;
          recordScrollInput();
          if (event.deltaY < 0) recordUpwardIntent();
        }}
        onTouchStart={(event) => { touchYRef.current = event.touches[0]?.clientY ?? null; }}
        onTouchMove={(event) => {
          const nextY = event.touches[0]?.clientY ?? null;
          const previousY = touchYRef.current;
          touchYRef.current = nextY;
          if (nextY !== null && previousY !== null && nextY !== previousY
            && !innerCanScroll(event.target, scrollRef.current, previousY - nextY)) {
            recordScrollInput();
            if (nextY > previousY) recordUpwardIntent();
          }
        }}
        onTouchEnd={() => { touchYRef.current = null; }}
        onKeyDown={(event) => {
          if (event.target instanceof Element && event.target.closest("button, [role=button]")
            && ["Enter", " "].includes(event.key)) return;
          if (!["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(event.key)) return;
          const upward = ["ArrowUp", "PageUp", "Home"].includes(event.key) || (event.key === " " && event.shiftKey);
          if (innerCanScroll(event.target, scrollRef.current, upward ? -1 : 1)) return;
          recordScrollInput();
          if (upward) recordUpwardIntent();
        }}
        tabIndex={0}
        role="region"
        aria-label={t("virtualAgentRunList.conversationMessages")}
        aria-busy={loadingHistory}
      >
        {!loadingHistory && !running && blockIds.length === 0 && live === null && !pendingVisible && !queuedMessages.length ? (emptyState || null) : null}
        {citations.error || partialAnswerCitations.error ? <div role="status" className="workspaceToolOutputStatus">
          {t("appRoute.citationRefreshFailed")}
          <button type="button" onClick={() => {
            if (citations.error) citations.retry();
            if (partialAnswerCitations.error) partialAnswerCitations.retry();
          }}>{t("codePreview.retry")}</button>
        </div> : null}
        <div className="workspaceTranscriptBlocks" ref={contentRef}>
          {olderHistoryError && hasOlder ? <div className="workspaceToolOutputStatus" role="status">
            <span>{t("appRoute.unableToLoadEarlierMessagesPleaseTryAgain")}</span>
            <button type="button" disabled={loadingOlderHistory} onClick={() => void requestOlder()}>{t("agentChat.retry")}</button>
          </div> : null}
          {!loadingHistory && running && !turns.length && !pendingVisible && !activeTailBelowQueue
            ? <TranscriptActivity activity={activity} startedAtMs={startedAtMs} /> : null}
          {renderedTurns.map((turn, index) => {
            if ("supplement" in turn) {
              const item = turn.supplement;
              const blockId = `pending:supplement:${item.agentRunId}:${item.supplementId}`;
              return <TranscriptSupplement key={blockId} blockId={blockId}
                attachments={renderUserAttachments?.(null, item)} text={item.text} />;
            }
            if ("queued" in turn) {
              const item = turn.queued;
              const head = queuedMessages[0]?.id === item.id;
              return <div className="workspaceTranscriptTurn" key={item.id}>
                <TranscriptQueuedMessage item={item} attachments={renderUserAttachments?.(null, item)} busy={queueBusy}
                  canSendNow={head && queueCanSendNow && item.state !== "submitting" && (!item.supplementRunId || item.supplementRunId === queueRunId)}
                  canContinue={head && queueCanContinue && item.state !== "supplement"}
                  onSendNow={onSendQueuedNow} onContinue={onContinueQueued} onRemove={onRemoveQueued} />
              </div>;
            }
            const isPending = pendingVisible && index === turns.length;
            const isLast = index === turns.length - (pendingVisible ? 0 : 1);
            const userBlock = turn.userBlockId ? store.getBlockSnapshot(turn.userBlockId) : null;
            const runId = userBlock?.presentation?.agentRunId;
            const refs = userBlock?.body.attachmentRefs;
            const runKey = runId ? `${sessionId}:${runId}` : null;
            const submitted = runKey ? submittedTurnsRef.current.get(runKey) : undefined;
            const rowKey = isPending || (runKey && runKey === pendingRunKey)
              ? pendingTurnKey : submitted?.key || `${sessionId}:${turn.id}`;
            const turnLive = isLast && !isPending ? live : null;
            const time = workTimes.get(turnAnchors[index]);
            const turnCompletedAt = time?.completedAtMs ?? (isLast ? completedAtMs : undefined);
            const runEnded = typeof turnCompletedAt === "number";
            const answerId = turn.answerIds.at(-1);
            const sources = showAnswerCitation && answerId
              ? citationsForAnswer(store.getBlockSnapshot(answerId), turn.processIds, store.getBlockSnapshot,
                citations.bindings, turn === leadingPartial ? partialAnswerCitations.snapshot : undefined)
              : [];
            const active = Boolean(isLast && (isPending ? !pendingTerminal : running) && !answerId);
            const writing = Boolean(turnLive?.text);
            const entries = groupTranscriptBlocks(store, turn.processIds, active && !writing);
            // Show one total across the turn even when the parent interleaves updates and followups.
            const turnJobs = runId && onOpenSubagent ? jobsByRun.get(runId) : undefined;
            const agentCalls = turnJobs && new Set(turnJobs.map(job => job.callId));
            const progressGroup = agentCalls && entries.filter(entry => entry.kind === "tool" &&
              entry.blockIds.some(id => agentCalls.has(String(store.getBlockSnapshot(id)?.body.callId)))).at(-1);
            // Keep the same keyed plan and tool group while the answer grows between them.
            if (writing) entries.push({ kind: "live" });
            const exitingPlan = isLast && answerId && !plan && globalThis.matchMedia?.("(prefers-reduced-motion: reduce)").matches === false;
            if ((isLast && plan) || exitingPlan) {
              const position = active && !writing && entries.at(-1)?.kind === "tool" ? entries.length - 1 : entries.length;
              entries.splice(position, 0, { kind: "plan" });
            }
            const turnStart = (isPending || (runKey && runKey === pendingRunKey) ? pendingStartedAt : submitted?.startedAtMs)
              ?? time?.startedAtMs ?? (isLast ? startedAtMs : undefined);
            return <div className="workspaceTranscriptTurn" key={rowKey} data-plan-settled={exitingPlan ? "" : undefined}>
              {isPending ? <div className="workspaceTranscriptBlock workspaceTranscriptUser" data-block-id="pending:user">
                {renderUserAttachments?.(runId, pendingUserMessage ?? undefined)}
                {pendingUserMessage?.text ? <div className="workspaceUserMessage">{pendingUserMessage.text}</div> : null}
                <div className="workspaceUserMessageMeta workspaceUserMessageMetaPlaceholder" aria-hidden="true" />
              </div> : turn.userBlockId ? <TranscriptBlockRow store={store} blockId={turn.userBlockId}
                userAttachments={renderUserAttachments?.(runId || null, Array.isArray(refs) ? { attachmentRefs: refs } : undefined)}
                searchQuery={turn.userBlockId === targetBlockId ? targetQuery : undefined} /> : null}
              {entries.map((entry, entryIndex) => entry.kind === "live"
                ? turnLive && <TranscriptLiveTail key={`live:${turnLive.messageId}`} live={turnLive} />
                : entry.kind === "plan"
                ? <AnimatePresence key="plan">
                  {plan ? <TranscriptTaskPlan key="card" taskPlan={plan.taskPlan}
                    active={active && !plan.previousTurn && !isPending} previous={plan.previous || Boolean(isPending)} /> : null}
                </AnimatePresence>
                : entry.kind === "block"
                ? <TranscriptBlockRow store={store} blockId={entry.blockId} searchQuery={entry.blockId === targetBlockId ? targetQuery : undefined} key={entry.blockId}
                  onRetryModel={isLast && !running && !searchTarget && entry.blockId === blockIds.at(-1) ? onRetryModel : undefined}
                  userAttachments={entry.attachmentRefs?.length ? renderUserAttachments?.(null, entry) : null} />
                : activeTailBelowQueue && active && entry.blockIds.length === 0 ? null
                : <TranscriptToolGroupCard store={store} blockIds={entry.blockIds} toolOperations={toolOperations} citations={citations.bindings}
                  progressJobs={entry === progressGroup ? turnJobs : undefined}
                  onShowCitation={onShowCitation} runEnded={runEnded} subagents={subagents} onOpenSubagent={onOpenSubagent}
                  active={active && entryIndex === entries.length - 1} activity={activity} reveal={entry.blockIds.includes(targetBlockId)}
                  startedAtMs={(entry.anchor ? store.getBlockSnapshot(entry.anchor)?.presentation?.observedAtMs : undefined) ?? turnStart}
                  key={`group:${entry.anchor ?? "start"}`} />)}
              {writing && active && !activeTailBelowQueue
                ? <TranscriptActivity activity={activity} startedAtMs={turnStart} /> : null}
              {turn.answerIds.map((blockId) => <TranscriptBlockRow store={store} blockId={blockId} searchQuery={blockId === targetBlockId ? targetQuery : undefined} key={blockId}
                answerSources={blockId === answerId && showAnswerCitation && sources.length
                  ? { onShowCitation: showAnswerCitation, sources } : undefined} />)}
              {time?.artifacts.length ? <div className="workspaceArtifactInline" aria-label={t("agentRunRow.generatedFiles")}>
                {time.artifacts.map((artifact) => <FileLinkCard key={artifact.artifactRef} id={`artifact:${artifact.artifactRef}`} filename={artifact.filename} href={artifact.downloadUrl} onClick={onShowArtifact ? (event) => {
                    event.preventDefault();
                    onShowArtifact(artifact, { elementId: event.currentTarget.id });
                  } : undefined} />)}
              </div> : null}
            </div>;
          })}
          {activeTailBelowQueue ? <TranscriptActivity activity={activity}
            startedAtMs={(tailEntry?.kind === "tool" && tailEntry.anchor ? store.getBlockSnapshot(tailEntry.anchor)?.presentation?.observedAtMs : undefined) ?? startedAtMs} /> : null}
          {subagentsUnavailable ? <TranscriptFailureNotice message={t("sessionSubagent.statusUnavailable")} onRetry={refreshSubagents} /> : null}
          {submissionRejected ? <TranscriptFailureNotice message={t("appRoute.messageNotSent")} /> : null}
        </div>
        <div ref={spacerRef} aria-hidden="true" style={{ height: 0, flexShrink: 0, transitionProperty: "none" }} />
      </div>
      {(searchTarget || !followingLatest) && (blockIds.length > 0 || live !== null) ? (
        <button
          type="button"
          className="workspaceJumpToLatest"
          onClick={scrollToLatest}
          aria-label={t("virtualAgentRunList.jumpToLatest")}
          title={t("virtualAgentRunList.jumpToLatest")}
        >
          <ChevronDown aria-hidden="true" />
        </button>
      ) : null}
    </div>
  );
});
