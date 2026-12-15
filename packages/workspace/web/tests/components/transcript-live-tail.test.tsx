// @vitest-environment jsdom
import { act, cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, test, vi } from 'vitest';
import { useSyncExternalStore } from 'react';
import { configureApi } from '../../src/api';
import { createTranscriptViewStore } from '../../src/chat/transcriptViewStore';
import { WorkspacePresentationController } from '../../src/chat/workspacePresentationController';
import { TranscriptToolOperationRegistry } from '../../src/chat/transcriptToolOperations';
import { TranscriptBlockRow, TranscriptLiveTail, TranscriptToolGroupCard, TranscriptToolNode } from '../../src/chat/TranscriptBlockContent';

vi.mock('../../src/i18n', () => ({ useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }) }));
vi.mock('../../src/chat/MarkdownContent', () => ({ MarkdownContent: ({ text }: { text: string }) => <div data-testid="markdown-body">{text}</div> }));
vi.mock('../../src/chat/useStickToBottom', () => ({ useStickToBottom: () => ({ current: null }) }));
vi.mock('../../src/chat/AnimatedDisclosure', () => ({ AnimatedDisclosure: ({ expanded, children }: { expanded: boolean; children: React.ReactNode }) => expanded ? children : null }));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const live = { messageId: 'answer', turnId: 'turn', afterSourceHighWater: '0', revision: 1,
  text: 'First streamed answer', reasoning: null };

test('ordinary streamed answer is visible even when the model has no reasoning', () => {
  const view = render(<TranscriptLiveTail live={live} />);
  expect(screen.getByText('First streamed answer')).toBeTruthy();
  view.rerender(<TranscriptLiveTail live={{ ...live, revision: 2, text: 'First streamed answer continues' }} />);
  expect(screen.getByText('First streamed answer continues')).toBeTruthy();
  expect(screen.queryByText('First streamed answer')).toBeNull();
});

test('live reasoning never renders or offers a disclosure, with or without an answer', () => {
  const reasoning = { blockId: 'reasoning:request', requestId: 'request', text: 'Reasoning in progress' };
  const view = render(<TranscriptLiveTail live={{ ...live, reasoning }} />);
  expect(screen.getByText('First streamed answer')).toBeTruthy();
  expect(screen.queryByText(reasoning.text)).toBeNull();
  expect(screen.queryByRole('button')).toBeNull();
  view.rerender(<TranscriptLiveTail live={{ ...live, text: '', reasoning }} />);
  expect(view.container.textContent).toBe('');
});


