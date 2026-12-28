import { createRoot } from 'react-dom/client';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { FrontendProvider } from '@centaeris/ui/provider';
import { configureApi } from '../../src/api';
import { i18n } from '../../src/i18n';
import WorkspaceChatLayout from '../../src/routes/WorkspaceHomeRoute';
import WorkPrototypeRoute from '../../src/work/WorkPrototypeRoute';
import SettingsRoute from '../../src/routes/SettingsRoute';
import { rememberSentAttachmentRefs } from '../../src/shell/workspaceChatState';
import type { TranscriptBlock } from '../../src/chat/transcriptContract';
import { chatPreferencesFixture } from '../fixtures/chatPreferences.mjs';
import '../../src/globals.css';

// Actual route, sidebar, transcript and transport; only the HTTP server is synthetic.
configureApi({ apiBaseUrl: location.origin });
const fixtureParams = new URLSearchParams(location.search);
const chat = fixtureParams.has('chat');
const visual = fixtureParams.has('visual');
const chatSession = 'session-4';
const snippet = 'export function title(path: string) {\n  return path.split("/").at(-1);\n}';
const readPrefix = 'Read src/title.ts · lines 7–9\n';
const readOutput = readPrefix + snippet;
const chatRoute = `/w/workspace/sessions/${chatSession}`;
const chatAssets = [
  { id: 'notes-link', materialInputRef: 'old-notes-link', displayName: 'notes.txt', contentType: 'text/plain', assetKind: 'userLibraryObject', asset: { id: 'notes', contentType: 'text/plain' } },
];
const chatRequests: { path: string; body: Record<string, unknown> }[] = [];
const chatStartedAt = Date.now() - 14_000;
let failChildRead = fixtureParams.has('child');
const child = { runtimeJobId: 'followup', callId: 'child-call', childSessionId: 'child-session', parentAgentRunId: 'run',
  parentTurnId: 'turn', description: 'Check changes', prompt: 'Review again', status: 'queued', createdAtMs: chatStartedAt, updatedAtMs: chatStartedAt };
let dropChildStream = () => {};
const childJobs = fixtureParams.has('siblings') ? Array.from({ length: 8 }, (_, index) => ({
  ...child, runtimeJobId: `job-${index}`, callId: `call-${index}`, childSessionId: `child-${index % 4}`,
  description: `Check ${index}`, status: index < 5 ? 'succeeded' : 'running',
})) : [child];
function childStep(status: 'running' | 'succeeded') {
  child.status = status;
  child.updatedAtMs = Date.now();
  send(chatSession, 'viewRevision', { contextRevision: '0', historyRevision: '0', workRevision: '0', subagentsRevision: status === 'running' ? '1' : '2' });
}
const user = { id: chat ? `chat-fixture-${crypto.randomUUID()}` : 'user', email: 'synthetic@example.invalid' };
if (chat) {
  rememberSentAttachmentRefs(user.id, 'workspace', chatSession, 'run', chatAssets.map(asset => asset.id));
}
document.documentElement.dataset.theme = fixtureParams.get('theme') ?? 'light';
await i18n.changeLanguage(fixtureParams.get('language') ?? 'en');
const workspace = {
  id: 'workspace', name: 'Navigation fixture', role: 'owner', avatarUrl: null,
  featureItems: null, navigationItems: ['inbox', 'myIssues', 'reviews', 'agent', 'library', 'extensions', 'favorites', 'teamHome', 'teamIssues', 'teamProjects', 'teamViews'],
};
const rows = Array.from({ length: 48 }, (_, index) => ({ id: `session-${index}`, workspaceId: workspace.id,
  projectId: index < 4 ? 'project' : null, currentEnvironmentId: null, executionMode: null, title: index === 5 ? `Conversation 5 ${"long title ".repeat(20)}`.trim() : `Conversation ${index}`,
  origin: 'user', status: 'active', deletedAt: null, isPinned: fixtureParams.has('favorites'), isUnread: false, hasActiveAgentRun: false,
  updatedAt: '2026-11-07T00:00:00Z', latestAttentionSequence: '0', readThroughSequence: '0', attentionRevision: '0', isManuallyUnread: false }));

