// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, test, vi } from 'vitest';
import { createTranscriptViewStore } from '../../src/chat/transcriptViewStore';
import { WorkspacePresentationController } from '../../src/chat/workspacePresentationController';
import { TranscriptBlockRow, TranscriptToolGroupCard, TranscriptToolNode } from '../../src/chat/TranscriptBlockContent';
import { TranscriptToolOperationRegistry } from '../../src/chat/transcriptToolOperations';
import { TranscriptReferencedContent } from '../../src/chat/TranscriptReferencedContent';

const { read } = vi.hoisted(() => ({ read: vi.fn() }));
vi.mock('../../src/i18n', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../../src/chat/MarkdownContent', () => ({ MarkdownContent: ({ text }: { text: string }) => <div>{text}</div> }));
vi.mock('../../src/chat/transcriptContentRanges', () => ({ loadTranscriptContentRange: read }));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); read.mockReset(); });

for (const delivery of ['content', 'execution_file']) test(`material ${delivery} preserves its output and only content reads expose recorded evidence`, async () => {
  vi.stubGlobal('matchMedia', () => ({ matches: true }));
  const user = userEvent.setup();
  const store = createTranscriptViewStore();
  const toolOperations = new TranscriptToolOperationRegistry();
  const result = delivery === 'execution_file'
    ? { kind: 'execution_file', delivery: 'execution_file', inputRef: 'library:report', path: '/workspace/inputs/report.zip',
      displayName: 'Report archive', contentType: 'application/zip', sourceVersion: '3', sha256: 'sha256:' + 'a'.repeat(64), sizeBytes: 1024 }
    : { disposition: 'ready', items: [{ displayName: 'Report', content: 'Report evidence' }] };
  const output = JSON.stringify(result);
  const byteLength = String(new TextEncoder().encode(output).length);
  const reference = { refId: 'session-event:material-output', revision: '1', byteLength };
  store.openTail({ schema: 'transcript.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1',
    projectionGeneration: 'generation', sourceHighWater: '3', olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '3' }],
    blocks: [{ blockId: 'material', blockRevision: '1', orderKey: { sourceSequence: '3', ordinal: 0 }, body: {
      kind: 'tool', callId: 'call', toolName: 'read_material', status: 'completed', summary: 'read_material', summaryRef: null, outputRef: reference,
    } }],
  });
  toolOperations.applyPresentationDetail({ kind: 'call', callId: 'call', toolName: 'read_material',
    normalizedInput: { input_ref: 'library:report', delivery }, resultState: null, operations: [],
    previewTruncated: false, sourceEventId: 'call-event' });
  read.mockResolvedValue({ content: output, startOffset: '0', endOffset: byteLength, hasMore: false });
  const citation = { citationId: 'citation:report', passage: null, inputRef: 'library:report', displayName: 'Report', sourceToolCallId: 'call', sourceUrl: '/api/citations/citation:report' };
  const later = { ...citation, citationId: 'citation:later', sourceUrl: '/api/citations/citation:later' };
  const onShowCitation = vi.fn();
  render(<TranscriptToolGroupCard store={store} blockIds={['material']} toolOperations={toolOperations}
    citations={new Map(delivery === 'content' ? [['3', { agentRunId: 'run', answer: { sourceSequence: null, references: [] },
      citations: [citation, later] }]] : [])} onShowCitation={onShowCitation} />);
  const heading = delivery === 'execution_file' ? /Original available for execution/ : /Read material/;
  expect(screen.queryByRole('button', { name: 'Report' })).toBeNull();
  await user.click(screen.getByRole('button', { expanded: false }));
  await user.click(screen.getByRole('button', { name: heading, expanded: false }));
  await waitFor(() => expect(screen.getByText(output)).toBeTruthy());
  if (delivery === 'content') {
    await user.click(screen.getByRole('button', { name: 'Report' }));
    expect(onShowCitation).toHaveBeenCalledWith(citation, expect.anything(), undefined, [citation, later]);
  } else {
    expect(screen.queryByText('transcriptBlockContent.toolSources')).toBeNull();
    expect(screen.getByText(output).textContent).toContain('/workspace/inputs/report.zip');
    expect(screen.getByText(output).textContent).toContain('Report archive');
    await act(async () => toolOperations.applyPresentationDetail({ kind: 'result', callId: 'call', toolName: 'read_material',
      normalizedInput: null, resultState: 'failed', operations: [], previewTruncated: false, sourceEventId: 'failed-result' }));
    expect(screen.queryByRole('button', { name: /Original available for execution/ })).toBeNull();
    expect(screen.getByRole('button', { name: /Fetch original/ })).toBeTruthy();
  }
});