for (const replacement of ['answer', 'tool-call commentary', 'batched tool-call commentaries']) test(`live text hands off once to ${replacement} even when its checkpoint is lost`, async () => {
  const processSummary = replacement !== 'answer';
  const multiple = replacement === 'batched tool-call commentaries';
  const store = createTranscriptViewStore();
  const identity = { workspaceId: 'workspace', sessionId: 'session' };
  const controller = new WorkspacePresentationController({ ...identity, store });
  const common = { schema: 'workspace.presentation.v1', ...identity } as const;
  const page = { schema: 'transcript.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    sourceHighWater: '0', olderCursor: null, hasOlder: false, resumeCursors: [], blocks: [] } as const;
  await controller.acceptWithBackpressure({ cursor: null, item: { ...common, kind: 'snapshot', page } });
  await controller.acceptWithBackpressure({ cursor: null, item: { ...common, kind: 'live', agentRunId: 'run',
    live: { messageId: 'answer', turnId: 'turn', afterSequence: 0, revision: 1, text: 'abcdef', reasoning: null } } });
  const blockId = processSummary ? 'notice:process-summary' : 'answer';
  function View() {
    const current = useSyncExternalStore(store.subscribeLive, store.getLiveSnapshot, store.getLiveSnapshot);
    return <><TranscriptBlockRow store={store} blockId={blockId} /><TranscriptBlockRow store={store} blockId="notice:later-summary" />{current ? <TranscriptLiveTail live={current} /> : null}</>;
  }
  render(<View />);
  const once = () => {
    expect(screen.getAllByTestId('markdown-body').map(element => element.textContent)).toEqual(['abcdef']);
  };
  once();
  const reference = { refId: 'session-event:answer', revision: '1', byteLength: '6' };
  const block = { blockId, blockRevision: '1', orderKey: { sourceSequence: '1', ordinal: 0 },
    body: { kind: processSummary ? 'notice' : 'assistantText', ...(processSummary ? { noticeType: 'model_process_summary' } : {}),
      content: { inlineContent: null, sourceRef: reference }, status: processSummary ? 'running' : 'completed' } };
  const laterReference = { refId: 'session-event:later-summary', revision: '1', byteLength: '5' };
  const later = { blockId: 'notice:later-summary', blockRevision: '1', orderKey: { sourceSequence: '2', ordinal: 0 },
    body: { kind: 'notice', noticeType: 'model_process_summary', content: { inlineContent: null, sourceRef: laterReference }, status: 'running' } };
  const water = multiple ? '2' : '1';
  await act(async () => controller.acceptWithBackpressure({ cursor: null, item: { ...common, kind: 'patches', page: {
    schema: 'transcript.patch.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    throughSourceHighWater: water, nextSourceHighWater: water, hasMore: false, patches: [{ schema: 'transcript.patch.v1', sessionId: 'session',
      projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation', sourceHighWater: water, streamId: 'workspace-transcript.v1',
      appliedCursor: water, upserts: multiple ? [later, block] : [block], removals: [] }],
  } } }));
  once();
  const content = (startOffset: string, endOffset: string, text: string, hasMore: boolean) => ({ cursor: null, item: { ...common, kind: 'content' as const,
    range: { schema: 'transcript.content.range.v1' as const, sessionId: 'session', projectionVersion: 'transcript.projection.v1' as const,
      projectionGeneration: 'generation', ...reference, startOffset, endOffset, content: text, hasMore } } });
  await act(async () => controller.acceptWithBackpressure(content('0', '3', 'abc', true)));
  once();
  await act(async () => controller.acceptWithBackpressure(content('3', '6', 'def', false)));
  once();
  expect(controller.lastCursor).toBeNull();
  await act(async () => controller.acceptWithBackpressure({ cursor: null, item: { ...common, kind: 'live', agentRunId: 'run',
    live: { messageId: 'answer', turnId: 'turn', afterSequence: 0, revision: 2, text: 'abcdef', reasoning: null } } }));
  once();
  if (multiple) await act(async () => controller.acceptWithBackpressure({ cursor: null, item: { ...common, kind: 'content', range: {
    schema: 'transcript.content.range.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    ...laterReference, startOffset: '0', endOffset: '5', content: 'later', hasMore: false,
  } } }));
  await act(async () => controller.acceptWithBackpressure({ cursor: null, item: { ...common, kind: 'live', agentRunId: 'run',
    live: { messageId: 'next-answer', turnId: 'next-turn', afterSequence: Number(water), revision: 1, text: 'abcdef', reasoning: null } } }));
  expect(screen.getAllByTestId('markdown-body').map(element => element.textContent)).toEqual(multiple ? ['abcdef', 'later', 'abcdef'] : ['abcdef', 'abcdef']);
});


test('only explicitly truncated tool detail gains an authorized complete-download link', async () => {
  configureApi({ apiBaseUrl: 'https://example.test' });
  const user = userEvent.setup();
  const store = createTranscriptViewStore();
  store.openTail({ schema: 'transcript.page.v1', sessionId: 'session/one', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    sourceHighWater: '1', olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '1' }],
    blocks: [{ blockId: 'tool', blockRevision: '1', orderKey: { sourceSequence: '1', ordinal: 0 }, body: {
      kind: 'tool', callId: 'call', toolName: 'exec_command', status: 'completed', summary: 'Inspect files', summaryRef: null, outputRef: null,
    } }],
  });
  const registry = new TranscriptToolOperationRegistry();
  const record = { callId: 'call', call: { normalizedInput: { command: 'pwd' } }, result: null, operations: [], status: 'completed' as const,
    previewTruncated: true, detailSourceEventId: 'event:large/input' };
  vi.spyOn(registry, 'getSnapshot').mockReturnValue({ version: 1, records: new Map([['call', record]]) });
  const view = render(<TranscriptToolGroupCard store={store} blockIds={['tool']} toolOperations={registry} />);
  await user.click(screen.getByRole('button', { expanded: false }));
  const link = screen.getByRole('link', { name: 'libraryObjectRoute.downloadFile' });
  expect(link.getAttribute('href')).toBe('https://example.test/api/sessions/session%2Fone/presentation/operation?sourceEventId=event%3Alarge%2Finput');
  expect(link.hasAttribute('download')).toBe(true);
  vi.mocked(registry.getSnapshot).mockReturnValue({ version: 2, records: new Map([['call', { ...record, previewTruncated: false }]]) });
  view.rerender(<TranscriptToolGroupCard store={store} blockIds={['tool']} toolOperations={registry} />);
  expect(screen.queryByRole('link', { name: 'libraryObjectRoute.downloadFile' })).toBeNull();
});