const preferences = chatPreferencesFixture();
const requests: string[] = [], failures: string[] = [], mutations: string[] = [];
const streams = new Map<string, ReadableStreamDefaultController<Uint8Array>>();
const encoder = new TextEncoder();
window.addEventListener('error', event => failures.push(event.message));
window.addEventListener('unhandledrejection', event => failures.push(String(event.reason)));
window.fetch = async (input, options) => {
  const url = new URL(String(input), location.href);
  requests.push(url.pathname);
  if (options?.method && options.method !== "GET") mutations.push(options.method + " " + url.pathname);
  if (url.pathname.endsWith('/presentation/events')) {
    const id = url.searchParams.get('sessionId') ?? '';
    let closed = false;
    let heartbeat: number | undefined;
    let owner: ReadableStreamDefaultController<Uint8Array>;
    return new Response(new ReadableStream({ start(controller) {
      owner = controller;
      streams.set(id, controller);
      if (chat && id === chatSession) {
        heartbeat = window.setInterval(() => controller.enqueue(encoder.encode(': fixture heartbeat\n\n')), 5000);
        if (fixtureParams.has('siblings')) {
          dropChildStream = () => {
            closed = true;
            clearInterval(heartbeat);
            streams.delete(id);
            controller.close();
          };
          if (options?.headers && new Headers(options.headers).has('Last-Event-ID')) {
            for (const job of childJobs) job.status = 'succeeded';
            childStep('running'); // the same revision is replayed after the silent disconnect
          } else chatStep('thinking');
        } else chatStep('thinking');
      }
      options?.signal?.addEventListener('abort', () => {
        if (closed) return;
        closed = true;
        clearInterval(heartbeat);
        if (streams.get(id) === controller) streams.delete(id);
        controller.close();
      }, { once: true });
    }, cancel() {
      closed = true;
      clearInterval(heartbeat);
      if (streams.get(id) === owner) streams.delete(id);
    } }), { headers: { 'Content-Type': 'text/event-stream' } });
  }
  if (chat && url.pathname === '/api/csrf') return Response.json({ csrfToken: 'fixture' });
  if (chat && url.pathname.endsWith('/uploads') && options?.body instanceof FormData) {
    const files = options.body.getAll('files') as File[];
    const libraryObjects = files.map((file, index) => ({ id: 'new-' + index, displayName: file.name, contentType: file.type, sizeBytes: file.size }));
    const assets = libraryObjects.map(asset => ({
      id: asset.id + '-link', materialInputRef: null, assetKind: 'userLibraryObject', displayName: asset.displayName, contentType: asset.contentType, asset,
    }));
    chatAssets.push(...assets);
    return Response.json({ libraryObjects, assets });
  }
  if (chat && options?.method === 'POST' && (url.pathname.endsWith('/supplements') || url.pathname.endsWith('/messages'))) {
    const body = options.body instanceof FormData ? Object.fromEntries(options.body) : JSON.parse(String(options.body));
    chatRequests.push({ path: url.pathname, body });
    if (visual && options.body instanceof FormData) return new Promise<Response>((_, reject) => {
      options.signal?.addEventListener('abort', () => reject(options.signal?.reason), { once: true });
    });
    return url.pathname.endsWith('/supplements')
      ? Response.json({ supplementId: body.supplementId, sessionId: chatSession, agentRunId: 'run', disposition: 'accepted', queuedCount: 1 }, { status: 202 })
      : Response.json({ operationId: body.operationId, command: 'submitMessage', status: 'accepted', sessionId: chatSession, agentRunId: 'next-run', turnId: 'next-turn' }, { status: 202 });
  }
  if (url.pathname.endsWith('/issues/CW-12')) return Response.json({ issue: {
    id: 'CW-12', workspaceId: workspace.id, title: 'Review notes', description: 'Review the existing conversation.',
    status: 'inProgress', assigneeId: user.id, creatorId: user.id, version: 1, archivedAt: null,
    createdAt: '2026-11-12T01:00:00Z', updatedAt: '2026-11-12T01:00:00Z',
  } });
  if (url.pathname.endsWith('/issues/assignees')) return Response.json({ assignees: [{ id: user.id, name: 'Alex' }] });
  if (url.pathname.endsWith('/issues/CW-12/events')) return Response.json({ events: [], total: 0 });
  if (url.pathname.endsWith('/issues/CW-12/materials')) return Response.json({ materials: [], version: 1 });
  if (url.pathname.endsWith('/issues/CW-12/deliverables')) return Response.json({ deliverables: [] });
  if (url.pathname.endsWith('/issues/CW-12/executions')) return Response.json({ executions: [
    { id: 'execution', sessionId: 'session-6', title: 'Review notes', status: 'completed', createdAt: '2026-11-12T01:00:00Z' },
  ], total: 1 });
  if (url.pathname.endsWith("/chat-preferences")) return Response.json(preferences(options));
  if (url.pathname === '/api/models') return Response.json({ models: chat ? [{
    id: 'preview-model', providerId: 'preview', modelName: 'preview', displayName: 'Preview model', thinkingModes: ['low', 'high'],
  }] : [] });
  if (url.pathname.endsWith('/session-projects')) return Response.json({ projects: [{ id: 'project', name: 'Persistent group' }] });
  if (url.pathname === '/api/workspaces/workspace/sessions') return Response.json({ sessions: rows });
  if (url.pathname.endsWith('/assets')) return Response.json({ assets: chat ? chatAssets : [] });
  if (url.pathname.endsWith('/issue-origin')) return Response.json({ origin: null });
  if (chat && url.pathname.endsWith('/citations')) return Response.json({ sessionId: chatSession, bindings: [] });
  if (chat && url.pathname.endsWith('/subagents')) return Response.json({ schema: 'workspace.session.subagents.v1', sessionId: chatSession, agents: fixtureParams.has('child') ? childJobs : [] });
  if (chat && fixtureParams.has('child') && url.pathname.endsWith('/subagents/followup')) {
    if (failChildRead) { failChildRead = false; return Response.json({ error: 'unavailable' }, { status: 503 }); }
    return Response.json({ schema: 'workspace.session.subagent.v1', sessionId: chatSession, agent: child,
      messages: child.status === 'succeeded' ? [{ messageId: 'final', role: 'assistant', content: 'No regressions.',
        createdAtMs: child.updatedAtMs, reasoningContent: null, toolCalls: [], toolCallId: null, toolName: null, resultState: null }] : [] });
  }
  if (chat && visual && url.pathname.endsWith('/transcript/content') && url.searchParams.get('refId') === 'tool-output:title-read') {
    const byteLength = String(encoder.encode(readOutput).length);
    return Response.json({ schema: 'transcript.content.range.v1', sessionId: chatSession,
      projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation', refId: 'tool-output:title-read',
      revision: '2', byteLength, startOffset: '0', endOffset: byteLength, content: readOutput, hasMore: false });
  }
  if (chat && url.pathname === '/api/library/notes/preview') return new Response('', { headers: { 'Content-Type': 'text/plain' } });
  if (url.pathname.endsWith('/active-agent-run')) return Response.json({ schema: 'workspace.transcript.active_agent_run.v1', sessionId: url.pathname.split('/')[3], agentRun: null, pendingSupplements: [] });
  if (url.pathname.endsWith('/turn-metadata')) return Response.json({ turns: [] });
  if (url.pathname.endsWith('/context-usage')) return Response.json({ schema: 'session.context_usage.v1', sessionId: url.pathname.split('/')[3], contextUsage: null });
  if (url.pathname === '/api/workspaces/workspace/trash') {
    const deletedAt = new Date(Date.now() - 86_400_000).toISOString();
    const expiresAt = new Date(Date.now() + 29 * 86_400_000).toISOString();
    return Response.json({ items: [
      { id: 'material', kind: 'library', title: 'Deleted material', deletedAt, expiresAt,
        location: { kind: 'libraryRoot', id: null, scope: 'privateLibrary', label: 'Personal Library' }, deletedBy: { userId: user.id, email: user.email } },
      { id: 'shared', kind: 'source', title: 'Deleted shared library', deletedAt, expiresAt },
    ], hasMore: false, nextCursor: null, filterOptions: { locations: [], deletedBy: [] } });
  }
  const session = rows.find(row => url.pathname === `/api/sessions/${row.id}`);
  if (session) return Response.json({ session });
  throw new Error(`Unexpected continuity request: ${url.pathname}`);
};
const router = createMemoryRouter([{ id: 'authenticated', loader: () => ({ user }), children: [{ id: 'workspace', path: '/w/:workspaceId',
  loader: ({ params }) => ({ workspace, workspaces: [workspace], selectedSession: rows.find(row => row.id === params.sessionId) ?? null }),
  shouldRevalidate: () => true, Component: () => <WorkspaceChatLayout />,
  children: [{ path: 'work/*', element: <WorkPrototypeRoute /> }, { path: 'sessions/:sessionId', element: null }, { path: 'app', element: null },
    { path: 'library', element: <h1>Navigation library</h1> },
    { path: 'settings/preferences', Component: SettingsRoute }, { path: 'reports', element: <main data-report-page><input aria-label="Report filter" defaultValue="Keep this filter" /></main> },
    { path: 'settings/archive', Component: SettingsRoute }],
}] }], { initialEntries: [new URLSearchParams(location.search).get('route') || '/w/workspace/sessions/session-4'] });