test('a file read opens its verified byte span with the recorded line range', async () => {
  vi.stubGlobal('matchMedia', () => ({ matches: true }));
  const user = userEvent.setup();
  const store = createTranscriptViewStore();
  const operations = new TranscriptToolOperationRegistry();
  const prefix = '读取 src/sample.rs\n';
  const snippet = 'const x = "文字";\nreturn x;';
  const output = `${prefix}${snippet}\nRead complete`;
  const length = (value: string) => new TextEncoder().encode(value).byteLength;
  const reference = { refId: 'tool-output:read-call', revision: '2', byteLength: String(length(output)) };
  store.openTail({ schema: 'transcript.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    sourceHighWater: '2', olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '2' }],
    blocks: [{ blockId: 'read', blockRevision: '2', orderKey: { sourceSequence: '2', ordinal: 0 }, body: {
      kind: 'tool', callId: 'read-call', toolName: 'read', status: 'completed', summary: 'Read sample.rs', summaryRef: null, outputRef: reference,
    } }],
  });
  operations.applyPresentationDetail({ kind: 'result', callId: 'read-call', toolName: 'read', normalizedInput: null,
    resultState: 'successWithOutput', previewTruncated: false, sourceEventId: 'read-result', operations: [{
      callId: 'read-call', toolName: 'read', status: 'completed', resultState: 'successWithOutput', path: 'src/sample.rs',
      startLine: 7, endLine: 8, totalLines: 25, contentStartByte: length(prefix), contentByteLength: length(snippet),
    }],
  });
  read.mockResolvedValue({ content: output, startOffset: '0', endOffset: reference.byteLength, hasMore: false });
  render(<TranscriptToolGroupCard store={store} blockIds={['read']} toolOperations={operations} />);
  await user.click(screen.getByRole('button', { name: 'Read sample.rs (7–8)', expanded: false }));
  expect(read).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button', { name: 'Read sample.rs (7–8)', expanded: false }));
  const detail = screen.getByRole('region', { name: 'src/sample.rs' });
  await waitFor(() => expect(within(detail).getAllByRole('code').map(line => line.textContent).join('\n')).toBe(snippet));
  expect(within(detail).getAllByText(/^\d+$/).map(line => line.textContent)).toEqual(['7', '8']);
  expect(detail.textContent).not.toContain(prefix);
  expect(detail.textContent).not.toContain('Read complete');
});

test('evicted historical content waits until it becomes visible before demand reading', async () => {
  let visible!: () => void;
  vi.stubGlobal('IntersectionObserver', class {
    constructor(private readonly callback: (entries: { isIntersecting: boolean }[]) => void) {}
    observe() { visible = () => this.callback([{ isIntersecting: true }]); }
    disconnect() {}
  });
  read.mockResolvedValue({ content: 'Visible historical content', startOffset: '0', endOffset: '26', hasMore: false });
  render(<TranscriptReferencedContent sessionId="session" projectionGeneration="generation"
    reference={{ refId: 'session-event:history', revision: '1', byteLength: '26' }} mode="markdown" deferUntilVisible />);
  expect(visible).toBeTypeOf('function');
  expect(read).not.toHaveBeenCalled();
  await act(async () => visible());
  await screen.findByText('Visible historical content');
  expect(read).toHaveBeenCalledTimes(1);
});