test('each tool opens directly to its command and output while failures stay visible', async () => {
  const user = userEvent.setup();
  const store = createTranscriptViewStore();
  store.openTail({ schema: 'transcript.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    sourceHighWater: '2', olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '2' }],
    blocks: ['first', 'second'].map((id, index) => ({ blockId: id, blockRevision: '1', orderKey: { sourceSequence: String(index + 1), ordinal: 0 }, body: {
      kind: 'tool', callId: id, toolName: 'bash', status: index ? 'failed' : 'completed', summary: id, summaryRef: null, outputRef: null,
    } })),
  });
  const registry = new TranscriptToolOperationRegistry();
  const records = ['first', 'second'].map((id, index) => [id, { callId: id, call: { toolName: 'bash', normalizedInput: { command: `echo ${id}` } },
    result: null, status: index ? 'failed' as const : 'completed' as const,
    operations: [{ callId: id, toolName: 'bash', kind: 'command', outputPreview: `${id} output`, ...(index ? { error: 'Permission denied' } : {}) }],
  }] as const);
  vi.spyOn(registry, 'getSnapshot').mockReturnValue({ version: 1, records: new Map(records) });
  render(<TranscriptToolGroupCard store={store} blockIds={['first', 'second']} toolOperations={registry} />);
  expect(screen.queryByRole('button', { name: /echo first/ })).toBeNull();
  await user.click(screen.getByRole('button', { expanded: false }));
  expect(screen.getByText('transcriptTool.status.failed')).toBeTruthy();
  expect(screen.queryByText('first output')).toBeNull();
  await user.click(screen.getByRole('button', { name: /echo first/ }));
  const command = screen.getByRole('region', { name: 'Command' });
  expect(command.textContent).toBe('$echo first');
  expect(screen.queryByText('Output')).toBeNull();
  expect(within(screen.getByRole('region', { name: 'Output' })).getByText('first output')).toBeTruthy();
  expect(screen.queryByText('second output')).toBeNull();
  await user.click(screen.getByRole('button', { name: /echo second/ }));
  expect(screen.getByText('first output')).toBeTruthy();
  expect(screen.getByText('second output')).toBeTruthy();
  expect(screen.getByRole('alert').textContent).toBe('Permission denied');
  await user.click(screen.getByRole('button', { name: /echo first/ }));
  expect(screen.queryByText('first output')).toBeNull();
  expect(screen.getByText('second output')).toBeTruthy();
});

test('a new file has a path, a positive count and numbered content without redundant headings', async () => {
  const user = userEvent.setup();
  render(<TranscriptToolNode call={{ toolName: 'write', normalizedInput: { path: 'src/demo.txt' } }}
    operation={{ toolName: 'write', added: 2, removed: 0, diffPreview: '--- /dev/null\n+++ src/demo.txt\n@@ -0,0 +1,2 @@\n+hello\n+world',
      outputPreview: 'Wrote demo.txt' }} outputRef={null} status="completed" />);
  await user.click(screen.getByRole('button', { name: 'Created demo.txt +2' }));
  const diff = within(screen.getByRole('region', { name: 'Diff' }));
  expect(diff.getByText('src/demo.txt')).toBeTruthy();
  expect(diff.getAllByRole('code').map(item => item.textContent)).toEqual(['hello', 'world']);
  expect(diff.getByText('2')).toBeTruthy();
  expect(screen.queryByText('Diff')).toBeNull();
  expect(screen.queryByText('Output')).toBeNull();
  expect(screen.getByRole('region', { name: 'Output' }).textContent).toBe('Wrote demo.txt');
});

