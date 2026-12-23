import { ConversationDockContext } from "../shell/ConversationDock";
import { createChatDraft, createChatQueue, createChatSourceSelection, readSentAttachmentRefs, rememberSentAttachmentRefs } from "../shell/workspaceChatState";
import { AttachmentPreviewHeader } from "../chat/AttachmentCard";
import { TranscriptAttachments } from "../chat/TranscriptAttachments";
import { createPortal } from "react-dom";
import { ConversationTabs } from "../shell/ConversationTabs";
import { ChatTitle } from "../shell/ChatTitle";
import { ConversationHistory } from "../shell/ConversationHistory";
import { animate } from "@centaeris/ui/motion";
import { useTranslation } from "../i18n";
import { useCompactWorkspaceLayout, useSidebarOpen, useWorkspaceNavigation } from "../shell/workspaceNavigationState";
import { useCallback, useEffect, useEffectEvent, useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { matchPath, useNavigate, useRouteLoaderData } from "react-router";
import { apiJson, apiResponse } from "../api";
import { OperationClient, acceptedConversationReviewLink, consumeReviewedOperation, isDefiniteSubmissionRejection, isWorkspacePreservationPending } from "../chat/operationReceipts";
import { WorkspaceContextPanel, WorkspacePreviewToggle } from "../components/WorkspaceContextPanel";
import { SessionInfo } from "../components/SessionInfo";
import { DocumentPreview } from "../components/DocumentPreview";
import { officeFileType } from "../chat/officeFormats.mjs";
import { officePreviewUrl } from "../chat/attachments.mjs";
import { codePreviewCanRender } from "../chat/codePreviewFormats.mjs";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { useModalDialog } from "../components/useModalDialog";
import { streamWorkspacePresentation } from "../chat/workspacePresentationTransport";
import { createTranscriptViewStore } from "../chat/transcriptViewStore";
import { compareTranscriptBlocks } from "../chat/transcriptContract";
import { hasCommittedPendingMessage, hasCommittedSupplement } from "../chat/transcriptTurns";
import { TranscriptToolOperationRegistry } from "../chat/transcriptToolOperations";
import { createWorkspaceTranscriptTransport } from "../chat/transcriptTransport";
import { useTranscriptSearchTarget } from "../chat/useTranscriptSearchTarget";
import { WorkspacePresentationController } from "../chat/workspacePresentationController";
import { TranscriptBlockList } from "../chat/TranscriptBlockList";
import { readCitationDetail, readCitationPassage } from "../chat/citationDetail";
import { clearTranscriptContentRangeCache } from "../chat/transcriptContentRanges";
import { createSessionViewCache } from "../chat/sessionViewCache";
import { ConversationReadFeedback } from "../chat/ConversationReadFeedback";
import { WorkspaceComposer } from "../chat/WorkspaceComposer";
import { useComposerSources } from "../chat/composerSources";
import { SessionQuestionCard } from "../chat/SessionQuestionCard";
import { SubmissionControl } from "../chat/submissionControl";
import {
  attachmentCanPreview,
  attachmentDownloadUrl,
  attachmentIsImage,
  attachmentPreviewUrl,
} from "../chat/attachments.mjs";
import { MAX_UPLOAD_BATCH_FILES, sessionUploadMatches } from "../upload";
import {
  readModelThinkingMode,
  readPreferredModelIdentity,
  useEnterStartsNewLine,
  writeModelThinkingMode,
  writePreferredModelIdentity,
} from "../preferences";
import { HomePlane } from "../shell/HomePlane";
import { ShellSidebar } from "../shell/ShellSidebar";
import { useWorkspaceSearch, WorkspaceSearch } from "../shell/WorkspaceSearch";
import { isWorkspaceCatalogPath, sessionChatPath, groupSessionNavigation, sortSessionNavigation as sortSessions } from "../shell/sessionNavigation.mjs";
import { SessionNavigationRow } from "../shell/SessionNavigationRow";
import { useSessionNavigationActions } from "../shell/useSessionNavigationActions";
import { SessionReadController, mergeSessionAttention } from "../shell/sessionReadState";
import { createSessionNavigationStore } from "../shell/sessionNavigationStore";
import { useNavigationRowActions, useLatestCallback } from "../shell/useNavigationRowActions";
import {
  Image as ImageIcon,
  List,
  ChevronDown,
  Minimize2,
  Minus,
  Maximize2,
  PanelLeft,
  Search,
  X,
} from "lucide-react";

const CLOSED_CONTEXT_PANEL = Object.freeze({ mode: "closed" });

const ARTIFACT_PREVIEW_MAX_BYTES = 1024 * 1024;
const ARTIFACT_PREVIEW_CONTENT_TYPES = new Set([
  "text/plain",
  "text/markdown",
  "application/pdf",
  "image/png",
  "image/jpeg",
  "image/webp",
]);

function useWorkbenchProgress(ref, property, open, { initial, duration, immediate = false }) {
  useLayoutEffect(() => {
    const workbench = ref.current;
    if (!workbench) return;
    const from = Number(workbench.style.getPropertyValue(property) || initial);
    const target = open ? 1 : 0;
    if (from === target) return;
    const write = value => workbench.style.setProperty(property, String(value));
    const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
    if (immediate || preference.matches) {
      write(target);
      return;
    }
    const playback = animate(from, target, {
      duration,
      ease: [0.16, 1, 0.3, 1],
      onUpdate: write,
    });
    const settle = () => {
      if (preference.matches) {
        playback.complete();
        write(target);
      }
    };
    preference.addEventListener("change", settle);
    return () => {
      preference.removeEventListener("change", settle);
      playback.stop();
    };
  }, [ref, property, open, initial, duration, immediate]);
}

function upsertBy(items, key, value) {
  const index = items.findIndex((item) => item[key] === value[key]);
  if (index < 0) return [...items, value];
  return items.map((item, itemIndex) => (itemIndex === index ? value : item));
}

export function AppPageContent({ initialSession = null, dockContainer = null, dockedSessionIds = [], onKeepChatTab, onCloseChatTab, onReplaceDraftTab, overlayOnly = false, workspaceDraft, visible = true, location, navigationKey = location.key, catalogContent = null, chatFloating = false, onShowChat, onMinimizeChat, onExpandChat, onDockChat, onOpenFloatingSession, modelsVersion, onSessionAccepted }) {
  const { t } = useTranslation();
  const { user } = useRouteLoaderData("authenticated");
  const { workspace } = useRouteLoaderData("workspace");
  const workspaceNavigation = useWorkspaceNavigation(user.id, workspace.id);
  const operations = useMemo(() => new OperationClient({ userId: user.id, workspaceId: workspace.id, command: "submitMessage" }), [user.id, workspace.id]);
  const questionOperations = useMemo(() => new OperationClient({ userId: user.id, workspaceId: workspace.id, command: "respondQuestion" }), [user.id, workspace.id]);
  const cancelSubmission = useCallback(async (target) => {
    const response = await apiResponse(`/api/sessions/${encodeURIComponent(target.sessionId)}/agent-runs/${encodeURIComponent(target.agentRunId)}/cancel`, { method: "POST" });
    return response.json();
  }, []);
  const submissionControl = useMemo(() => new SubmissionControl({ operations,
    scope: { userId: user.id, workspaceId: workspace.id }, cancel: cancelSubmission,
  }), [operations, user.id, workspace.id, cancelSubmission]);
  const submissionSnapshot = useSyncExternalStore(submissionControl.subscribe, submissionControl.getSnapshot, submissionControl.getSnapshot);
  const submissionOriginRef = useRef(null);
  const messageRequestRef = useRef(null);
  const pendingBindingRef = useRef(null);
  const auxiliaryRequestRef = useRef(null);
  const knownRunControlsRef = useRef(new Map());
  const terminalFactsRef = useRef(new Map());
  const [operationReviewLink, setOperationReviewLink] = useState(null);
  const navigate = useNavigate();
  const searchParams = new URLSearchParams(location.search);
  const requestedSessionId = initialSession?.id || "";
  const requestedProjectId = searchParams.get("projectId") || "";
  const requestedPrompt = searchParams.get("prompt") || "";
  const startFresh = searchParams.get("new") === "1";
  const workspaceBase = `/w/${encodeURIComponent(workspace.id)}`;
  const requestScopeKey = JSON.stringify([workspace.id, workspaceDraft, requestedSessionId, startFresh, requestedProjectId]);
  const requestScopeRef = useRef({ key: requestScopeKey, active: true });
  if (requestScopeRef.current.key !== requestScopeKey) requestScopeRef.current = { key: requestScopeKey, active: true };
  const navigationScopeKey = JSON.stringify([user.id, workspace.id]);
  const navigationSnapshotRef = useRef({ scope: navigationScopeKey, sessions: null });
  if (navigationSnapshotRef.current.scope !== navigationScopeKey) navigationSnapshotRef.current = { scope: navigationScopeKey, sessions: null };
  const navigationOwner = useMemo(() => ({ scope: navigationScopeKey,
    store: createSessionNavigationStore(), views: createSessionViewCache(), queues: new Map() }), [navigationScopeKey]);
  const navigationStore = navigationOwner.store;
  const { sessions, projects } = useSyncExternalStore(navigationStore.subscribe, navigationStore.getSnapshot, navigationStore.getSnapshot);
  const { setSessions, setProjects } = navigationStore;
  const sessionViewCache = navigationOwner.views;
  const resumedViewRef = useRef(null);
  const streamAbortRef = useRef(null);
  const chatControllerRef = useRef(null);
  // A submit receipt can identify cancellable work before presentation catches up.
  const [acceptedRunTarget, setAcceptedRunTarget] = useState(null);
  const acceptedRunTargetRef = useRef(null);
  const terminalRunIdsRef = useRef(new Set());
  const runControlRevisionRef = useRef(0);
  const currentRunIdentityRef = useRef(undefined);
  const acceptedRouteSessionIdRef = useRef("");
  const transcriptStoreRef = useRef(null);
  if (!transcriptStoreRef.current) transcriptStoreRef.current = createTranscriptViewStore();
  const transcriptStore = transcriptStoreRef.current;
  const toolOperationsRef = useRef(null);
  if (!toolOperationsRef.current) toolOperationsRef.current = new TranscriptToolOperationRegistry();
  const toolOperations = toolOperationsRef.current;
  const transcriptTransportRef = useRef(null);
  if (!transcriptTransportRef.current) transcriptTransportRef.current = createWorkspaceTranscriptTransport();
  const transcriptTransport = transcriptTransportRef.current;
  const searchEventId = requestedSessionId ? searchParams.get("at") || "" : "";
  const searchHighlight = (searchParams.get("highlight") || "").slice(0, 256);
  const focusedTranscript = useTranscriptSearchTarget(requestedSessionId, searchEventId, transcriptTransport);
  function returnToLatest() {
    const params = new URLSearchParams(location.search);
    params.delete("at"); params.delete("highlight");
    navigate({ pathname: location.pathname, search: params.size ? `?${params}` : "", hash: location.hash }, { replace: true });
  }
  const fileInputRef = useRef(null);
  const composerRef = useRef(null);
  const composerStartRectRef = useRef(null);
  const [models, setModels] = useState([]);
  const modelsRef = useRef([]);
  const [modelId, setModelId] = useState("");
  const [effortSelection, setEffortSelection] = useState(null);
  const [sessionId, setSessionId] = useState(() => workspaceDraft || startFresh ? "" : requestedSessionId);
  const [runControlAttempt, setRunControlAttempt] = useState(0);
  const [contextVersion, setContextVersion] = useState(null);
  const [subagentsVersion, setSubagentsVersion] = useState(null);
  const [readableThrough, setReadableThrough] = useState("0");
  const [readingLatest, setReadingLatest] = useState(true);
  const [pageVisible, setPageVisible] = useState(() => typeof document === "undefined" || !document.hidden);
  const enteredReadRef = useRef({ sessionId: "", handled: false });
  if (enteredReadRef.current.sessionId !== sessionId) enteredReadRef.current = { sessionId, handled: false };
  const presentationScopeKey = JSON.stringify([workspace.id, sessionId]);
  const presentationAllowed = workspaceDraft || startFresh || !requestedSessionId || sessionId === requestedSessionId;
  const presentationScopeRef = useRef(presentationScopeKey);
  presentationScopeRef.current = presentationScopeKey;
  const [assets, setAssets] = useState([]);
  const [assetsUnavailable, setAssetsUnavailable] = useState(false);
  const [pendingAttachmentIds, setPendingAttachmentIds] = useState([]);
  const [pendingUploadFiles, setPendingUploadFiles] = useState([]);
  const [recentLocalAttachments, setRecentLocalAttachments] = useState(null);
  const draftStore = useMemo(() => createChatDraft(user.id, workspace.id, requestScopeKey), [user.id, workspace.id, requestScopeKey]);
  const draft = useSyncExternalStore(draftStore.subscribe, draftStore.getSnapshot, draftStore.getSnapshot);
  const { setDraft } = draftStore;
  const queueStores = navigationOwner.queues;
  const queueStore = useMemo(() => {
    if (!queueStores.has(sessionId)) queueStores.set(sessionId, createChatQueue(user.id, workspace.id, sessionId));
    return queueStores.get(sessionId);
  }, [queueStores, user.id, workspace.id, sessionId]);
  const queuedMessages = useSyncExternalStore(queueStore.subscribe, queueStore.getSnapshot, queueStore.getSnapshot);
  const acceptQueuedMessage = useCallback((id, nextRunId) => {
    const accepted = queueStore.getSnapshot().find(item => item.id === id && item.state === "submitting");
    if (!accepted) return;
    rememberSentAttachmentRefs(user.id, workspace.id, sessionId, nextRunId, accepted.attachmentRefs);
    queueStore.update(items => items.filter(item => item.id !== id).map(item =>
      item.state === "queued" ? { ...item, waitForRunId: nextRunId, retryAt: undefined, retries: undefined } : item));
  }, [queueStore, user.id, workspace.id, sessionId]);
  const reconcileQueuedSupplements = useCallback((selectedSessionId) => {
    queueStore.update(items => {
      const remaining = items.filter(item => item.state !== "supplement" || !hasCommittedSupplement(
        { supplementId: item.id, sessionId: selectedSessionId, agentRunId: item.supplementRunId }, selectedSessionId,
        transcriptStore.getListSnapshot().blockIds, transcriptStore.getBlockSnapshot));
      return remaining.length === items.length ? items : remaining;
    });
  }, [queueStore, transcriptStore]);
  const sourceSelection = useMemo(() => createChatSourceSelection(user.id, workspace.id), [user.id, workspace.id]);
  const selectedSourceIds = useSyncExternalStore(sourceSelection.subscribe, sourceSelection.getSnapshot, sourceSelection.getSnapshot);
  useEffect(() => {
    if (visible) sourceSelection.migrateLegacy(requestScopeKey);
  }, [sourceSelection, visible, requestScopeKey]);
  const composerSources = useComposerSources(workspace.id, JSON.stringify([user.id, requestScopeKey]), visible, selectedSourceIds.length > 0);
  const [rejectedSubmissionScopes, setRejectedSubmissionScopes] = useState(() => new Set());
  const [pendingUserMessage, setPendingUserMessage] = useState(null);
  const [pendingSupplements, setPendingSupplements] = useState([]);
  const pendingUserMessageRef = useRef(null);
  useEffect(() => { pendingUserMessageRef.current = pendingUserMessage; }, [pendingUserMessage]);
  const [workTime, setWorkTime] = useState(null);
  const [workActivity, setWorkActivity] = useState(null);
  const [pendingQuestion, setPendingQuestion] = useState(null);
  const answeredQuestionIdsRef = useRef(new Set());
  const enterStartsNewLine = useEnterStartsNewLine(user.id);
  const [composerError, setComposerError] = useState("");
  const [conversationError, setConversationError] = useState("");
  const [navigationError, setNavigationError] = useState(false);
  const chatPanelId = useId();
  const browsing = Boolean(catalogContent) || overlayOnly;
  const contextPanelAvailable = visible && !chatFloating && !browsing;
  const [navigationLoaded, setNavigationLoaded] = useState(false);
  const [olderHistoryError, setOlderHistoryError] = useState(false);
  const [sending, setSending] = useState(false);
  const [uploadingAttachment, setUploadingAttachment] = useState(false);
  const [attachmentPreview, setAttachmentPreview] = useState(null);
  const sessionActions = useSessionNavigationActions({ scopeKey: JSON.stringify([workspace.id]), sessions, onChangeSessions: setSessions, onDeleted: onSessionDeleted });
  const rowActions = useNavigationRowActions(sessionActions);
  const { deletingSessionId, deleteConfirmationSessionId, setDeleteConfirmationSessionId, setEditingSessionId, setOpenSessionMenuId, markSessionRead, deleteSession } = sessionActions;
  const [loadingHistory, setLoadingHistory] = useState(!workspaceDraft);
  const [loadingOlderHistory, setLoadingOlderHistory] = useState(false);
  const [activeTranscriptRun, setActiveTranscriptRun] = useState(null);
  const [contextPanel, setContextPanel] = useState(CLOSED_CONTEXT_PANEL);
  const [filePreviewOpen, setFilePreviewOpen] = useState(false);
  const [infoSessionId, setInfoSessionId] = useState(null);
  const infoPanelId = useId();
  const infoAvailable = contextPanelAvailable && Boolean(sessionId);
  const infoOpen = infoAvailable && infoSessionId === sessionId;
  const previewPanelId = useId();
  const previewToggleRef = useRef(null);
  const [browserPanelWidthPx, setBrowserPanelWidthPx] = useState(null);
  const isSidebarOpen = useSidebarOpen(workspaceNavigation);
  const setIsSidebarOpen = workspaceNavigation.setDesktopOpen;
  const initialSidebarProgress = useRef(isSidebarOpen ? 1 : 0).current;
  const compactLayout = useCompactWorkspaceLayout();
  const [drawerFor, setDrawerFor] = useState(null);
  const workbenchRef = useRef(null);
  const transcriptRef = useRef(null);
  const sidebarRef = useRef(null);
  const search = useWorkspaceSearch(navigationKey, visible || Boolean(catalogContent));
  const drawerOpen = compactLayout && drawerFor === navigationKey && !search.open && (visible || Boolean(catalogContent));
  useWorkbenchProgress(workbenchRef, "--workspace-sidebar-progress", isSidebarOpen,
    { initial: initialSidebarProgress, duration: 0.22, immediate: compactLayout });
  useWorkbenchProgress(workbenchRef, "--workspace-preview-progress", contextPanelAvailable && filePreviewOpen,
    { initial: 0, duration: 0.24, immediate: !contextPanelAvailable });
  useLayoutEffect(() => {
    const drawer = sidebarRef.current;
    if (!compactLayout || !drawer) return;
    if (drawerOpen && !drawer.open) drawer.showModal();
    else if (!drawerOpen && drawer.open) drawer.close();
  }, [compactLayout, drawerOpen]);
  const attachmentDialogRef = useModalDialog({ open: visible && Boolean(attachmentPreview), onClose: () => setAttachmentPreview(null) });
  const previewRequestIdRef = useRef(0);
  const citationPreviewRequestRef = useRef(null);
  const activeSessionIdRef = useRef(sessionId);
  const activeTranscriptRunRef = useRef(activeTranscriptRun);
  const olderHistoryRequestRef = useRef(null);
  activeSessionIdRef.current = sessionId;
  activeTranscriptRunRef.current = activeTranscriptRun;
  const updateActiveTranscriptRun = useCallback((next) => {
    activeTranscriptRunRef.current = next;
    setActiveTranscriptRun(next);
  }, []);

  const currentModel = useMemo(() => models.find((model) => model.id === modelId), [models, modelId]);
  const modelGroups = useMemo(() => {
    const groups = new Map();
    models.forEach((model) => {
      const provider = model.providerId || "builtin";
      const providerModels = groups.get(provider) || [];
      providerModels.push(model);
      groups.set(provider, providerModels);
    });
    return [...groups].map(([provider, providerModels]) => ({
      provider,
      label: providerModels[0].providerDisplayName || t("appRoute.models"),
      models: providerModels,
    }));
  }, [models, t]);
  const thinkingMode = useMemo(() => effortSelection?.userId === user.id && effortSelection.workspaceId === workspace.id
    && effortSelection.modelId === currentModel?.id && currentModel?.thinkingModes?.includes(effortSelection.mode)
    ? effortSelection.mode : readModelThinkingMode(user.id, workspace.id, currentModel), [effortSelection, currentModel, user.id, workspace.id]);
  const selectThinkingMode = useCallback((mode) => {
    if (!currentModel) return;
    writeModelThinkingMode(user.id, workspace.id, currentModel, mode);
    setEffortSelection({ userId: user.id, workspaceId: workspace.id, modelId: currentModel.id, mode });
  }, [currentModel, user.id, workspace.id]);
  const selectModel = useCallback((id) => {
    const selected = models.find((model) => model.id === id);
    if (selected) writePreferredModelIdentity(user.id, workspace.id, selected);
    setModelId(id);
  }, [models, user.id, workspace.id]);
  const acceptedTarget = acceptedRunTarget && (!sessionId || acceptedRunTarget.sessionId === sessionId)
    ? acceptedRunTarget : null;
  const activeAgentRunId = acceptedTarget?.agentRunId || activeTranscriptRun?.agentRunId || "";
  const hasActiveAgentRun = Boolean(activeAgentRunId);
  const acceptRunTarget = useCallback((receipt) => {
    runControlRevisionRef.current += 1;
    if (terminalRunIdsRef.current.has(receipt.agentRunId)) return;
    currentRunIdentityRef.current = receipt.agentRunId;
    const target = { sessionId: receipt.sessionId, agentRunId: receipt.agentRunId };
    acceptedRunTargetRef.current = target;
    setAcceptedRunTarget(target);
  }, []);
  const clearRunControl = useCallback(() => {
    runControlRevisionRef.current += 1;
    acceptedRunTargetRef.current = null;
    setAcceptedRunTarget(null);
    terminalRunIdsRef.current.clear();
    currentRunIdentityRef.current = undefined;
    messageRequestRef.current = null;
    auxiliaryRequestRef.current = null;
  }, []);
  const knownRunControl = useMemo(() => {
    if (!activeAgentRunId || !sessionId || (submissionSnapshot.target?.sessionId === sessionId
      && submissionSnapshot.target.agentRunId === activeAgentRunId)) return submissionControl;
    const key = JSON.stringify([user.id, workspace.id, sessionId, activeAgentRunId]);
    if (!knownRunControlsRef.current.has(key)) knownRunControlsRef.current.set(key, new SubmissionControl({
      operations: { pending: () => null, recover: async () => null },
      scope: { userId: user.id, workspaceId: workspace.id, controlId: JSON.stringify([sessionId, activeAgentRunId]) }, cancel: cancelSubmission,
    }));
    return knownRunControlsRef.current.get(key);
  }, [activeAgentRunId, sessionId, submissionControl, submissionSnapshot.target?.sessionId, submissionSnapshot.target?.agentRunId, user.id, workspace.id, cancelSubmission]);
  const knownRunSnapshot = useSyncExternalStore(knownRunControl.subscribe, knownRunControl.getSnapshot, knownRunControl.getSnapshot);
  const submissionIsVisible = submissionSnapshot.target
    ? submissionSnapshot.target.sessionId === sessionId || (!sessionId && submissionOriginRef.current?.scope === requestScopeRef.current)
    : submissionOriginRef.current?.scope === requestScopeRef.current;
  const useSubmissionControl = requestScopeRef.current.active && submissionIsVisible
    && (!activeAgentRunId || submissionSnapshot.target?.agentRunId === activeAgentRunId);
  const currentControl = useSubmissionControl ? submissionControl : knownRunControl;
  const controlSnapshot = useSubmissionControl ? submissionSnapshot : knownRunSnapshot;
  const controlApplies = useSubmissionControl || Boolean(activeAgentRunId && sessionId);
  const controlPending = controlApplies && !["idle", "terminal", "rejected"].includes(controlSnapshot.phase);
  const cancellingAgentRunId = controlApplies && controlSnapshot.phase === "cancelling"
    ? controlSnapshot.target?.agentRunId || "pending" : "";
  const recordRunTerminal = useCallback((target) => {
    const key = JSON.stringify([target.sessionId, target.agentRunId]);
    terminalFactsRef.current.set(key, target);
    setPendingSupplements(items => {
      const remaining = items.filter(item => item.sessionId !== target.sessionId || item.agentRunId !== target.agentRunId);
      return remaining.length === items.length ? items : remaining;
    });
    const pendingOperation = operations.pending();
    if (pendingOperation?.receipt?.sessionId === target.sessionId && pendingOperation.receipt.agentRunId === target.agentRunId) {
      operations.complete(pendingOperation.operationId);
    }
    submissionControl.observeTerminal(target);
    const known = knownRunControlsRef.current.get(JSON.stringify([user.id, workspace.id, target.sessionId, target.agentRunId]));
    known?.observeTerminal(target);
    const binding = pendingBindingRef.current;
    if (binding?.sessionId === target.sessionId && binding.agentRunId === target.agentRunId
      && activeSessionIdRef.current === target.sessionId && messageRequestRef.current === binding.request) {
      messageRequestRef.current = null;
      setSending(false);
    }
    setPendingUserMessage(value => {
      if (!value || value.agentRunId !== target.agentRunId
        || (value.sessionId !== target.sessionId && !(value.sessionId === null && binding?.sessionId === target.sessionId && binding.agentRunId === target.agentRunId))) return value;
      const completedAtMs = target.completedAtMs ?? value.completedAtMs ?? Date.now();
      if (value.status === target.status && value.completedAtMs === completedAtMs) return value;
      return { ...value, status: target.status, completedAtMs };
    });
  }, [operations, submissionControl, user.id, workspace.id]);
  useEffect(() => {
    if (activeAgentRunId && sessionId) knownRunControl.setTarget({ sessionId, agentRunId: activeAgentRunId });
  }, [knownRunControl, activeAgentRunId, sessionId]);
  useEffect(() => {
    if (submissionControl.getSnapshot().stopRequested && submissionControl.getSnapshot().phase === "unknown") void submissionControl.recover();
  }, [submissionControl]);
  useEffect(() => {
    if (!controlApplies || controlSnapshot.phase !== "terminal" || !controlSnapshot.target || !controlSnapshot.terminal) return;
    const target = { ...controlSnapshot.target, ...controlSnapshot.terminal };
    recordRunTerminal(target);
    if (activeSessionIdRef.current !== target.sessionId) return;
    if (acceptedRunTargetRef.current?.agentRunId === target.agentRunId) {
      acceptedRunTargetRef.current = null; setAcceptedRunTarget(null);
    }
    if (activeTranscriptRunRef.current?.agentRunId === target.agentRunId) updateActiveTranscriptRun(null);
    runControlRevisionRef.current += 1;
    terminalRunIdsRef.current.add(target.agentRunId);
    if (currentRunIdentityRef.current === target.agentRunId) currentRunIdentityRef.current = null;
    setRunControlAttempt(value => value + 1);
  }, [controlApplies, controlSnapshot.phase, controlSnapshot.target, controlSnapshot.terminal, recordRunTerminal, updateActiveTranscriptRun]);
  const pendingAttachments = useMemo(
    () => pendingAttachmentIds
      .map((id) => assets.find((link) => link.id === id))
      .filter(Boolean),
    [assets, pendingAttachmentIds],
  );
  const activeSession = sessions.find((candidate) => candidate.id === sessionId);
  useEffect(() => {
    if (workspaceDraft && sessionId) onReplaceDraftTab?.(sessionId);
  }, [workspaceDraft, sessionId, onReplaceDraftTab]);

  const acceptModels = useCallback((nextModels) => {
    const previousModels = modelsRef.current;
    modelsRef.current = nextModels;
    setModels(nextModels);
    setModelId((current) => {
      if (nextModels.some((model) => model.id === current)) return current;
      if (!current) {
        if (previousModels.length) return "";
        const preferred = readPreferredModelIdentity(user.id, workspace.id);
        return nextModels.find((model) => JSON.stringify([model.providerId, model.modelName]) === preferred)?.id
          || "";
      }
      const previous = previousModels.find((model) => model.id === current);
      return nextModels.find((model) =>
        model.providerId === previous?.providerId && model.modelName === previous?.modelName
      )?.id || "";
    });
  }, [user.id, workspace.id]);

  const clearContextPanel = useCallback(() => {
    previewRequestIdRef.current += 1;
    citationPreviewRequestRef.current?.abort();
    setFilePreviewOpen(false);
    setContextPanel(CLOSED_CONTEXT_PANEL);
  }, []);
  useEffect(() => () => citationPreviewRequestRef.current?.abort(), []);
  const toggleFilePreview = useCallback(() => {
    transcriptRef.current?.preserveReadingPosition();
    setFilePreviewOpen(open => !open);
  }, []);
  const clearConversationProjection = useCallback(() => {
    transcriptStore.clear();
    toolOperations.clear();
    clearTranscriptContentRangeCache();
    updateActiveTranscriptRun(null);
    setWorkActivity(null);
    setPendingQuestion(null);
    olderHistoryRequestRef.current?.controller.abort();
    olderHistoryRequestRef.current = null;
    setOlderHistoryError(false);
    setConversationError("");
    setAssets([]);
    setAssetsUnavailable(false);
    setPendingAttachmentIds([]);
    setPendingUploadFiles([]);
  }, [transcriptStore, toolOperations, updateActiveTranscriptRun]);
  const stopActiveStream = useCallback(() => {
    streamAbortRef.current?.abort();
    chatControllerRef.current?.dispose();
  }, []);
  const reportModelLoadError = useEffectEvent(() => setComposerError(t("appRoute.unableToRefreshModelsPleaseTryAgain")));
  const markSelectedSessionRead = useEffectEvent(markSessionRead);

  // biome-ignore lint/correctness/useExhaustiveDependencies: The version is an explicit refresh signal from retained settings routes.
  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const data = await apiResponse(`/api/models?workspaceId=${encodeURIComponent(workspace.id)}`, { signal: controller.signal }).then(response => response.json());
        if (!controller.signal.aborted) {
          acceptModels(data.models);
        }
      } catch {
        if (!controller.signal.aborted) reportModelLoadError();
      }
    }
    load();
    return () => controller.abort();
  }, [modelsVersion, acceptModels, workspace.id]);

  useEffect(() => {
    if (contextPanel.mode !== "filePreview" || !contextPanel.objectUrl) return undefined;
    return () => URL.revokeObjectURL(contextPanel.objectUrl);
  }, [contextPanel]);

  useEffect(() => {
    if (!contextPanelAvailable || search.open || !filePreviewOpen) return undefined;
    const closeOnEscape = (event) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (document.getElementById(previewPanelId)?.contains(document.activeElement)) {
        previewToggleRef.current?.focus();
      }
      toggleFilePreview();
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [contextPanelAvailable, search.open, filePreviewOpen, previewPanelId, toggleFilePreview]);

  useEffect(() => {
    requestScopeRef.current.active = true;
    return () => {
      requestScopeRef.current.active = false;
      stopActiveStream();
    };
  }, [stopActiveStream]);

  useLayoutEffect(() => {
    if (!startFresh && requestedSessionId && acceptedRouteSessionIdRef.current === requestedSessionId) {
      acceptedRouteSessionIdRef.current = "";
      setLoadingHistory(false);
      return undefined;
    }
    const previousController = chatControllerRef.current;
    const previousView = previousController?.captureAppliedView();
    if (previousView && previousController.identity.sessionId) sessionViewCache.set(previousController.identity.sessionId, previousView);
    setComposerError("");
    setLoadingHistory(!workspaceDraft);
    clearRunControl();
    acceptedRouteSessionIdRef.current = "";
    setSessionId(workspaceDraft || startFresh ? "" : requestedSessionId);
    setInfoSessionId(null);
    clearConversationProjection();
    resumedViewRef.current = !workspaceDraft && !startFresh && requestedSessionId ? sessionViewCache.get(requestedSessionId) ?? null : null;
    resumedViewRef.current?.restore();
    setReadableThrough("0");
    setReadingLatest(true);
    setSending(false);
    setEditingSessionId("");
    setOpenSessionMenuId("");
    clearContextPanel();
  }, [workspaceDraft, requestedSessionId, startFresh, sessionViewCache, clearConversationProjection, clearContextPanel, clearRunControl, setEditingSessionId, setOpenSessionMenuId]);

  const selectInitialDirectory = useEffectEvent(navigation => {
    if (!workspaceDraft && !startFresh && !requestedSessionId && !activeSessionIdRef.current) {
      setSessionId(navigation[0]?.id || "");
      if (!navigation.length) setLoadingHistory(false);
    }
  });
  const selectPushedDirectory = useEffectEvent(navigation => {
    if (!workspaceDraft && !startFresh) {
      setSessionId(navigation.find(session => session.id === requestedSessionId)?.id || navigation[0]?.id || "");
    }
  });
  useEffect(() => {
    let active = true;
    setNavigationError(false);
    const scope = navigationSnapshotRef.current;
    Promise.all([
      apiResponse(`/api/workspaces/${workspace.id}/sessions`).then((response) => response.json()),
      apiResponse(`/api/workspaces/${workspace.id}/session-projects`).then((response) => response.json()),
    ])
      .then(([data, projectData]) => {
        if (!active || !requestScopeRef.current.active || navigationSnapshotRef.current !== scope) return;
        if (!Array.isArray(data.sessions) || !Array.isArray(projectData.projects)) throw new Error("session_navigation_response_invalid");
        const navigation = navigationSnapshotRef.current.sessions ?? data.sessions;
        if (navigationSnapshotRef.current.sessions === null) setSessions(navigation);
        setProjects(projectData.projects);
        setNavigationLoaded(true);
        // Only an entry without an explicit Session chooses a first row.
        // A late workspace response never changes an explicit current selection.
        selectInitialDirectory(navigation);
      })
      .catch(() => {
        if (!active || !requestScopeRef.current.active || navigationSnapshotRef.current !== scope) return;
        setNavigationError(true);
      });
    return () => { active = false; };
  }, [workspace.id, setSessions, setProjects]);

  useEffect(() => {
    if (requestedPrompt && !draftStore.getSnapshot()) draftStore.setDraft(requestedPrompt);
  }, [requestedPrompt, draftStore]);

  useEffect(() => {
    if (!startFresh || loadingHistory || !workspace || !modelId) return;
    window.requestAnimationFrame(() => document.getElementById("messageDraft")?.focus());
  }, [loadingHistory, modelId, startFresh, workspace]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: Pending acknowledgements and their cache retire when the reader identity changes.
  const readController = useMemo(() => new SessionReadController({
    send: async (session, throughSequence, signal) => {
      const data = await apiJson(`/api/sessions/${encodeURIComponent(session.id)}/read`, {
        method: "POST", body: JSON.stringify({ throughSequence }), signal,
      });
      return data.session;
    },
    onAcknowledged: record => setSessions(items => items.map(item => {
      if (item.id !== record.id) return item;
      const attention = Object.fromEntries(["latestAttentionSequence", "readThroughSequence", "attentionRevision", "isManuallyUnread", "isUnread"].map(key => [key, record[key]]));
      return mergeSessionAttention(item, { ...item, ...attention });
    })),
  }), [user.id, workspace.id]);
  useEffect(() => () => readController.dispose(), [readController]);
  useEffect(() => {
    if (typeof document === "undefined") return undefined;
    const visibilityTarget = document;
    const focusTarget = window;
    const update = () => setPageVisible(!visibilityTarget.hidden);
    visibilityTarget.addEventListener("visibilitychange", update);
    focusTarget.addEventListener("focus", update);
    return () => { visibilityTarget.removeEventListener("visibilitychange", update); focusTarget.removeEventListener("focus", update); };
  }, []);
  useEffect(() => {
    const canObserve = visible && pageVisible && !loadingHistory && !searchEventId;
    if (activeSession && canObserve && readingLatest && BigInt(readableThrough) >= BigInt(activeSession.latestAttentionSequence)) {
      const entered = enteredReadRef.current;
      if (entered.sessionId === sessionId && !entered.handled) {
        entered.handled = true;
        if (activeSession.isManuallyUnread) markSelectedSessionRead(activeSession);
      }
    }
    readController.observe({ session: activeSession ?? null, visible: canObserve, readingLatest, appliedSourceHighWater: readableThrough });
  }, [activeSession, loadingHistory, pageVisible, readingLatest, readableThrough, readController, sessionId, visible, searchEventId]);

  const handlePresentationFailure = useCallback((errorValue, targetSessionId) => {
    if (errorValue?.name === "AbortError" || (targetSessionId || "") !== activeSessionIdRef.current) return;
    stopActiveStream();
    const accessDenied = [401, 403].includes(errorValue?.status)
      || (errorValue?.status === 404 && errorValue.message === "presentation_scope_not_found");
    if (accessDenied) {
      requestScopeRef.current.active = false;
      readController.dispose();
      sessionViewCache.clear();
      resumedViewRef.current = null;
      navigationSnapshotRef.current.sessions = [];
      setSessions([]); setProjects([]); setReadableThrough("0");
      clearConversationProjection(); clearRunControl(); setWorkTime(null);
      setSending(false);
    }
    setLoadingHistory(false);
    if (accessDenied) setConversationError("appRoute.conversationAccessLost");
    else setConversationError(value => value === "operations.acceptedReadFailed" ? value : "appRoute.historyUnavailable");
  }, [clearConversationProjection, clearRunControl, stopActiveStream, readController, sessionViewCache, setSessions, setProjects]);

  const restorePresentationSnapshot = useCallback(async (tail, signal, isCurrent) => {
    const previous = transcriptStore.getListSnapshot();
    const boundary = transcriptStore.getBlockSnapshot(previous.blockIds[0]);
    const stillCurrent = () => {
      if (signal.aborted || !isCurrent() || transcriptStore.getListSnapshot().viewEpoch !== previous.viewEpoch) {
        throw new DOMException("Aborted", "AbortError");
      }
    };
    olderHistoryRequestRef.current?.controller.abort();
    olderHistoryRequestRef.current = null;
    setLoadingOlderHistory(false);
    const identity = { sessionId: tail.sessionId, projectionVersion: tail.projectionVersion, projectionGeneration: tail.projectionGeneration, sourceHighWater: tail.sourceHighWater };
    const olderPages = [];
    const seen = new Set();
    let oldest = tail.blocks[0];
    let cursor = tail.olderCursor;
    while (boundary && cursor !== null && (!oldest || compareTranscriptBlocks(oldest, boundary) > 0)) {
      stillCurrent();
      if (seen.has(cursor)) throw new Error("transcript recovery cursor made no progress");
      seen.add(cursor);
      const page = await transcriptTransport.loadOlder(identity, cursor, signal);
      stillCurrent();
      if ((!page.blocks.length && page.hasOlder) || page.olderCursor === cursor) throw new Error("transcript recovery page made no progress");
      const last = page.blocks.at(-1);
      if (last && oldest && compareTranscriptBlocks(last, oldest) >= 0) throw new Error("transcript recovery pages overlap");
      olderPages.push(page); oldest = page.blocks[0] ?? oldest; cursor = page.olderCursor;
    }
    stillCurrent();
    return transcriptStore.openTail(tail, olderPages);
  }, [transcriptStore, transcriptTransport]);

  useEffect(() => {
    if (!presentationAllowed) return undefined;
    const abortController = new AbortController();
    streamAbortRef.current = abortController;
    let active = true;
    const scope = presentationScopeKey;
    const isCurrent = () => active && requestScopeRef.current.active && !abortController.signal.aborted && presentationScopeRef.current === scope;
    const selectedSessionId = sessionId || null;
    let presentedRunId = null;
    let connection = 0;
    let childRevision = "0";
    function refreshSubagents() {
      if (isCurrent() && selectedSessionId) {
        setSubagentsVersion({ sessionId: selectedSessionId, revision: `${connection}:${childRevision}` });
      }
    }
    const current = transcriptStore.getListSnapshot();
    if (current.sessionId !== selectedSessionId) {
      clearConversationProjection();
      setReadableThrough("0");
      setReadingLatest(true);
    }
    setLoadingHistory(Boolean(selectedSessionId && (current.sessionId !== selectedSessionId || resumedViewRef.current)));
    if (selectedSessionId) {
      const url = `/api/sessions/${encodeURIComponent(selectedSessionId)}`;
      const options = { signal: abortController.signal };
      apiResponse(url, options).then(response => response.json()).then(sessionData => {
        if (!isCurrent()) return;
        if (sessionData.session?.id !== selectedSessionId || sessionData.session.workspaceId !== workspace.id) throw new Error("session_response_invalid");
        setSessions(items => sortSessions(upsertBy(items, "id", sessionData.session)));
      }).catch(errorValue => {
        if (!isCurrent() || errorValue?.name === "AbortError") return;
        const status = errorValue?.status;
        if ([401, 403].includes(status)) { handlePresentationFailure(errorValue, selectedSessionId); return; }
        // Presentation navigation also provides the Session summary.
        if (errorValue instanceof TypeError || errorValue?.name === "TimeoutError"
          || status === 408 || status === 429 || status >= 500) return;
        setConversationError(value => value || "appRoute.sessionDetailsUnavailable");
      });
      apiResponse(`${url}/assets`, options).then(response => response.json()).then(assetData => {
        if (!isCurrent()) return;
        setAssets(assetData.assets);
        setAssetsUnavailable(false);
      }).catch(errorValue => {
        if (isCurrent() && errorValue?.name !== "AbortError") setAssetsUnavailable(true);
      });
    }
    const resumedCursor = resumedViewRef.current?.cursor ?? null;
    resumedViewRef.current = null;
    const controller = new WorkspacePresentationController({
      workspaceId: workspace.id, sessionId: selectedSessionId,
      store: transcriptStore, signal: abortController.signal, isCurrent,
      cursor: selectedSessionId ? resumedCursor : null,
      applySnapshot: (page, signal) => restorePresentationSnapshot(page, signal, isCurrent),
      onSnapshot: () => {
        if (!isCurrent()) return;
        setLoadingHistory(false);
        if (hasCommittedPendingMessage(pendingUserMessageRef.current, selectedSessionId, transcriptStore.getListSnapshot().blockIds, transcriptStore.getBlockSnapshot)) setPendingUserMessage(null);
        setPendingSupplements(items => {
          const remaining = items.filter(item => !hasCommittedSupplement(item, selectedSessionId, transcriptStore.getListSnapshot().blockIds, transcriptStore.getBlockSnapshot));
          return remaining.length === items.length ? items : remaining;
        });
        reconcileQueuedSupplements(selectedSessionId);
        const pending = operations.pending();
        if (pending?.receipt?.sessionId === selectedSessionId) {
          acceptQueuedMessage(pending.operationId, pending.receipt.agentRunId);
          operations.complete(pending.operationId);
        }
      },
      onNavigation: next => {
        if (!isCurrent()) return;
        navigationSnapshotRef.current.sessions = next;
        setSessions(next);
        setNavigationError(false);
        if (selectedSessionId === null) selectPushedDirectory(next);
      },
      onViewRevision: revision => {
        if (!isCurrent()) return;
        setContextVersion({ sessionId: selectedSessionId, revision: revision.contextRevision });
        childRevision = revision.subagentsRevision;
        refreshSubagents();
      },
      onOperation: detail => { if (isCurrent()) toolOperations.applyPresentationDetail(detail); },
      onCheckpoint: checkpoint => {
        if (!isCurrent() || selectedSessionId === null) return;
        runControlRevisionRef.current += 1;
        const run = checkpoint.agentRun;
        const active = run && ["queued", "running"].includes(run.status);
        const currentId = currentRunIdentityRef.current;
        if (run && !active) recordRunTerminal({ sessionId: selectedSessionId, agentRunId: run.agentRunId, status: run.status,
          ...(run.completedAt ? { completedAtMs: Date.parse(run.completedAt) } : {}) });
        if (active && terminalRunIdsRef.current.has(run.agentRunId)) return;
        if (active && currentId !== undefined && currentId !== run.agentRunId
          || !run && currentId) {
          // HTTP reads and presentation have no shared response order. Keep the
          // confirmed target until a fresh current-state read resolves a conflict.
          setRunControlAttempt(value => value + 1);
          return;
        }
        if (run && !active) {
          terminalRunIdsRef.current.add(run.agentRunId);
          if (currentId && currentId !== run.agentRunId) return;
        }
        presentedRunId = run?.agentRunId ?? null;
        if (active) setWorkActivity(value => value?.agentRunId === run.agentRunId ? value : null);
        currentRunIdentityRef.current = active ? run.agentRunId : null;
        if (run && acceptedRunTargetRef.current?.agentRunId === run.agentRunId) {
          acceptedRunTargetRef.current = null;
          setAcceptedRunTarget(null);
        }
        updateActiveTranscriptRun(active ? run : null);
        if (!active) {
          setWorkActivity(null);
          setPendingQuestion(null);
        }
        if (active && run.startedAt) setWorkTime(value => ({ ...value, sessionId: selectedSessionId, startedAtMs: Date.parse(run.startedAt), completedAtMs: null }));
        if (!active && run?.completedAt) setWorkTime(value => ({ ...value, sessionId: selectedSessionId, completedAtMs: Date.parse(run.completedAt) }));
      },
      onActivity: activity => {
        if (!isCurrent() || selectedSessionId === null || presentedRunId !== activity.agentRunId) return;
        if (activity.activity === null) {
          setWorkActivity(value => value?.agentRunId === activity.agentRunId ? null : value);
          return;
        }
        if (activity.activity === "preserving" || currentRunIdentityRef.current !== activity.agentRunId
          || terminalRunIdsRef.current.has(activity.agentRunId)) return;
        setWorkActivity({ sessionId: selectedSessionId, agentRunId: activity.agentRunId, activity: activity.activity });
      },
      onQuestion: frame => {
        if (!isCurrent() || selectedSessionId === null || currentRunIdentityRef.current !== frame.agentRunId
          || terminalRunIdsRef.current.has(frame.agentRunId)) return;
        if (frame.question && answeredQuestionIdsRef.current.has(frame.question.continuationId)) return;
        setPendingQuestion(frame.question ? { ...frame.question, sessionId: selectedSessionId, agentRunId: frame.agentRunId } : null);
      },
      onApplied: checkpoint => {
        if (!isCurrent()) return;
        const view = controller.captureAppliedView();
        if (view && selectedSessionId) sessionViewCache.set(selectedSessionId, view);
        if (hasCommittedPendingMessage(pendingUserMessageRef.current, selectedSessionId, transcriptStore.getListSnapshot().blockIds, transcriptStore.getBlockSnapshot)) setPendingUserMessage(null);
        setPendingSupplements(items => {
          const remaining = items.filter(item => !hasCommittedSupplement(item, selectedSessionId, transcriptStore.getListSnapshot().blockIds, transcriptStore.getBlockSnapshot));
          return remaining.length === items.length ? items : remaining;
        });
        reconcileQueuedSupplements(selectedSessionId);
        setReadableThrough(checkpoint.sourceHighWater);
        setLoadingHistory(false);
      },
      onReset: () => { if (selectedSessionId) sessionViewCache.delete(selectedSessionId); resumedViewRef.current = null; },
    });
    chatControllerRef.current = controller;
    void streamWorkspacePresentation({
      workspaceId: workspace.id, sessionId: selectedSessionId,
      controller, signal: abortController.signal,
      onReconnect: () => { connection++; refreshSubagents(); },
    }).catch(errorValue => { if (isCurrent()) handlePresentationFailure(errorValue, selectedSessionId); });
    return () => { active = false; abortController.abort(); controller.dispose(); };
  }, [presentationAllowed, presentationScopeKey, sessionId, workspace.id, operations, transcriptStore, toolOperations, clearConversationProjection, updateActiveTranscriptRun, restorePresentationSnapshot, handlePresentationFailure, recordRunTerminal, sessionViewCache, setSessions, acceptQueuedMessage, reconcileQueuedSupplements]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: Route ownership and Run reconciliation require fresh reads; pending input is captured at each read.
  useEffect(() => {
    if (!sessionId || !requestScopeRef.current.active) return;
    const controller = new AbortController();
    const scope = requestScopeRef.current;
    const revision = runControlRevisionRef.current;
    const pendingAtRead = new Set(pendingSupplements.filter(item => item.sessionId === sessionId));
    const isCurrentScope = () => !controller.signal.aborted && scope.active && requestScopeRef.current === scope
      && activeSessionIdRef.current === sessionId;
    const isCurrentRead = () => isCurrentScope() && runControlRevisionRef.current === revision;
    // Zero is a valid source waterline; this endpoint reads current Run state.
    transcriptTransport.loadActiveAgentRun({ sessionId, sourceHighWater: "0" }, controller.signal)
      .then(({ agentRun, pendingSupplements: restored }) => {
        // Presentation checkpoints can arrive while this read is in flight.
        // They fence Run control, but do not invalidate accepted input identities.
        if (!isCurrentScope()) return;
        if (agentRun && !terminalFactsRef.current.has(JSON.stringify([sessionId, agentRun.agentRunId]))) {
          const receivedIds = new Set(restored.map(item => item.supplementId));
          queueStore.update(items => items.some(item => item.state === "supplement" && item.supplementRunId === agentRun.agentRunId && receivedIds.has(item.id))
            ? items.filter(item => item.state !== "supplement" || item.supplementRunId !== agentRun.agentRunId || !receivedIds.has(item.id)) : items);
        }
        if (agentRun) setPendingSupplements(items => {
          if (terminalFactsRef.current.has(JSON.stringify([sessionId, agentRun.agentRunId]))) return items;
          const received = restored.map(item => ({ supplementId: item.supplementId, text: item.message, attachmentRefs: item.attachmentRefs,
            sessionId, agentRunId: agentRun.agentRunId }));
          return [...received, ...items.filter(item => !received.some(other => other.sessionId === item.sessionId
            && other.agentRunId === item.agentRunId && other.supplementId === item.supplementId))]
            .filter(item => !hasCommittedSupplement(item, sessionId, transcriptStore.getListSnapshot().blockIds, transcriptStore.getBlockSnapshot));
        });
        if (!agentRun && pendingAtRead.size) setPendingSupplements(items => {
          // An empty read cannot retire input submitted after it started or after a newer Run fact.
          if (!isCurrentRead()) return items;
          return items.filter(item => !pendingAtRead.has(item));
        });
        if (!isCurrentRead()) return;
        const currentRun = agentRun && !terminalRunIdsRef.current.has(agentRun.agentRunId) ? agentRun : null;
        currentRunIdentityRef.current = currentRun?.agentRunId || null;
        updateActiveTranscriptRun(currentRun);
        acceptedRunTargetRef.current = null;
        setAcceptedRunTarget(null);
      }).catch(() => {
        // The presentation stream still owns live delivery and access checks.
        // A failed supplementary read cannot retire its current Run or scope.
      });
    return () => controller.abort();
  }, [sessionId, requestScopeKey, runControlAttempt, transcriptTransport, transcriptStore, updateActiveTranscriptRun, queueStore]);

  function startNewChat(projectId = "") {
    if (sending) return;
    if (!visible && workspaceDraft && !sessionId && !projectId) {
      navigate(location.pathname + location.search + (location.hash || ""));
      return;
    }
    clearRunControl();
    acceptedRouteSessionIdRef.current = "";
    if (sessionId) stopActiveStream();
    setSessionId("");
    setLoadingHistory(false);
    clearConversationProjection();
    setDraft("");
    setComposerError("");
    setEditingSessionId("");
    setOpenSessionMenuId("");
    clearContextPanel();
    const path = `${workspaceBase}/app${projectId ? `?${new URLSearchParams({ projectId })}` : ""}`;
    if (browsing && chatFloating) onSessionAccepted(path, null);
    else navigate(path);
  }

  function selectSession(target) {
    if (target?.id === sessionId) return;
    acceptedRouteSessionIdRef.current = "";
    setPendingUploadFiles([]);
    setEditingSessionId("");
    setOpenSessionMenuId("");
    clearContextPanel();
  }

  async function createProject(name) {
    const response = await apiResponse(`/api/workspaces/${workspace.id}/session-projects`, {
      method: "POST",
      body: JSON.stringify({ name }),
    });
    const data = await response.json();
    if (
      !data?.project
      || data.project.workspaceId !== workspace.id
    ) throw new Error("session_project_response_invalid");
    setProjects((items) => [...items, data.project]);
    return data.project;
  }

  function onSessionDeleted(targetSessionId, remainingSessions) {
    if (targetSessionId === sessionId) {
      clearRunControl();
      acceptedRouteSessionIdRef.current = "";
      clearConversationProjection();
      setDraft("");
      setLoadingHistory(true);
      const next = remainingSessions[0];
      if (browsing && chatFloating) onSessionAccepted(next ? sessionChatPath(workspace.id, next.id) : `${workspaceBase}/app`, next || null);
      else if (visible) navigate(next ? sessionChatPath(workspace.id, next.id) : `${workspaceBase}/app`);
      else setSessionId("");
      if (!visible || !next) setLoadingHistory(false);
      clearContextPanel();
    }
  }

  async function cancelActiveAgentRun() {
    queueStore.update(items => items.some(item => item.state === "queued")
      ? items.map(item => item.state === "queued" ? { ...item, state: "paused" } : item) : items);
    const targetSessionId = acceptedTarget?.sessionId || sessionId;
    if (activeAgentRunId && targetSessionId && currentControl !== submissionControl) {
      currentControl.setTarget({ sessionId: targetSessionId, agentRunId: activeAgentRunId });
    }
    if (!controlApplies && !messageRequestRef.current) {
      setRunControlAttempt(value => value + 1);
      return;
    }
    try { await currentControl.stop(); }
    catch { setRunControlAttempt(value => value + 1); }
  }

  function setSubmissionRejected(rejected) {
    setRejectedSubmissionScopes(scopes => {
      if (scopes.has(requestScopeKey) === rejected) return scopes;
      const next = new Set(scopes);
      if (rejected) next.add(requestScopeKey);
      else next.delete(requestScopeKey);
      return next;
    });
  }

  function updateQueuedMessage(id, update) {
    queueStore.update(items => items.map(item => item.id === id ? update(item) : item));
  }

  async function sendQueuedNow(item) {
    if (!sessionId || !activeAgentRunId || !requestScopeRef.current.active || messageRequestRef.current
      || auxiliaryRequestRef.current || operations.pending()
      || queueStore.getSnapshot()[0] !== item || item.state === "submitting" || controlSnapshot.stopRequested
      || (item.supplementRunId && item.supplementRunId !== activeAgentRunId)) return;
    const target = { supplementId: item.id, sessionId, agentRunId: activeAgentRunId, text: item.text, attachmentRefs: item.attachmentRefs };
    const scope = requestScopeRef.current;
    const isCurrent = () => scope.active && requestScopeRef.current === scope;
    updateQueuedMessage(item.id, current => ({ ...current, state: "supplement", supplementRunId: target.agentRunId }));
    auxiliaryRequestRef.current = item.id;
    setSending(true);
    setComposerError("");
    try {
      const response = await apiResponse(`/api/sessions/${encodeURIComponent(sessionId)}/agent-runs/${encodeURIComponent(target.agentRunId)}/supplements`, {
        method: "POST", body: JSON.stringify({ supplementId: item.id, message: item.text, attachmentRefs: item.attachmentRefs }),
      });
      const result = await response.json();
      if (!result || Object.keys(result).sort().join("|") !== "agentRunId|disposition|queuedCount|sessionId|supplementId"
        || result.agentRunId !== target.agentRunId || result.sessionId !== sessionId || result.supplementId !== item.id
        || !["accepted", "duplicate"].includes(result.disposition)
        || !Number.isInteger(result.queuedCount) || result.queuedCount < 0 || result.queuedCount > 8) {
        throw new Error("AgentRun supplement response is invalid");
      }
      if (isCurrent() && !terminalFactsRef.current.has(JSON.stringify([sessionId, target.agentRunId]))
        && !hasCommittedSupplement(target, sessionId, transcriptStore.getListSnapshot().blockIds, transcriptStore.getBlockSnapshot)) {
        setPendingSupplements(items => items.some(value => value.sessionId === target.sessionId
          && value.agentRunId === target.agentRunId && value.supplementId === target.supplementId) ? items : [...items, target]);
      }
      queueStore.update(items => items.filter(value => value.id !== item.id));
    } catch (error) {
      // An uncertain supplement is pinned to its original Run. Never send it as a new message.
      if (item.state !== "supplement" && [400, 401, 403, 404, 409, 422].includes(error?.status)) {
        updateQueuedMessage(item.id, current => ({ ...current, state: "paused", supplementRunId: undefined }));
      }
      if (isCurrent()) setComposerError(t("appRoute.unableToSendSupplementalInput"));
    } finally {
      if (auxiliaryRequestRef.current === item.id) auxiliaryRequestRef.current = null;
      if (isCurrent()) setSending(false);
    }
  }

  async function sendMessage(event, { queued = null, retryBlockId = null } = {}) {
    event?.preventDefault();
    if (!workspace || !requestScopeRef.current.active) return;
    const fromComposer = !queued && !retryBlockId;
    let operationId = queued?.id;
    if (retryBlockId) {
      const tail = transcriptStore.getListSnapshot();
      const runId = transcriptStore.getBlockSnapshot(retryBlockId)?.presentation?.agentRunId;
      if (!runId || !sessionId || activeSessionIdRef.current !== sessionId || tail.sessionId !== sessionId
        || tail.blockIds.at(-1) !== retryBlockId || searchEventId || currentRunIdentityRef.current !== null
        || hasActiveAgentRun || controlPending || queueStore.getSnapshot().length || operations.pending()) return;
      operationId = `retry-${runId}`;
    }
    const submittedDraft = draft;
    const text = retryBlockId ? "继续" : queued?.text ?? submittedDraft.trim();
    const attachmentRefs = fromComposer ? [...pendingAttachmentIds].sort() : queued?.attachmentRefs ?? [];
    const uploadFiles = fromComposer ? pendingUploadFiles : [];
    if (!text && !attachmentRefs.length && !uploadFiles.length) {
      document.getElementById?.("messageDraft")?.focus();
      return;
    }
    if (searchEventId) returnToLatest();
    if (messageRequestRef.current || auxiliaryRequestRef.current) return;
    if (loadingHistory || (!queued && uploadingAttachment)) return;
    const requestScope = requestScopeRef.current;
    let ownedSubmission = null;
    const isCurrentRequest = () => {
      const pathname = window.location.pathname;
      const currentSessionId = matchPath(`${workspaceBase}/sessions/:sessionId`, pathname)?.params.sessionId;
      const locationOwnsRequest = pathname === `${workspaceBase}/app`
        || currentSessionId === requestedSessionId
        || isWorkspaceCatalogPath(workspaceBase, pathname)
        || pathname.startsWith(`${workspaceBase}/settings/`);
      return locationOwnsRequest && requestScope.active && requestScopeRef.current === requestScope
        && (!ownedSubmission || messageRequestRef.current === ownedSubmission);
    };
    if (fromComposer && sessionId && (hasActiveAgentRun || queuedMessages.length) && !operations.pending()) {
      if (!modelId || uploadingAttachment) return;
      queueStore.update(items => [...items, { id: `queued-${crypto.randomUUID()}`, text, attachmentRefs,
        sourceIds: [...selectedSourceIds], modelId, thinkingMode, waitForRunId: activeAgentRunId,
        state: activeAgentRunId && !controlSnapshot.stopRequested && items[0]?.state !== "paused" ? "queued" : "paused" }]);
      setDraft("");
      setPendingAttachmentIds([]);
      setComposerError("");
      setSubmissionRejected(false);
      return;
    }
    if (!queued && operations.pending()?.operationId.startsWith("queued-")) {
      setComposerError(t("operations.deliveryUnconfirmed"));
      return;
    }
    if (queued && (hasActiveAgentRun || !sessionId || queueStore.getSnapshot()[0] !== queued
      || queued.state === "supplement" || (operations.pending() && operations.pending()?.operationId !== queued.id))) return;
    if (!(queued?.modelId ?? modelId)) return;
    const submissionSourceIds = queued?.sourceIds ?? selectedSourceIds;
    if (composerSources.items && submissionSourceIds.some(id => composerSources.items.get(id)?.status !== "ready")
      && !operations.pending()) {
      if (queued) updateQueuedMessage(queued.id, item => ({ ...item, state: "paused" }));
      setComposerError(t("composerSources.selectionUnavailable"));
      return;
    }
    let attemptId;
    try { attemptId = submissionControl.begin(); }
    catch { return; }
    const requestToken = { attemptId, scopeKey: requestScopeKey, scope: requestScope };
    messageRequestRef.current = requestToken;
    ownedSubmission = requestToken;
    submissionOriginRef.current = requestToken;
    pendingBindingRef.current = { request: requestToken, sessionId: null, agentRunId: null };
    setSending(true);
    const targetSessionId = !fromComposer ? sessionId : workspaceDraft || startFresh ? "new" : requestedSessionId || sessionId || "new";
    const submissionThinkingMode = queued?.thinkingMode ?? thinkingMode;
    setComposerError("");
    if (targetSessionId === "new") composerStartRectRef.current = composerRef.current?.getBoundingClientRect() || null;
    const startedAtMs = Date.now();
    setWorkTime({ startedAtMs, sessionId: targetSessionId });
    const pendingMessage = { text, startedAtMs, sessionId: targetSessionId === "new" ? null : targetSessionId, agentRunId: null,
      ...(queued ? { queueId: queued.id } : {}),
      attachmentRefs, localAttachments: uploadFiles };
    setPendingUserMessage(pendingMessage);
    if (queued) updateQueuedMessage(queued.id, item => ({ ...item, state: "submitting" }));
    else if (fromComposer) setDraft("");
    let accepted = false;
    try {
      const messageData = await submissionControl.submit(hooks => operations.submit(`/api/workspaces/${workspace.id}/sessions/${targetSessionId}/messages`, {
          text,
          ...(targetSessionId === "new" && requestedProjectId ? { projectId: requestedProjectId } : {}),
          modelConfigRef: queued?.modelId ?? modelId, ...(submissionThinkingMode ? { thinkingMode: submissionThinkingMode } : {}),
          ...(uploadFiles.length ? {} : { attachmentRefs }),
          ...(submissionSourceIds.length ? { sourceIds: submissionSourceIds } : {}),
      }, uploadFiles, [], fromComposer, operationId ? { ...hooks, operationId } : hooks));
      accepted = true;
      if (targetSessionId !== "new" && messageData.sessionId !== targetSessionId) throw new Error("AgentRun acceptance identity is invalid");
      if (queued) acceptQueuedMessage(queued.id, messageData.agentRunId);
      else rememberSentAttachmentRefs(user.id, workspace.id, messageData.sessionId, messageData.agentRunId, attachmentRefs);
      // Navigation invalidates only this UI result, never the server's accepted work.
      if (!isCurrentRequest()) return;
      if (uploadFiles.length) setRecentLocalAttachments({ sessionId: messageData.sessionId, agentRunId: messageData.agentRunId, files: uploadFiles });
      setSubmissionRejected(false);
      acceptRunTarget(messageData);
      pendingBindingRef.current = { request: requestToken, sessionId: messageData.sessionId, agentRunId: messageData.agentRunId };
      const priorTerminal = terminalFactsRef.current.get(JSON.stringify([messageData.sessionId, messageData.agentRunId]));
      if (priorTerminal) operations.complete(messageData.operationId);
      setPendingUserMessage(value => value === pendingMessage ? { ...value, agentRunId: messageData.agentRunId,
        ...(priorTerminal ? { status: priorTerminal.status, completedAtMs: priorTerminal.completedAtMs ?? Date.now() } : {}) } : value);
      const { session: acceptedSession } = await (await apiResponse(`/api/sessions/${encodeURIComponent(messageData.sessionId)}`)).json();
      if (!isCurrentRequest()) return;
      if (
        acceptedSession?.id !== messageData.sessionId
        || acceptedSession.workspaceId !== workspace.id
        || (targetSessionId === "new" && (acceptedSession.projectId || "") !== requestedProjectId)
      ) {
        throw new Error("AgentRun acceptance identity is invalid");
      }
      const resolvedSessionId = messageData.sessionId;
      setPendingUserMessage(value => value?.agentRunId === messageData.agentRunId
        ? { ...value, sessionId: resolvedSessionId } : value);
      if (fromComposer) {
        setPendingAttachmentIds([]);
        setPendingUploadFiles([]);
      }
      setSessions((items) =>
        sortSessions(
          sessionId
            ? items.map((session) => (session.id === resolvedSessionId ? acceptedSession : session))
            : [acceptedSession, ...items.filter((session) => session.id !== resolvedSessionId)],
        ),
      );
      if (!sessionId) {
        setWorkTime((value) => value ? { ...value, sessionId: resolvedSessionId } : null);
        acceptedRouteSessionIdRef.current = resolvedSessionId;
        setSessionId(resolvedSessionId);
        setSending(false);
        onSessionAccepted(sessionChatPath(workspace.id, resolvedSessionId), acceptedSession);
      } else {
        operations.complete(messageData.operationId);
      }
    } catch (errorValue) {
      if (queued && !accepted && !operations.pending()) updateQueuedMessage(queued.id, item => {
        if (errorValue?.message === "session_workspace_preservation_pending" && (item.retries ?? 0) < 4
          && submissionControl.getSnapshot().stopRequested === false) {
          const retries = (item.retries ?? 0) + 1;
          return { ...item, state: "queued", retries, retryAt: Date.now() + 400 * 2 ** (retries - 1) };
        }
        return { ...item, state: "paused", retryAt: undefined };
      });
      if (!isCurrentRequest()) return;
      if (errorValue?.message === "operation_result_stale") return;
      if (errorValue?.message === "operation_dispatch_stopped") {
        setPendingUserMessage(value => value === pendingMessage ? null : value);
        if (fromComposer) setDraft(value => value || submittedDraft);
        setWorkTime(null);
        return;
      }
      const rejected = !accepted && isDefiniteSubmissionRejection(errorValue) && !operations.pending();
      if (!accepted) {
        if (fromComposer) setDraft(value => value || submittedDraft);
        setPendingUserMessage(value => value === pendingMessage ? null : value);
        setWorkTime(null);
        if (rejected) setSubmissionRejected(true);
        if (isWorkspacePreservationPending(errorValue)) {
          setComposerError(t(errorValue.message === "session_workspace_preservation_blocked"
            ? "appRoute.workspacePreservationBlocked" : "appRoute.workspacePreservationPending"));
          return;
        }
      }
      if (accepted) {
        setConversationError("operations.acceptedReadFailed");
      } else if (errorValue?.message === "operation_pending_input_changed") {
        setComposerError(t("operations.deliveryUnconfirmed"));
        if (operations.pending()?.receipt) await checkPendingOperation(true);
      } else if (errorValue?.message === "operation_input_acceptance_unconfirmed") {
        await checkPendingOperation(true);
      } else if (errorValue?.message === "source_not_found") {
        composerSources.refresh();
        setComposerError(t("composerSources.selectionUnavailable"));
      } else if (errorValue?.message === "model_not_found") {
        try {
          const response = await apiResponse(`/api/models?workspaceId=${encodeURIComponent(workspace.id)}`);
          const data = await response.json();
          if (isCurrentRequest()) {
            acceptModels(data.models);
            setComposerError(t("appRoute.modelListChangedSelectModel"));
          }
        } catch {
          if (isCurrentRequest()) setComposerError(t("appRoute.unableToRefreshModelsPleaseTryAgain"));
        }
      } else if (submissionControl.getSnapshot().phase === "unknown" || operations.pending()?.receipt === null) {
        setComposerError(t("operations.deliveryUnconfirmed"));
      } else if (errorValue?.status === 413) {
        setComposerError(t("appRoute.attachmentTooLarge"));
      } else if (errorValue?.status === 429) {
        setComposerError(t("appRoute.sendingTemporarilyUnavailable"));
      } else if (errorValue?.status === 409 && errorValue.message === "session_has_active_agent_run") {
        setComposerError(t("appRoute.conversationAlreadyRunning"));
      } else if (!rejected && errorValue?.name !== "AbortError") {
        setComposerError(t("appRoute.theActionCouldNotBeCompletedPleaseTryAgain"));
      }
    } finally {
      const current = isCurrentRequest();
      if (messageRequestRef.current === requestToken) messageRequestRef.current = null;
      if (current) setSending(false);
    }
  }

  const dispatchQueuedMessage = useEffectEvent((id) => {
    const item = queueStore.getSnapshot()[0];
    if (item?.id === id && item.state === "queued") void sendMessage(null, { queued: item });
  });
  const queueHead = queuedMessages[0];
  const queuePredecessor = queueHead?.waitForRunId && terminalFactsRef.current.get(JSON.stringify([sessionId, queueHead.waitForRunId]));
  useEffect(() => {
    if (!presentationAllowed || !(visible || chatFloating) || searchEventId || loadingHistory || hasActiveAgentRun || sending || controlPending
      || queueHead?.state !== "queued" || queuePredecessor?.status !== "completed" || operations.pending()) return;
    const timer = setTimeout(() => dispatchQueuedMessage(queueHead.id), Math.max(0, (queueHead.retryAt ?? 0) - Date.now()));
    return () => clearTimeout(timer);
  }, [presentationAllowed, visible, chatFloating, searchEventId, loadingHistory, hasActiveAgentRun, sending, controlPending, queueHead, queuePredecessor?.status, operations]);

  async function checkPendingOperation(preserveChangedDraft = false) {
    if (!requestScopeRef.current.active || auxiliaryRequestRef.current) return;
    const auxiliaryToken = {};
    auxiliaryRequestRef.current = auxiliaryToken;
    const operationId = operations.pending()?.operationId;
    const scope = requestScopeRef.current;
    const isCurrent = () => scope.active && requestScopeRef.current === scope;
    setSending(true);
    try {
      let accepted;
      const controlled = submissionControl.getSnapshot();
      if (controlled.stopRequested && controlled.operationId === operationId) {
        const recovered = await submissionControl.recover();
        if (recovered.error) throw recovered.error;
        if (recovered.target && recovered.operationId === operationId) {
          // These identities came from the validated receipt/cancel response;
          // this is local navigation data, not a fabricated protocol receipt.
          accepted = { operationId, ...recovered.target };
        }
      } else accepted = await operations.recover();
      if (accepted) {
        if (!isCurrent()) return;
        if (accepted.sessionId === activeSessionIdRef.current
          || (submissionOriginRef.current?.scope === scope && controlled.operationId === accepted.operationId)) {
          setSubmissionRejected(false);
        }
        if (accepted.sessionId === activeSessionIdRef.current) {
          acceptQueuedMessage(accepted.operationId, accepted.agentRunId);
          acceptRunTarget(accepted);
          if (pendingBindingRef.current) pendingBindingRef.current = { ...pendingBindingRef.current, sessionId: accepted.sessionId, agentRunId: accepted.agentRunId };
          const terminal = terminalFactsRef.current.get(JSON.stringify([accepted.sessionId, accepted.agentRunId]));
          setPendingUserMessage(value => value && (value.sessionId === accepted.sessionId || value.sessionId === null)
            ? { ...value, agentRunId: accepted.agentRunId, ...(terminal ? { status: terminal.status, completedAtMs: terminal.completedAtMs ?? Date.now() } : {}) } : value);
        }
        const { session } = await (await apiResponse(`/api/sessions/${encodeURIComponent(accepted.sessionId)}`)).json();
        if (!isCurrent()) return;
        if (session?.id !== accepted.sessionId || session.workspaceId !== workspace.id) throw new Error("session_response_invalid");
        setConversationError(value => value === "operations.acceptedReadFailed" ? "" : value);
        if (session.id === activeSessionIdRef.current) {
          operations.complete(accepted.operationId);
          setComposerError(preserveChangedDraft ? t("operations.inputUnconfirmed") : "");
          setRunControlAttempt(value => value + 1);
        } else {
          setOperationReviewLink({ operationId: accepted.operationId, ...acceptedConversationReviewLink(workspace.id, session) });
          setComposerError(t("operations.inputUnconfirmed"));
        }
      }
    } catch (requestError) {
      if (!isCurrent()) return;
      if (requestError?.message === "operation_resource_unavailable" && requestError.status === 410) {
        if (operationId) operations.complete(operationId);
        setComposerError(t("operations.unavailable"));
      } else if (operations.pending()?.receipt) {
        setConversationError("operations.acceptedReadFailed");
      } else {
        setComposerError(t("operations.deliveryUnconfirmed"));
      }
    } finally { if (auxiliaryRequestRef.current === auxiliaryToken) auxiliaryRequestRef.current = null; if (isCurrent()) setSending(false); }
  }

  async function consumeOperationReview(operationId) {
    const scope = requestScopeRef.current;
    const isCurrent = () => scope.active && requestScopeRef.current === scope;
    setSending(true);
    try {
      await consumeReviewedOperation(operations, operationId, async (id) => (await (await apiResponse(`/api/sessions/${encodeURIComponent(id)}`)).json()).session);
      if (isCurrent()) setComposerError("");
    } catch { if (isCurrent()) setComposerError(t("operations.checkFailed")); }
    finally { if (isCurrent()) setSending(false); }
  }

  async function loadOlderHistory() {
    const current = transcriptStore.getListSnapshot();
    if (!sessionId || !current.projectionVersion || !current.projectionGeneration
      || !current.hasOlder || !current.olderCursor || olderHistoryRequestRef.current) return;
    const requestedForSessionId = sessionId;
    const requestKey = `${sessionId}:${current.viewEpoch}:${current.olderCursor}`;
    const controller = new AbortController();
    olderHistoryRequestRef.current = { key: requestKey, controller };
    setLoadingOlderHistory(true);
    try {
      const page = await transcriptTransport.loadOlder({
        sessionId,
        projectionVersion: current.projectionVersion,
        projectionGeneration: current.projectionGeneration,
        sourceHighWater: current.sourceHighWater,
      }, current.olderCursor, controller.signal);
      if (activeSessionIdRef.current !== requestedForSessionId
        || olderHistoryRequestRef.current?.key !== requestKey) return;
      transcriptStore.prependPage(page, current.viewEpoch);
      const view = chatControllerRef.current?.captureAppliedView();
      if (view) sessionViewCache.set(requestedForSessionId, view);
      setOlderHistoryError(false);
    } catch {
      if (!controller.signal.aborted) setOlderHistoryError(true);
    } finally {
      if (olderHistoryRequestRef.current?.key === requestKey) {
        olderHistoryRequestRef.current = null;
        setLoadingOlderHistory(false);
      }
    }
  }

  function releaseLoadedTranscriptHistory() {
    olderHistoryRequestRef.current?.controller.abort();
    olderHistoryRequestRef.current = null;
    setLoadingOlderHistory(false);
    clearTranscriptContentRangeCache();
    transcriptStore.releaseLoadedHistory();
  }

  async function uploadAttachment(event) {
    const input = event.currentTarget;
    const files = Array.from(input.files || []);
    if (!files.length || uploadingAttachment) return;
    if (files.length + pendingUploadFiles.length > MAX_UPLOAD_BATCH_FILES) {
      input.value = "";
      setComposerError(t("appRoute.addUpToValueMaterialsAtATime", { value1: MAX_UPLOAD_BATCH_FILES }));
      return;
    }
    if (!sessionId) {
      setComposerError("");
      setPendingUploadFiles((items) => [...items, ...files]);
      input.value = "";
      return;
    }
    const uploadSessionId = sessionId;
    const body = new FormData();
    files.forEach((file) => body.append("files", file));
    setComposerError("");
    setUploadingAttachment(true);
    try {
      const response = await apiResponse(`/api/sessions/${sessionId}/uploads`, { method: "POST", body });
      const uploaded = await response.json();
      if (!await sessionUploadMatches(files, uploaded)) {
        throw new Error("attachment_upload_response_invalid");
      }
      if (activeSessionIdRef.current !== uploadSessionId) return;
      setAssets((items) => uploaded.assets.reduce(
        (current, asset) => upsertBy(current, "id", asset),
        items,
      ));
      setPendingAttachmentIds((items) => [
        ...new Set([...items, ...uploaded.assets.map((asset) => asset.id)]),
      ]);
    } catch (errorValue) {
      if (activeSessionIdRef.current === uploadSessionId) {
        setComposerError(t(errorValue?.status === 413 ? "appRoute.attachmentTooLarge" : "appRoute.attachmentUploadFailed"));
      }
    } finally {
      input.value = "";
      setUploadingAttachment(false);
    }
  }

  function removePendingAttachment(link) {
    setPendingAttachmentIds((items) => items.filter((id) => id !== link.id));
    if (attachmentPreview?.id === link.id) setAttachmentPreview(null);
  }

  function removePendingUploadFile(index) {
    setPendingUploadFiles((items) => items.filter((_file, itemIndex) => itemIndex !== index));
  }

  function closeFilePreview() {
    if (contextPanel.mode === "closed") return;
    const { origin } = contextPanel;
    transcriptRef.current?.preserveReadingPosition();
    clearContextPanel();
    window.requestAnimationFrame(() => {
      document.getElementById(origin.elementId)?.focus({ preventScroll: true });
    });
  }

  function showSubagent(agent, origin) {
    if (!sessionId) return;
    transcriptRef.current?.preserveReadingPosition();
    previewRequestIdRef.current += 1;
    citationPreviewRequestRef.current?.abort();
    setContextPanel({ mode: "subagentPreview", sessionId, agent, displayName: agent.description, origin });
    setFilePreviewOpen(true);
  }

  function showCitation(citation, origin, loadedDetail, locations) {
    if (!sessionId) return;
    transcriptRef.current?.preserveReadingPosition(origin.elementId, origin.inline);
    setFilePreviewOpen(true);
    const precise = locations?.filter(item => item.passage);
    const navigation = precise?.length > 1 && citation.passage ? { citations: precise, allowDownload: !loadedDetail } : null;
    return loadCitationPreview(citation, origin, loadedDetail, navigation);
  }

  function selectCitationLocation(citation) {
    const navigation = contextPanel.citationNavigation;
    if (!navigation?.citations.includes(citation)) return;
    void loadCitationPreview(citation, contextPanel.origin, undefined, navigation, true);
  }

  async function loadCitationPreview(citation, origin, loadedDetail, navigation, switching = false) {
    const requestId = previewRequestIdRef.current + 1;
    previewRequestIdRef.current = requestId;
    citationPreviewRequestRef.current?.abort();
    const controller = new AbortController();
    citationPreviewRequestRef.current = controller;
    const isCurrent = () => !controller.signal.aborted && previewRequestIdRef.current === requestId
      && activeSessionIdRef.current === sessionId;
    const displayName = loadedDetail?.displayName ?? citation.displayName;
    const identity = { mode: "filePreview", citationId: citation.citationId, displayName, origin };
    let citationNavigation = navigation;
    setContextPanel({ ...identity, citationNavigation: switching ? navigation : null, status: "loading" });
    try {
      if (origin.inline && citation.passage) {
        const lines = await readCitationPassage(citation, controller.signal);
        if (isCurrent()) setContextPanel({
          ...identity, status: "ready", preview: { kind: "passage", lines, passage: citation.passage },
        });
        return;
      }
      const allowDownload = navigation?.allowDownload ?? (!loadedDetail && !origin.inline);
      const detail = loadedDetail ?? await readCitationDetail(citation, controller.signal, { includeDownload: allowDownload });
      if (navigation && !switching) citationNavigation = { ...navigation, initial: { citation, detail } };
      const previewResponse = await apiResponse(detail.previewUrl, { signal: controller.signal, cache: "no-store" });
      const contentType = (previewResponse.headers.get("Content-Type") || "").split(";", 1)[0].trim().toLowerCase();
      let preview;
      if (contentType === "text/plain" || contentType === "text/markdown" || codePreviewCanRender(detail.displayName, contentType)) {
        preview = { kind: "text", content: await previewResponse.text(), contentType, objectUrl: "" };
      } else if (contentType === "application/pdf") {
        const objectUrl = URL.createObjectURL(await previewResponse.blob());
        const pageNumber = Number.isInteger(detail.locator?.page)
          ? detail.locator.page
          : Number.isInteger(detail.locator?.pageStart)
            ? detail.locator.pageStart
            : null;
        const page = pageNumber ? `#page=${pageNumber}` : "";
        preview = { kind: "pdf", objectUrl, src: `${objectUrl}${page}` };
      } else if (contentType.startsWith("image/")) {
        const objectUrl = URL.createObjectURL(await previewResponse.blob());
        preview = { kind: "image", objectUrl, src: objectUrl };
      } else {
        throw new Error(`unsupported citation preview content type: ${contentType || "missing"}`);
      }
      if (!isCurrent()) {
        if (preview.objectUrl) URL.revokeObjectURL(preview.objectUrl);
        return;
      }
      setContextPanel({
        ...identity,
        citationNavigation,
        status: "ready",
        ...detail,
        locator: citation.passage ? detail.locator : undefined,
        downloadUrl: allowDownload ? detail.downloadUrl : undefined,
        preview,
        objectUrl: preview.objectUrl || "",
      });
    } catch (requestError) {
      if (!isCurrent()) return;
      const reason = requestError instanceof Error ? requestError.message : String(requestError);
      const message = reason === "citation_preview_unsupported"
        ? t("appRoute.inlinePreviewIsUnavailableForThisFileType")
        : reason === "citation_source_stale"
          ? t("appRoute.theReferencedFileVersionHasChangedTheOriginalEvidence")
          : ["citation_source_not_available", "citation_representation_not_available", "citation_passage_not_available", "citation_not_found", "source_deleted"].includes(reason)
            ? t("appRoute.theReferenceFileIsMissingDeletedOrInaccessible")
            : t("appRoute.unableToLoadTheReferenceFile");
      setContextPanel({
        ...identity,
        citationNavigation,
        status: "error",
        error: message,
      });
    } finally {
      if (citationPreviewRequestRef.current === controller) citationPreviewRequestRef.current = null;
    }
  }

  async function showArtifact(artifact, origin) {
    transcriptRef.current?.preserveReadingPosition();
    setFilePreviewOpen(true);
    const requestId = previewRequestIdRef.current + 1;
    previewRequestIdRef.current = requestId;
    citationPreviewRequestRef.current?.abort();
    const panelIdentity = {
      artifactRef: artifact.artifactRef,
      displayName: artifact.filename,
      downloadUrl: artifact.downloadUrl,
      origin,
    };
    setContextPanel({
      mode: "filePreview",
      ...panelIdentity,
      status: "loading",
    });
    try {
      if (officeFileType(artifact.filename)) {
        const id = artifact.artifactRef.replace(/^artifact:/, "");
        setContextPanel({ mode: "filePreview", ...panelIdentity, status: "ready",
          preview: { kind: "office", src: officePreviewUrl("artifact", id), objectUrl: "" }, objectUrl: "" });
        return;
      }
      const previewResponse = await apiResponse(artifact.downloadUrl);
      const contentType = (previewResponse.headers.get("Content-Type") || "").split(";", 1)[0].trim().toLowerCase();
      const contentLength = Number(previewResponse.headers.get("Content-Length") || "");
      let preview;
      const previewable = !Number.isNaN(contentLength) && contentLength > 0 && contentLength <= ARTIFACT_PREVIEW_MAX_BYTES;
      const codePreviewable = codePreviewCanRender(artifact.filename, contentType);
      if (previewable && (ARTIFACT_PREVIEW_CONTENT_TYPES.has(contentType) || codePreviewable)) {
        if (contentType === "text/plain" || contentType === "text/markdown" || codePreviewable) {
          preview = { kind: "text", content: await previewResponse.text(), contentType, objectUrl: "" };
        } else if (contentType === "application/pdf") {
          const objectUrl = URL.createObjectURL(await previewResponse.blob());
          preview = { kind: "pdf", objectUrl, src: objectUrl };
        } else {
          const objectUrl = URL.createObjectURL(await previewResponse.blob());
          preview = { kind: "image", objectUrl, src: objectUrl };
        }
      } else {
        preview = { kind: "unsupported", objectUrl: "" };
      }
      if (previewRequestIdRef.current !== requestId) {
        if (preview.objectUrl) URL.revokeObjectURL(preview.objectUrl);
        return;
      }
      setContextPanel({
        mode: "filePreview",
        ...panelIdentity,
        status: "ready",
        preview,
        objectUrl: preview.objectUrl || "",
      });
    } catch {
      if (previewRequestIdRef.current !== requestId) return;
      setContextPanel({
        mode: "filePreview",
        ...panelIdentity,
        status: "error",
        error: t("appRoute.unableToLoadThisFile"),
      });
    }
  }

  const visiblePendingMessage = pendingUserMessage && (pendingUserMessage.sessionId === sessionId
    || (pendingUserMessage.sessionId === null && submissionOriginRef.current?.scope === requestScopeRef.current)) ? pendingUserMessage : null;
  const isHome = !requestedSessionId && !sessionId && !visiblePendingMessage;
  const acceptedReadFailed = conversationError === "operations.acceptedReadFailed";
  const readFeedbackProps = { store: transcriptStore, error: conversationError, loading: loadingHistory,
    checking: sending, onCheck: () => void checkPendingOperation() };
  useLayoutEffect(() => {
    const startRect = composerStartRectRef.current;
    if (isHome || !startRect) return;
    composerStartRectRef.current = null;
    const composer = composerRef.current;
    if (!composer || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const endRect = composer.getBoundingClientRect();
    composer.animate([
      { transform: `translate(${startRect.left - endRect.left}px, ${startRect.top - endRect.top}px)` },
      { transform: "translate(0, 0)" },
    ], { duration: 320, easing: "cubic-bezier(.2, .8, .2, 1)" });
  }, [isHome]);
  useEffect(() => {
    if (!pendingUserMessage) return;
    if (hasCommittedPendingMessage(pendingUserMessage, sessionId || null, transcriptStore.getListSnapshot().blockIds, transcriptStore.getBlockSnapshot)) {
      setPendingUserMessage(null);
    }
  }, [pendingUserMessage, sessionId, transcriptStore]);
  const updateBrowserPanelWidth = useCallback((widthPx) => {
    transcriptRef.current?.preserveReadingPosition();
    const sidebarWidth = isSidebarOpen && window.innerWidth > 760
      ? Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--workspace-sidebar-width"))
      : 0;
    const mainWidth = window.innerWidth - sidebarWidth;
    const wide = window.innerWidth >= (isSidebarOpen ? 1170 : 900);
    const maxWidthPx = Math.max(270, Math.floor(wide ? Math.min(window.innerWidth * 0.75, mainWidth - 320) : mainWidth - 32));
    setBrowserPanelWidthPx(Math.min(maxWidthPx, Math.max(270, Math.round(widthPx))));
  }, [isSidebarOpen]);
  function setWorkbenchSidebar(open) {
    transcriptRef.current?.preserveReadingPosition();
    setIsSidebarOpen(open);
  }
  const groupedSessions = useMemo(() => groupSessionNavigation(sessions, projects), [projects, sessions]);
  const SidebarContainer = compactLayout ? "dialog" : "div";
  const selectNavigationSession = useLatestCallback(selectSession);
  const startNavigationChat = useLatestCallback(startNewChat);
  const createNavigationProject = useLatestCallback(createProject);
  const collapseNavigation = useCallback(() => setDrawerFor(null), []);
  const runControlUnknown = currentRunIdentityRef.current === undefined;
  const renderSessionRow = useCallback((session, options = {}) => <SessionNavigationRow key={session.id} workspaceId={workspace.id} session={session} actions={rowActions} active={session.id === sessionId} running={session.id === sessionId ? hasActiveAgentRun || runControlUnknown && session.hasActiveAgentRun : session.hasActiveAgentRun} onSelect={selectNavigationSession} {...options} />,
    [workspace.id, rowActions, sessionId, hasActiveAgentRun, runControlUnknown, selectNavigationSession]);
  const openSidebarSession = useLatestCallback(openHistorySession);
  const sidebarSessions = useMemo(() => ({ sessions, projects, groupedSessions, renderSessionRow, onOpenSession: openSidebarSession, onCreateProject: createNavigationProject, ready: navigationLoaded }),
    [sessions, projects, groupedSessions, renderSessionRow, openSidebarSession, createNavigationProject, navigationLoaded]);
  const recentNavigation = useMemo(() => navigationError ? { error: true } : undefined, [navigationError]);

  async function answerQuestion(question, answer) {
    const scope = requestScopeRef.current;
    const isCurrent = () => scope.active && requestScopeRef.current === scope
      && activeSessionIdRef.current === question.sessionId && currentRunIdentityRef.current === question.agentRunId
      && !terminalRunIdsRef.current.has(question.agentRunId) && !currentControl.getSnapshot().stopRequested;
    const receipt = await questionOperations.submit(
      `/api/sessions/${encodeURIComponent(question.sessionId)}/agent-runs/${encodeURIComponent(question.agentRunId)}/questions/${encodeURIComponent(question.questionId)}/responses`,
      { continuationId: question.continuationId, ...answer }, [], [], false, { shouldDispatch: isCurrent },
    );
    if (receipt.sessionId !== question.sessionId || receipt.agentRunId !== question.agentRunId) throw new Error("question_response_binding_invalid");
    questionOperations.complete(receipt.operationId);
    answeredQuestionIdsRef.current.add(question.continuationId);
    if (!isCurrent()) return;
    setPendingQuestion(value => value?.continuationId === question.continuationId ? null : value);
  }

  function renderUserAttachments(agentRunId, message) {
    const refs = message?.attachmentRefs ?? (agentRunId && sessionId
      ? readSentAttachmentRefs(user.id, workspace.id, sessionId, agentRunId) : []);
    const links = refs.map(id => assets.find(link => link.id === id)
      ?? assets.find(link => link.materialInputRef === id)).filter(Boolean);
    const fileBatch = message?.localAttachments ?? (!links.length && agentRunId && recentLocalAttachments?.sessionId === sessionId
      && recentLocalAttachments?.agentRunId === agentRunId ? recentLocalAttachments.files : []);
    return <TranscriptAttachments attachments={links} files={fileBatch} onPreview={setAttachmentPreview} />;
  }

  const dockedSessions = dockedSessionIds.flatMap(id => id === "draft" ? [{ id: "draft", title: t("work.conversation.untitled") }] : sessions.filter(session => session.id === id));
  function keepChatTab() {
    const id = activeSession?.id || "draft";
    onKeepChatTab(id);
  }
  function openDockedSession(target) {
    selectSession(target.id === "draft" ? null : target);
    onOpenFloatingSession(target.id === "draft" ? null : target);
  }
  function openHistorySession(target) {
    selectSession(target);
    if (browsing) onOpenFloatingSession(target);
    else navigate(sessionChatPath(workspace.id, target.id));
  }
  const historyProps = { workspaceId: workspace.id, currentSessionId: activeSession?.id, sessionProps: sidebarSessions, recentNavigation: navigationError ? { error: true } : { loading: !navigationLoaded }, onStartNewChat: startNavigationChat, onOpenSession: openHistorySession };
  const chatTitleControl = <ConversationHistory {...historyProps} label={t("work.conversation.switch")} className="conversationSwitcher" side="bottom"><span title={activeSession?.title}>{activeSession?.title || t("work.conversation.untitled")}</span><ChevronDown /></ConversationHistory>;

  return (
    <main
      ref={workbenchRef}
      className={`workspaceWorkbench${chatFloating ? " isChatFloating" : ""} ${isSidebarOpen ? "withSidebar" : "withoutSidebar"}${browsing ? " isBrowsing" : ""}${overlayOnly ? " isOverlayOnly" : ""}${search.open ? " isSearching" : ""}`}
      style={{ "--workspace-sidebar-progress": initialSidebarProgress, "--browser-panel-width": browserPanelWidthPx == null ? undefined : `${browserPanelWidthPx}px` }}
    >
      {!compactLayout && !overlayOnly ? <button
        className="workspaceSidebarToggle shAvatarToggle"
        type="button"
        onClick={() => setWorkbenchSidebar(!isSidebarOpen)}
        aria-label={t(isSidebarOpen ? "shellSidebar.hideSidebar" : "appRoute.showSidebar")}
        aria-expanded={isSidebarOpen}
        title={t(isSidebarOpen ? "shellSidebar.hideSidebar" : "appRoute.showSidebar")}
        disabled={search.open}
      ><PanelLeft aria-hidden="true" /></button> : null}

      {!overlayOnly ? <SidebarContainer className={compactLayout ? "workspaceDrawer" : "workspaceSidebarSlot"} ref={sidebarRef}
        inert={!compactLayout && !isSidebarOpen}
        aria-label={compactLayout ? t("shellSidebar.conversationNavigation") : undefined}
        onCancel={compactLayout ? () => setDrawerFor(null) : undefined}
        onClick={compactLayout ? event => { if (event.target === event.currentTarget) setDrawerFor(null); } : undefined}>
        <ShellSidebar
          workspace={workspace}
          navigationVisible={compactLayout ? drawerOpen : isSidebarOpen}
          menuContainer={compactLayout ? sidebarRef : undefined}
          search={compactLayout ? undefined : search}
          onCollapse={compactLayout ? collapseNavigation : undefined}
          onStartNewChat={startNavigationChat}
          recentNavigation={recentNavigation}
          agentPath={location.pathname + location.search}
          sessionProps={sidebarSessions}
        />
      </SidebarContainer> : null}

      <header className="workspaceTopbar" inert={search.open}>
        <div className="workspaceTopbarStart">
          {compactLayout && !overlayOnly && !chatFloating ? <button
            className="workspacePanelToggle"
            type="button"
            onClick={() => setDrawerFor(navigationKey)}
            aria-label={t("appRoute.showSidebar")}
            aria-expanded={drawerOpen}
            title={t("appRoute.showSidebar")}
          >
            <PanelLeft aria-hidden="true" />
          </button> : null}
          {!browsing || chatFloating ? activeSession ? <ChatTitle key={activeSession.id} session={activeSession} actions={sessionActions} running={hasActiveAgentRun} titleControl={chatTitleControl} /> : chatTitleControl : null}
          {compactLayout && !overlayOnly && !chatFloating ? <button className="workspacePanelToggle" ref={search.triggerRef} type="button" onClick={search.toggle}
            aria-label={t("searchOverlay.searchConversationsAndNotes")} title={t("shellSidebar.searchCtrlK")}><Search aria-hidden="true" /></button> : null}
        </div>
        <div className="conversationWindowActions">
          {chatFloating ? <><button className="workspacePanelToggle" aria-label={t("work.conversation.minimize")} onClick={() => { keepChatTab(); onMinimizeChat(); }}><Minus /></button><button className="workspacePanelToggle" aria-label={t("work.conversation.expand")} onClick={onExpandChat}><Maximize2 /></button><button className="workspacePanelToggle" aria-label={t("work.conversation.close")} onClick={() => onCloseChatTab(activeSession?.id || "draft")}><X /></button></> : !browsing ? <button className="workspacePanelToggle" aria-label={t("work.conversation.dock")} onClick={() => { keepChatTab(); onDockChat(); }}><Minimize2 /></button> : null}
          {infoAvailable ? <button type="button" className="workspacePanelToggle"
            aria-label={t("sessionInfo.title")} title={t("sessionInfo.title")}
            aria-expanded={infoOpen} aria-controls={infoOpen ? infoPanelId : undefined}
            onClick={() => {
              transcriptRef.current?.preserveReadingPosition();
              setInfoSessionId(infoOpen ? null : sessionId);
            }}><List aria-hidden="true" /></button> : null}
        </div>
        {contextPanelAvailable && contextPanel.mode !== "closed" ? <WorkspacePreviewToggle
          ref={previewToggleRef} panelId={previewPanelId} open={filePreviewOpen} onToggle={toggleFilePreview}
        /> : null}
      </header>

      <section className="workspaceChatColumn" id={chatPanelId} role={dockedSessions.length ? "tabpanel" : undefined} aria-label={dockedSessions.length ? activeSession?.title || t("work.conversation.untitled") : undefined} inert={search.open || Boolean(browsing && !chatFloating)}>
        <div className={`workspaceConversationPlane ${isHome ? "isEmpty" : ""}`}>
          {searchEventId && focusedTranscript.error ? <div className="workspaceToolOutputStatus" role="alert">
            <span>{t("searchOverlay.targetUnavailable")}</span>
            <button type="button" onClick={focusedTranscript.retry}>{t("agentChat.retry")}</button>
            <button type="button" onClick={returnToLatest}>{t("virtualAgentRunList.jumpToLatest")}</button>
          </div> : null}
          <TranscriptBlockList
            key={searchEventId ? `search:${sessionId}:${searchEventId}` : "live"}
            ref={transcriptRef}
            store={searchEventId ? focusedTranscript.store : transcriptStore}
            searchTarget={searchEventId ? { blockId: focusedTranscript.blockId, query: searchHighlight, onReturnLatest: returnToLatest } : undefined}
          onReadingLatestChange={(targetSessionId, following) => { if (targetSessionId === activeSessionIdRef.current) setReadingLatest(following); }}
            toolOperations={toolOperations}
            sessionId={sessionId || null}
            subagentsRevision={subagentsVersion?.sessionId === sessionId ? subagentsVersion.revision : "0"}
            loadingHistory={searchEventId ? focusedTranscript.loading : loadingHistory}
            loadingOlderHistory={searchEventId ? focusedTranscript.loadingOlder : loadingOlderHistory}
            onLoadOlderHistory={searchEventId ? focusedTranscript.loadOlder : loadOlderHistory}
            olderHistoryError={searchEventId ? focusedTranscript.olderError : olderHistoryError}
            emptyState={isHome ? <HomePlane /> : <ConversationReadFeedback {...readFeedbackProps} placement="empty" />}
            onShowCitation={showCitation}
            answerPreviewAvailable={contextPanelAvailable}
            onShowArtifact={showArtifact}
            onOpenSubagent={showSubagent}
            pendingUserMessage={searchEventId ? null : visiblePendingMessage}
            pendingSupplements={searchEventId ? [] : pendingSupplements}
            queuedMessages={searchEventId ? [] : queuedMessages}
            renderUserAttachments={renderUserAttachments}
            queueBusy={sending || loadingHistory || Boolean(controlSnapshot.stopRequested && controlPending)}
            queueCanSendNow={Boolean(activeAgentRunId && !controlSnapshot.stopRequested)}
            queueRunId={activeAgentRunId}
            queueCanContinue={!hasActiveAgentRun && !controlPending && (queueHead?.state !== "queued" || queuePredecessor?.status !== "completed")}
            onSendQueuedNow={item => void sendQueuedNow(item)}
            onContinueQueued={item => void sendMessage(null, { queued: item })}
            onRetryModel={sessionId && modelId && !searchEventId && !loadingHistory && !sending && !uploadingAttachment
              && !runControlUnknown && !hasActiveAgentRun && !controlPending && !queuedMessages.length && !operations.pending()
              ? retryBlockId => void sendMessage(null, { retryBlockId }) : undefined}
            onRemoveQueued={id => queueStore.update(items => items.filter(item => item.id !== id))}
            submissionRejected={!searchEventId && rejectedSubmissionScopes.has(requestScopeKey)}
            onReleaseLoadedHistory={searchEventId ? undefined : releaseLoadedTranscriptHistory}
            running={!searchEventId && (hasActiveAgentRun || Boolean(sending && visiblePendingMessage && !["failed", "cancelled", "completed"].includes(visiblePendingMessage.status)))}
            activity={searchEventId ? undefined : controlApplies && controlSnapshot.stopRequested && controlPending ? "stopping" : workActivity?.sessionId === sessionId
              && workActivity.agentRunId === activeAgentRunId ? workActivity.activity : undefined}
            startedAtMs={!searchEventId && workTime?.sessionId === sessionId ? workTime.startedAtMs : undefined}
            completedAtMs={!searchEventId && workTime?.sessionId === sessionId ? workTime.completedAtMs : undefined}
          />

          <div className="workspaceComposerDock">
          {sessionActions.actionError?.sessionId === sessionId && deleteConfirmationSessionId !== sessionId
            ? <div className="workspaceConversationFeedback workspaceToolOutputStatus isError" role="alert">{sessionActions.actionError.message}</div> : null}
          <ConversationReadFeedback {...readFeedbackProps} placement="content" />
          {pendingQuestion?.sessionId === sessionId && pendingQuestion.agentRunId === activeAgentRunId
            && controlSnapshot.phase !== "stopRequested" && controlSnapshot.phase !== "terminal" ? <SessionQuestionCard
            key={pendingQuestion.continuationId}
            question={pendingQuestion} stopping={controlSnapshot.stopRequested} onAnswer={answer => answerQuestion(pendingQuestion, answer)}
          /> : null}
          <WorkspaceComposer
            formRef={composerRef}
            fileInputRef={fileInputRef}
            isHome={isHome}
            onSubmit={event => void sendMessage(event)}
            pendingAttachments={pendingAttachments}
            pendingUploadFiles={pendingUploadFiles}
            selectedSourceIds={selectedSourceIds}
            onSourceIdsChange={sourceSelection.setSourceIds}
            composerSources={composerSources}
            onPreviewAttachment={setAttachmentPreview}
            onRemoveAttachment={removePendingAttachment}
            onRemoveUpload={removePendingUploadFile}
            draft={draft}
            feedback={composerError || assetsUnavailable ? <div className="workspaceToolOutputStatus isError" role="alert">
              <span>{composerError || t("appRoute.sessionAttachmentsUnavailable")}</span>
              {composerError && operations.pending() && !acceptedReadFailed ? <button type="button" disabled={sending} onClick={() => void checkPendingOperation()}>{t("operations.check")}</button> : null}
              {composerError && operationReviewLink && operationReviewLink.operationId === operations.pending()?.operationId ? <a
                href={operationReviewLink.href} target={operationReviewLink.target} rel={operationReviewLink.rel}
                onClick={() => void consumeOperationReview(operationReviewLink.operationId)}
              >{t("operations.reviewSeparate")}</a> : null}
            </div> : null}
            onDraftChange={setDraft}
            enterStartsNewLine={enterStartsNewLine}
            workspaceAvailable={Boolean(workspace)}
            sending={sending}
            loadingHistory={loadingHistory}
            hasActiveAgentRun={hasActiveAgentRun || controlPending}
            queueOnSubmit={Boolean(sessionId && (hasActiveAgentRun || queuedMessages.length))}
            controlBusy={controlApplies && ["preparing", "submitting", "recovering", "cancelling"].includes(controlSnapshot.phase)}
            uploadingAttachment={uploadingAttachment}
            onUploadAttachment={uploadAttachment}
            currentModel={currentModel}
            thinkingMode={thinkingMode}
            onThinkingModeChange={selectThinkingMode}
            modelGroups={modelGroups}
            modelId={modelId}
            onModelIdChange={selectModel}
            activeAgentRunId={activeAgentRunId}
            cancellingAgentRunId={cancellingAgentRunId}
            onCancelActiveAgentRun={cancelActiveAgentRun}
          />
          </div>
          {infoOpen ? <SessionInfo key={sessionId} id={infoPanelId} sessionId={sessionId}
            floating={filePreviewOpen || compactLayout}
            contextRevision={contextVersion?.sessionId === sessionId ? contextVersion.revision : "0"}
            activeRunId={activeAgentRunId} onShowArtifact={showArtifact} /> : null}
        </div>
      </section>

      {catalogContent ? <section className="workspaceCatalog" inert={search.open}>
        <ConversationDockContext.Provider value={{ container: dockContainer, chatFloating, openSession: openHistorySession, minimizeChat: () => { if (chatFloating) keepChatTab(); onMinimizeChat(); } }}>{catalogContent}</ConversationDockContext.Provider>
      </section> : null}
      {dockContainer ? createPortal(<ConversationTabs panelId={chatPanelId} sessions={dockedSessions} activeId={activeSession?.id || "draft"} expanded={chatFloating && !search.open} onSelect={openDockedSession} onMinimize={onMinimizeChat} onClose={onCloseChatTab} />, dockContainer) : null}
      {search.open ? <WorkspaceSearch workspaceId={workspace.id} onClose={search.close} inputRef={search.inputRef} /> : null}
      {contextPanelAvailable ? <WorkspaceContextPanel
        id={previewPanelId}
        panel={contextPanel}
        subagentsRevision={subagentsVersion?.sessionId === sessionId ? subagentsVersion.revision : "0"}
        open={filePreviewOpen}
        browserWidthPx={browserPanelWidthPx}
        onBrowserWidthChange={updateBrowserPanelWidth}
        onCitationLocationChange={selectCitationLocation}
        onClose={closeFilePreview}
      /> : null}
      <ConfirmDialog
        open={(visible || Boolean(catalogContent)) && Boolean(deleteConfirmationSessionId)}
        title={t("appRoute.deleteThisConversation")}
        message={sessionActions.actionError?.sessionId === deleteConfirmationSessionId ? sessionActions.actionError.message : undefined}
        busy={Boolean(deletingSessionId)}
        onCancel={() => setDeleteConfirmationSessionId("")}
        onConfirm={() => void deleteSession(deleteConfirmationSessionId)}
      />
      {visible && attachmentPreview ? (
        <div className="attachmentPreviewBackdrop" role="presentation" onMouseDown={() => setAttachmentPreview(null)}>
          <section className="attachmentPreviewDialog" ref={attachmentDialogRef} role="dialog" aria-modal="true" aria-label={t("attachmentCard.previewValue", { value1: attachmentPreview.displayName })} tabIndex={-1} onMouseDown={(event) => event.stopPropagation()}>
            <AttachmentPreviewHeader name={attachmentPreview.displayName} downloadUrl={attachmentDownloadUrl(attachmentPreview)} onClose={() => setAttachmentPreview(null)} />
            {attachmentCanPreview(attachmentPreview) ? attachmentIsImage(attachmentPreview) ? <img src={attachmentPreviewUrl(attachmentPreview)} alt={attachmentPreview.displayName} /> : <DocumentPreview src={attachmentPreviewUrl(attachmentPreview)} title={attachmentPreview.displayName} contentType={attachmentPreview.contentType || attachmentPreview.asset?.contentType || ""} /> : <div className="attachmentPreviewUnavailable"><ImageIcon aria-hidden="true" /><span>{t("appRoute.onlinePreviewIsUnavailableForThisMaterial")}</span><a href={attachmentDownloadUrl(attachmentPreview)}>{t("appRoute.downloadMaterial")}</a></div>}
          </section>
        </div>
      ) : null}
    </main>
  );
}