function send(id: string, kind: string, body: object, cursor?: string) {
  const stream = streams.get(id);
  if (!stream) throw new Error(`No active presentation for ${id}`);
  stream.enqueue(encoder.encode(`${cursor ? `id: ${cursor}\n` : ''}data: ${JSON.stringify({ schema: 'workspace.presentation.v1', workspaceId: workspace.id, sessionId: id, kind, ...body })}\n\n`));
}
function hydrate(id: string) {
  const content = `Readable ${id}`;
  const reference = { refId: `session-event:${id}-answer`, revision: '1', byteLength: String(encoder.encode(content).byteLength) };
  send(id, 'navigation', { snapshotId: id, offset: 0, hasMore: false, sessions: rows });
  send(id, 'snapshot', { page: { schema: 'transcript.page.v1', sessionId: id, projectionVersion: 'transcript.projection.v1',
    projectionGeneration: 'generation', sourceHighWater: '1', blocks: [{ blockId: `${id}-answer`, blockRevision: '1',
      orderKey: { sourceSequence: '1', ordinal: 0 }, body: { kind: 'assistantText', status: 'completed', content: { inlineContent: null, sourceRef: reference } } }],
    olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '1' }] } });
  send(id, 'content', { range: { schema: 'transcript.content.range.v1', sessionId: id, projectionVersion: 'transcript.projection.v1',
    projectionGeneration: 'generation', ...reference, startOffset: '0', endOffset: reference.byteLength, content, hasMore: false } });
  send(id, 'checkpoint', { projectionGeneration: 'generation', sourceHighWater: '1', agentRun: null }, `checkpoint:${id}`);
}
function chatStep(step: 'thinking' | 'reading' | 'writing' | 'answering' | 'done') {
  const id = chatSession;
  const observedAtMs = chatStartedAt;
  const block = (blockId: string, sequence: number, body: TranscriptBlock['body'], sourceType = 'user_message') => ({
    blockId, blockRevision: '1', orderKey: { sourceSequence: String(sequence), ordinal: 0 }, body,
    presentation: { agentRunId: 'run', observedAtMs, sourceType, displayTarget: null, durationMs: null, operation: null },
  });
  const text = (inlineContent: string) => ({ inlineContent, sourceRef: null });
  const blocks: TranscriptBlock[] = [block('chat-user', 1, { kind: 'userText', content: text('Read these notes and give me the decision.'),
      ...(fixtureParams.has('alias') ? { attachmentRefs: ['old-notes-link'] } : {}) }),
    block('reasoning:private', 2, { kind: 'reasoning', requestId: 'private', content: text('Private reasoning must not render.'), status: 'completed' }, 'reasoning_block')];
  const operation = (name: string, kind: 'call' | 'result', path: string, result: object = {}) => {
    const callId = `${name}-call`;
    send(id, 'operation', { detail: { kind, callId, toolName: name, normalizedInput: kind === 'call' ? { path } : null,
      resultState: kind === 'call' ? null : 'successWithOutput', operations: kind === 'call' ? [] : [{ callId, toolName: name, status: 'completed', resultState: 'successWithOutput', path, ...result }],
      previewTruncated: false, sourceEventId: `${name}-${kind}` } });
  };
  const showPlan = fixtureParams.has('plan');
  const toolsDone = step === 'answering' || step === 'done';
  if (showPlan) {
    const planBlock = block('plan', 3, { kind: 'tool', toolName: 'update_plan', callId: 'plan', status: 'completed',
      summary: 'update_plan', summaryRef: null, outputRef: null }, 'tool_result');
    const operation = { taskPlan: { plan: [
      { step: 'Read source notes', status: 'completed' },
      { step: 'Compare the supporting details', status: toolsDone ? 'completed' : 'in_progress' },
      { step: 'Write the decision', status: toolsDone ? 'completed' : 'pending' },
    ] } };
    blocks.push({ ...planBlock, presentation: { ...planBlock.presentation, operation } });
  }
  const readSequence = visual ? 6 : showPlan ? 4 : 3;
  if (visual && step !== 'thinking') {
    const titleRef = { refId: 'tool-output:title-read', revision: '2', byteLength: String(encoder.encode(readOutput).length) };
    const operations = [
      { callId: 'title-read', toolName: 'read', input: { path: 'src/title.ts' }, sequence: 3, outputRef: titleRef,
        result: { path: 'src/title.ts', startLine: 7, endLine: 9, totalLines: 45,
          contentStartByte: encoder.encode(readPrefix).length, contentByteLength: encoder.encode(snippet).length } },
      { callId: 'search', toolName: 'bash', input: { command: 'rg -n "title|footer|workspaceComposerModel|workspaceActivityGroup|workspaceToolExcerpt|workspaceQueuedActions|workspaceTranscriptBlock" src/',
          description: 'Find title, footer, workspaceComposerModel, workspaceActivityGroup, workspaceToolExcerpt, workspaceQueuedActions and workspaceTranscriptBlock' },
        sequence: 4, outputRef: null, result: { kind: 'command', exitCode: 0, outputPreview: 'title.ts:7: export function title(path: string) {' } },
      { callId: 'materials', toolName: 'search_materials', input: { query: 'Deployment guide' }, sequence: 5, outputRef: null, result: {} },
    ];
    for (const { callId, toolName, sequence, input, outputRef, result } of operations) {
      send(id, 'operation', { detail: { kind: 'call', callId, toolName, normalizedInput: input, resultState: null, operations: [],
        previewTruncated: false, sourceEventId: `${callId}-call` } });
      send(id, 'operation', { detail: { kind: 'result', callId, toolName, normalizedInput: null, resultState: 'successWithOutput',
        operations: [{ callId, toolName, status: 'completed', resultState: 'successWithOutput', ...result }],
        previewTruncated: false, sourceEventId: `${callId}-result` } });
      blocks.push({ ...block(`tool:${callId}`, sequence, { kind: 'tool', toolName, callId, status: 'completed',
        summary: toolName, summaryRef: null, outputRef }, 'tool_result'), blockRevision: '2' });
    }
  }
  if (step !== 'thinking') {
    blocks.push(block('chat-read', readSequence, { kind: 'tool', toolName: 'read', callId: 'read-call', status: step === 'reading' ? 'running' : 'completed',
      summary: 'Read notes', summaryRef: null, outputRef: null }, 'tool_call'));
    operation('read', 'call', 'workspace/notes.txt');
  }
  if (step === 'writing' || toolsDone) {
    operation('read', 'result', 'workspace/notes.txt', { totalLines: 12 });
    blocks.push(block('chat-interim', readSequence + 1, { kind: 'notice', noticeType: 'model_process_summary', content: text('The notes agree on the first decision. I am checking the remaining detail.'), status: 'completed' }, 'phase_event'),
      block('chat-edit', readSequence + 2, { kind: 'tool', toolName: 'edit', callId: 'edit-call', status: step === 'writing' ? 'running' : 'completed',
        summary: 'Edit conclusion', summaryRef: null, outputRef: null }, 'tool_call'));
    operation('edit', 'call', 'workspace/decision.md');
  }
  const accepted = chatRequests.find(request => request.path.endsWith('/supplements'));
  if (accepted) blocks.push(block(`message:turn:supplement:${accepted.body.supplementId}`, readSequence + 3, {
    kind: 'notice', noticeType: 'turn_supplement', content: text(String(accepted.body.message)), status: 'completed',
    ...(Array.isArray(accepted.body.attachmentRefs) && accepted.body.attachmentRefs.length ? { attachmentRefs: accepted.body.attachmentRefs } : {}),
  }, 'turn_supplement'));
  if (toolsDone) {
    operation('edit', 'result', 'workspace/decision.md', { added: 1, removed: 1, diffPreview: '- Draft\n+ Decision' });
  }
  if (fixtureParams.has('child') && step === 'done') {
    childJobs.forEach((job, index) => {
      blocks.push(block(`chat-child-${index}`, readSequence + 3 + index, { kind: 'tool', toolName: childJobs.length > 1 && index < 4 ? 'agent' : 'followup_task',
        callId: job.callId, status: 'completed', summary: job.description, summaryRef: null, outputRef: null }, 'tool_result'));
    });
  }
  if (step === 'done') {
    history.replaceState({}, '', chatRoute);
    blocks.push(block('chat-answer', readSequence + 3 + childJobs.length, { kind: 'assistantText', content: text('The decision is recorded. The original notes are unchanged.'), status: 'completed' }, 'assistant_message'));
  }
  const sourceHighWater = blocks.at(-1)!.orderKey.sourceSequence;
  send(id, 'snapshot', { page: { schema: 'transcript.page.v1', sessionId: id, projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    sourceHighWater, blocks, olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: sourceHighWater }] } });
  send(id, 'checkpoint', { projectionGeneration: 'generation', sourceHighWater, agentRun: { agentRunId: 'run',
    status: step === 'done' ? 'completed' : 'running', startedAt: new Date(observedAtMs).toISOString(), completedAt: step === 'done' ? new Date().toISOString() : null } }, `chat:${step}`);
  if (step !== 'done') send(id, 'activity', { agentRunId: 'run', sourceHighWater, activity: step === 'thinking' ? 'thinking' : 'working' });
  if (step === 'answering') send(id, 'live', { agentRunId: 'run', live: { messageId: 'chat-answer', turnId: 'turn',
    afterSequence: Number(sourceHighWater), revision: 1, text: 'The decision is recorded.', reasoning: null } });
}
Object.assign(window, { sessionNavigationFixture: { requests, failures, mutations, chatRequests, chatStep, childStep, pathname: () => router.state.location.pathname, ready: () => streams.has('session-4'),
  disconnectChildren: () => dropChildStream(),
  connected: (id: string) => streams.has(id), hydrate, navigate: (id: string) => router.navigate(`/w/workspace/sessions/${id}`),
  trash: () => router.navigate('/w/workspace/settings/archive?view=deleted'),
  library: () => router.navigate('/w/workspace/library'),
  pin: (id: string, pinned: boolean, streamId = chatSession) => { rows.find(row => row.id === id)!.isPinned = pinned; send(streamId, 'navigation', { snapshotId: `pin-${Date.now()}`, offset: 0, hasMore: false, sessions: rows }); },
  task: () => router.navigate('/w/workspace/work/tasks/CW-12'),
  reports: () => router.navigate('/w/workspace/reports'),
  preferences: () => router.navigate('/w/workspace/settings/preferences'),
  back: () => router.navigate(-1), forward: () => router.navigate(1), search: () => router.state.location.search,
  repeatNavigation: (id: string) => send(id, 'navigation', { snapshotId: `${id}-repeat`, offset: 0, hasMore: false, sessions: rows }),
  live: (id: string) => send(id, 'live', { agentRunId: 'run', live: { messageId: 'live-answer', turnId: 'turn', afterSequence: 1,
    revision: '1', text: 'Incremental live answer', reasoning: null } }),
} });
createRoot(document.getElementById('fixture')!).render(<FrontendProvider iconStrokeWidth={2}><RouterProvider router={router} /></FrontendProvider>);