test('edits track both coordinate systems and never invent missing context', async () => {
  render(<TranscriptToolNode call={{ toolName: 'edit' }}
    operation={{ toolName: 'edit', path: 'a.py', added: 2, removed: 1,
      diffPreview: '--- a.py\n+++ a.py\n@@ -3,3 +3,4 @@\n before\n+added\n-old\n+replacement\n after' }}
    outputRef={null} status="completed" />);
  await userEvent.click(screen.getByRole('button', { name: /Edited a.py \+2\s*−1/ }));
  const diff = within(screen.getByRole('region', { name: 'Diff' }));
  expect(diff.getAllByRole('code').map(item => item.textContent)).toEqual(['before', 'added', 'old', 'replacement', 'after']);
  expect(diff.getAllByText(/^\d+$/).map(item => item.textContent)).toEqual(['3', '4', '4', '5', '6']);
});

test('a shortened diff retains the raw preview and the full recorded counts', async () => {
  const diffPreview = '--- a.py\n+++ a.py\n@@ -12,2 +12,30 @@\n-old\n...';
  render(<TranscriptToolNode call={{ toolName: 'write' }} operation={{ toolName: 'write', path: 'a.py', added: 30, removed: 2, diffPreview }}
    outputRef={null} status="completed" />);
  await userEvent.click(screen.getByRole('button', { name: /Edited a.py \+30\s*−2/ }));
  expect(screen.getByRole('region', { name: 'Diff' }).textContent).toContain(diffPreview);
});

const edit = { callId: 'change', path: 'docs/message.txt', toolName: 'edit', status: 'ok',
  resultState: 'successWithOutput', added: 2, removed: 2 };
const editResult = { kind: 'result' as const, callId: edit.callId, toolName: edit.toolName, normalizedInput: null,
  resultState: edit.resultState, previewTruncated: false, sourceEventId: 'result:1/edit' };
const deferredEdit = { ...edit, diffDeferred: true, created: false };
const patch = '--- docs/message.txt\n+++ docs/message.txt\n@@ -3,2 +3,2 @@\n context\n-before\n+after\n@@ -90 +90 @@\n-old line\n\\ No newline at end of file\n+new line\n';

test('the file row fetches its own full result only when expanded and renders multiple hunks', async () => {
  configureApi({ apiBaseUrl: 'https://example.test' });
  const request = vi.fn().mockResolvedValue(Response.json({ ...editResult, operations: [{ ...edit, diffPreview: patch }] }));
  vi.stubGlobal('fetch', request);
  const user = userEvent.setup();
  const store = createTranscriptViewStore();
  store.openTail({ schema: 'transcript.page.v1', sessionId: 'session/one', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    sourceHighWater: '1', olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '1' }],
    blocks: [{ blockId: 'tool', blockRevision: '1', orderKey: { sourceSequence: '1', ordinal: 0 }, body: {
      kind: 'tool', callId: edit.callId, toolName: edit.toolName, status: 'completed', summary: 'edit', summaryRef: null, outputRef: null,
    } }],
  });
  const registry = new TranscriptToolOperationRegistry();
  registry.applyPresentationDetail({ ...editResult, kind: 'call', sourceEventId: 'call-event', resultState: null, operations: [] });
  registry.applyPresentationDetail({ ...editResult, operations: [deferredEdit] });
  render(<TranscriptToolGroupCard store={store} blockIds={['tool']} toolOperations={registry} />);
  await user.click(screen.getByRole('button', { expanded: false }));
  expect(request).not.toHaveBeenCalled();
  expect(screen.queryByRole('link')).toBeNull();
  const button = screen.getByRole('button', { expanded: false, name: /Edited message.txt \+2\s*−2/ });
  button.focus();
  await user.keyboard('{Enter}');
  expect(await screen.findByText('new line')).toBeTruthy();
  expect(request).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledWith('https://example.test/api/sessions/session%2Fone/presentation/operation?sourceEventId=result%3A1%2Fedit',
    expect.objectContaining({ credentials: 'include' }));
  const diff = within(screen.getByRole('region', { name: 'Diff' }));
  expect(diff.getAllByText(/^\d+$/).map(el => el.textContent)).toEqual(['3', '4', '4', '90', '90']);
  expect(diff.getByText('\\ No newline at end of file')).toBeTruthy();
});