for (const deferredReturn of [false, true]) test(`async snapshot publication owns pushed references before React can start an HTTP reader (${deferredReturn ? 'deferred return' : 'immediate async return'})`, async () => {
  const store = createTranscriptViewStore();
  const common = { schema: 'workspace.presentation.v1', workspaceId: 'workspace', sessionId: 'session' } as const;
  const reference = { refId: 'session-event:answer', revision: '1', byteLength: '6' };
  const page = { schema: 'transcript.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation', sourceHighWater: '1',
    olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '1' }],
    blocks: [{ blockId: 'answer', blockRevision: '1', orderKey: { sourceSequence: '1', ordinal: 0 }, body: { kind: 'assistantText',
      content: { inlineContent: null, sourceRef: reference }, status: 'completed' } }],
  } as const;
  let acknowledge!: () => void;
  const acknowledgment = new Promise<void>(resolve => { acknowledge = resolve; });
  const controller = new WorkspacePresentationController({ workspaceId: 'workspace', sessionId: 'session', store,
    applySnapshot: async fresh => {
      const epoch = store.openTail(fresh);
      if (deferredReturn) await acknowledgment;
      return epoch;
    },
  });
  read.mockResolvedValue({ content: 'abcdef', startOffset: '0', endOffset: '6', hasMore: false });
  render(<TranscriptBlockRow store={store} blockId="answer" />);
  let publication!: Promise<void>;
  await act(async () => {
    publication = controller.acceptWithBackpressure({ cursor: null, item: { ...common, kind: 'snapshot', page } });
    if (!deferredReturn) await publication;
  });
  try {
    await screen.findByRole('button', { name: 'agentRunRow.copyAnswer' });
    expect(read).not.toHaveBeenCalled();
  } finally {
    await act(async () => { acknowledge(); await publication; });
  }
  await act(async () => controller.acceptWithBackpressure({ cursor: null, item: { ...common, kind: 'content', range: {
    schema: 'transcript.content.range.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    ...reference, startOffset: '0', endOffset: '6', content: 'abcdef', hasMore: false,
  } } }));
  expect(screen.getByText('abcdef')).toBeTruthy();
  expect(read).not.toHaveBeenCalled();
});

for (const available of [true, false]) test(`command preview shares a single output with its full result (available=${available})`, async () => {
  vi.stubGlobal('matchMedia', () => ({ matches: true }));
  const store = createTranscriptViewStore();
  store.openTail({ schema: 'transcript.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1',
    projectionGeneration: 'generation', sourceHighWater: '1', olderCursor: null, hasOlder: false,
    resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '1' }], blocks: [] });
  let finish!: () => void;
  read.mockImplementationOnce(() => new Promise((resolve, reject) => {
    finish = () => available ? resolve({ content: 'hello world', startOffset: '0', endOffset: '11', hasMore: false })
      : reject(new Error('unavailable'));
  }));
  render(<TranscriptToolNode store={store} call={{ toolName: 'bash', normalizedInput: { command: 'echo hello world' } }}
    operation={{ toolName: 'bash', kind: 'command', outputPreview: 'hello' }}
    outputRef={{ refId: 'tool-output:hello', revision: '1', byteLength: '11' }} status="completed" />);
  await userEvent.click(screen.getByRole('button', { name: /echo hello world/ }));
  const output = screen.getByRole('region', { name: 'Output' });
  expect(output.textContent).toBe('hello');
  await act(async () => { finish(); });
  if (available) expect(output.textContent).toBe('hello world');
  else {
    expect(within(output).getByText('hello')).toBeTruthy();
    expect(within(output).getByRole('alert')).toBeTruthy();
  }
});
