// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, test, vi } from 'vitest';
import { ConversationReadFeedback } from '../../src/chat/ConversationReadFeedback';
import { createTranscriptViewStore } from '../../src/chat/transcriptViewStore';
vi.mock('../../src/i18n', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
afterEach(cleanup);
const reference = { refId: 'session-event:answer', revision: '1', byteLength: '8' };
const page = { schema: 'transcript.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1',
  projectionGeneration: 'generation', sourceHighWater: '1', olderCursor: null, hasOlder: false,
  resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '1' }], blocks: [{ blockId: 'answer', blockRevision: '1',
    orderKey: { sourceSequence: '1', ordinal: 0 }, body: { kind: 'assistantText', status: 'completed', content: { inlineContent: null, sourceRef: reference } } }] };

test('a conversation error appears once a loading transcript has readable text', () => {
  const store = createTranscriptViewStore();
  const epoch = store.openTail(page);
  store.reservePresentationContent(epoch, page.blocks);
  render(<ConversationReadFeedback store={store} placement="content" error="appRoute.sessionDetailsUnavailable" loading
    checking={false} onCheck={() => {}} />);
  expect(screen.queryByRole('alert')).toBeNull();
  act(() => { store.applyPresentationContentRange({ schema: 'transcript.content.range.v1', sessionId: 'session',
    projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation', ...reference,
    startOffset: '0', endOffset: '4', content: 'read', hasMore: true }, epoch); });
  expect(screen.getByRole('alert').textContent).toContain('appRoute.sessionDetailsUnavailable');
  expect(screen.queryByRole('button')).toBeNull();
});

test('an initial history failure has no reconnect button', () => {
  const store = createTranscriptViewStore();
  const error = 'appRoute.historyUnavailable';
  render(<ConversationReadFeedback store={store} placement="empty" error={error} loading={false} checking={false} onCheck={() => {}} />);
  expect(screen.getByRole('alert').textContent).toContain(error);
  expect(screen.queryByRole('button')).toBeNull();
});

test('an accepted operation read can still be retried', () => {
  const store = createTranscriptViewStore();
  const onCheck = vi.fn();
  const props = { store, placement: 'empty', error: 'operations.acceptedReadFailed', loading: false, onCheck };
  const { rerender } = render(<ConversationReadFeedback {...props} checking />);
  const retry = screen.getByRole('button', { name: 'agentChat.retry' });
  expect(screen.getByRole('alert').textContent).toContain('operations.acceptedReadFailed');
  expect((retry as HTMLButtonElement).disabled).toBe(true);
  rerender(<ConversationReadFeedback {...props} checking={false} />);
  fireEvent.click(retry);
  expect(onCheck).toHaveBeenCalledOnce();
});