test('closing or replacing a pending diff releases the request and never displays a foreign result', async () => {
  configureApi({ apiBaseUrl: 'https://example.test' });
  const request = vi.fn().mockImplementationOnce(() => new Promise(() => {}))
    .mockResolvedValueOnce(Response.json({ ...editResult, operations: [{ ...edit, diffPreview: patch }] }))
    .mockResolvedValueOnce(Response.json({ error: 'forbidden' }, { status: 403 }));
  vi.stubGlobal('fetch', request);
  const row = (eventId: string) => <TranscriptToolNode call={edit} operation={deferredEdit} outputRef={null} status="completed"
    diffSource={{ sessionId: 'session', eventId, index: 0 }} />;
  const view = render(row(editResult.sourceEventId));
  await userEvent.click(screen.getByRole('button'));
  expect(screen.getByRole('status').textContent).toBe('transcriptBlockContent.loading');
  view.rerender(row('second'));
  expect(request.mock.calls[0][1].signal.aborted).toBe(true);
  expect((await screen.findByRole('alert')).textContent).toBe('transcriptBlockContent.unableToLoadContent');
  expect(screen.queryByText('new line')).toBeNull();
  await userEvent.click(screen.getByRole('button'));
  await userEvent.click(screen.getByRole('button'));
  expect(request).toHaveBeenCalledTimes(3);
  expect((await screen.findByRole('alert')).textContent).toBe('transcriptBlockContent.unableToLoadContent');
});

test('large changes keep the full unhighlighted diff including the last line', async () => {
  const diffPreview = '--- /dev/null\n+++ big.py\n@@ -0,0 +1,10001 @@\n' + '+line\n'.repeat(10000) + '+final line\n';
  render(<TranscriptToolNode call={{ toolName: 'write' }} operation={{ toolName: 'write', path: 'big.py', added: 10001, diffPreview }}
    outputRef={null} status="completed" />);
  await userEvent.click(screen.getByRole('button', { name: /Created big.py \+10001/ }));
  expect(screen.getByRole('region', { name: 'Diff' }).textContent).toContain(diffPreview);
});

test.each([
  ['Created', '--- /dev/null\n+++ file.txt\n'],
  ['Edited', '--- file.txt\n+++ file.txt\n'],
  ['Edited', '--- file.txt\n+++ file.txt\n@@ binary content replaced @@\n-<previous content is not UTF-8>\n+new text\n'],
])('preserves raw %s headers and non-text metadata for %j', async (verb, diffPreview) => {
  render(<TranscriptToolNode call={{ toolName: 'write' }} operation={{ toolName: 'write', path: 'file.txt', diffPreview }}
    outputRef={null} status="completed" />);
  await userEvent.click(screen.getByRole('button', { name: `${verb} file.txt` }));
  expect(screen.getByRole('region', { name: 'Diff' }).textContent).toContain(diffPreview);
});

test('a command description is the summary and an unstructured result keeps its Output label', async () => {
  render(<><TranscriptToolNode call={{ toolName: 'bash', normalizedInput: { description: 'Inspect files', command: 'ls -l' } }}
    operation={{ toolName: 'bash' }} outputRef={null} status="completed" />
    <TranscriptToolNode call={{ toolName: 'read' }} operation={{ path: 'docs', outputPreview: 'Directory listing' }}
      outputRef={null} status="completed" /></>);
  await userEvent.click(screen.getByRole('button', { name: 'Inspect files' }));
  expect(screen.getByRole('region', { name: 'Command' }).textContent).toContain('ls -l');
  expect(screen.queryByText('Command')).toBeNull();
  await userEvent.click(screen.getByRole('button', { name: 'Read docs' }));
  expect(within(screen.getByRole('region', { name: 'Output' })).getByText('Output')).toBeTruthy();
});
