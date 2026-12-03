import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { WorkspacePresentationController } from '../../src/chat/workspacePresentationController.ts';
import { readPresentationSseBlock, PresentationProtocolError } from '../../src/chat/workspacePresentationProtocol.ts';
import { streamWorkspacePresentation } from '../../src/chat/workspacePresentationTransport.ts';
import { createTranscriptViewStore } from '../../src/chat/transcriptViewStore.ts';
import { ApiError } from '../../src/api.ts';

const identity = { workspaceId: 'workspace', sessionId: 'session' };
const envelope = (kind, extra = {}) => ({ schema: 'workspace.presentation.v1', ...identity, kind, ...extra });
const entry = (kind, extra = {}, cursor = null) => ({ cursor, item: envelope(kind, extra) });
const page = (blocks = [], water = '0', generation = 'generation') => ({
  schema: 'transcript.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1',
  projectionGeneration: generation, sourceHighWater: water, blocks, olderCursor: null, hasOlder: false,
  resumeCursors: water === '0' ? [] : [{ streamId: 'workspace-transcript.v1', cursor: water }],
});
const block = (text = 'Committed answer', content = { inlineContent: text, sourceRef: null }) => ({
  blockId: 'answer', blockRevision: '1', orderKey: { sourceSequence: '1', ordinal: 0 },
  body: { kind: 'assistantText', content, status: 'completed' },
});
const patches = (blocks, water = '1', generation = 'generation') => ({
  schema: 'transcript.patch.page.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1',
  projectionGeneration: generation, throughSourceHighWater: water, nextSourceHighWater: water, hasMore: false,
  patches: [{ schema: 'transcript.patch.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1',
    projectionGeneration: generation, sourceHighWater: water, streamId: 'workspace-transcript.v1', appliedCursor: water,
    upserts: blocks, removals: [] }],
});
const checkpoint = (water = '0', generation = 'generation', status = 'running') => ({
  projectionGeneration: generation, sourceHighWater: water,
  agentRun: { agentRunId: 'run', status, startedAt: '2026-10-23T10:00:00Z', completedAt: status === 'running' ? null : '2026-10-23T10:00:01Z' },
});
const live = (text = 'Live answer') => ({ agentRunId: 'run', live: { afterSequence: 0, revision: 1, turnId: 'turn', messageId: 'answer', text, reasoning: null } });
const liveDelta = (extra = {}) => ({ agentRunId: 'run', delta: {
  afterSequence: 0, turnId: 'turn', messageId: 'answer', baseRevision: 1, revision: 2,
  textOffset: 7, text: '尾', reasoning: null, ...extra,
} });
const wire = (frames) => frames.map(({ item, cursor }) => `${cursor === null ? '' : `id: ${cursor}\n`}data: ${JSON.stringify(item)}\n\n`).join('');
function fixture(options = {}) {
  const store = createTranscriptViewStore();
  store.openTail(page());
  const checkpoints = [];
  const controller = new WorkspacePresentationController({ ...identity, store, onCheckpoint: value => checkpoints.push(value), ...options });
  return { store, checkpoints, controller };
}

test('presentation protocol rejects unknown fields, mismatched binding and non-checkpoint cursors', () => {
  assert.deepEqual(readPresentationSseBlock(wire([entry('navigation', { snapshotId: 'navigation', offset: 0, hasMore: false, sessions: [] })]), identity).item, envelope('navigation', { snapshotId: 'navigation', offset: 0, hasMore: false, sessions: [] }));
  for (const value of [entry('navigation', { snapshotId: 'navigation', offset: 0, hasMore: false, sessions: [], unexpected: true }), { ...entry('navigation', { snapshotId: 'navigation', offset: 0, hasMore: false, sessions: [] }), item: { ...envelope('navigation', { snapshotId: 'navigation', offset: 0, hasMore: false, sessions: [] }), workspaceId: 'other' } }, entry('navigation', { snapshotId: 'navigation', offset: 0, hasMore: false, sessions: [] }, 'received')]) {
    assert.throws(() => readPresentationSseBlock(wire([value]), identity));
  }
  assert.equal(readPresentationSseBlock(': heartbeat\n\n', identity), null);
});

test('live deltas append exact UTF-8 text and reasoning while leaving durable cursors unchanged', async () => {
  const { store, controller } = fixture();
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint(), 'applied:0'));
  const initial = entry('live', { ...live('流🙂'), live: { ...live('流🙂').live,
    reasoning: { blockId: 'reasoning:req', requestId: 'req', text: '想' } } });
  await controller.acceptWithBackpressure(readPresentationSseBlock(wire([initial]), identity));
  await controller.acceptWithBackpressure(readPresentationSseBlock(wire([entry('liveDelta', liveDelta({
    revision: 9, reasoning: { blockId: 'reasoning:req', requestId: 'req', offset: 3, text: '法' },
  }))]), identity));
  assert.equal(store.getLiveSnapshot().text, '流🙂尾');
  assert.equal(store.getLiveSnapshot().reasoning.text, '想法');
  assert.equal(store.getLiveSnapshot().revision, 9);
  assert.equal(controller.lastCursor, 'applied:0');
  assert.equal(store.getListSnapshot().appliedSourceHighWater, '0');
  const previous = store.getLiveSnapshot();
  await assert.rejects(controller.acceptWithBackpressure(entry('liveDelta', liveDelta())), error =>
    !(error instanceof PresentationProtocolError) && /baseline/.test(error.message));
  assert.equal(store.getLiveSnapshot(), previous);
  await controller.acceptWithBackpressure(entry('live', { ...live('更正'), live: { ...live('更正').live, revision: 10 } }));
  await controller.acceptWithBackpressure(entry('liveDelta', liveDelta({ baseRevision: 10, revision: 11, textOffset: 6, text: '。' })));
  assert.equal(store.getLiveSnapshot().text, '更正。');
  assert.equal(store.getLiveSnapshot().reasoning, null);
});

test('live delta protocol rejects malformed offsets, identities, revisions and acknowledgement attempts', async () => {
  const { controller } = fixture();
  const invalid = [
    { textOffset: -1 }, { textOffset: 0.5 }, { textOffset: Number.MAX_SAFE_INTEGER + 1 },
    { baseRevision: 0 }, { revision: 1 }, { afterSequence: -1 }, { unexpected: true },
    { messageId: '' }, { turnId: '' }, { reasoning: undefined },
    { reasoning: { blockId: 'wrong', requestId: 'req', offset: 0, text: 'a' } },
    { reasoning: { blockId: 'reasoning:req', requestId: 'req', offset: -1, text: 'a' } },
  ].map(changes => entry('liveDelta', liveDelta(changes)));
  invalid.push(entry('liveDelta', liveDelta(), 'must-not-ack'));
  for (const value of invalid) {
    assert.throws(() => readPresentationSseBlock(wire([value]), identity), PresentationProtocolError);
    await assert.rejects(controller.acceptWithBackpressure(value), PresentationProtocolError);
  }
  assert.equal(controller.lastCursor, null);
});

test('a lost live baseline reconnects from the durable cursor and restores a complete replacement', async () => {
  const { store, controller } = fixture();
  const abort = new AbortController();
  const cursors = [];
  const wrapped = {
    get lastCursor() { return controller.lastCursor; },
    async acceptWithBackpressure(value) {
      await controller.acceptWithBackpressure(value);
      if (value.item.kind === 'liveDelta' && store.getLiveSnapshot()?.text === '重新开始🙂尾') abort.abort();
    },
  };
  await streamWorkspacePresentation({ ...identity, controller: wrapped, signal: abort.signal,
    onConnection() {}, wait: async () => {}, retryLimit: 1,
    request: async (_path, options) => {
      cursors.push(options.headers?.['Last-Event-ID']);
      const frames = cursors.length === 1
        ? [entry('checkpoint', checkpoint(), 'applied:0'), entry('live', live('流🙂')),
          entry('liveDelta', liveDelta({ textOffset: 6 }))]
        : [entry('live', { ...live('重新开始🙂'), live: { ...live('重新开始🙂').live, revision: 5 } }),
          entry('liveDelta', liveDelta({ baseRevision: 5, revision: 6, textOffset: 16 }))];
      return new Response(wire(frames), { headers: { 'content-type': 'text/event-stream' } });
    },
  }).catch(error => assert.equal(error.name, 'AbortError'));
  assert.deepEqual(cursors, [undefined, 'applied:0']);
  assert.equal(store.getLiveSnapshot().text, '重新开始🙂尾');
  assert.equal(controller.lastCursor, 'applied:0');
});

test('clear and projection reset invalidate live delta baselines without erasing readable text early', async () => {
  for (const reset of [entry('live', { agentRunId: 'run', live: null }), entry('reset', { reason: 'projectionInvalidated' })]) {
    const { store, controller } = fixture();
    await controller.acceptWithBackpressure(entry('live', live('流🙂')));
    await controller.acceptWithBackpressure(reset);
    await assert.rejects(controller.acceptWithBackpressure(entry('liveDelta', liveDelta())), /baseline/);
    assert.equal(store.getLiveSnapshot().text, '流🙂');
  }
});

test('direct snapshot and patch frames render without any follow-up HTTP request', async () => {
  const { store, controller } = fixture();
  await controller.acceptWithBackpressure(entry('snapshot', { page: page() }));
  await controller.acceptWithBackpressure(entry('patches', { page: patches([block()]) }));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('1'), 'applied:1'));
  await controller.whenIdle();
  assert.equal(store.getBlockSnapshot('answer').body.content.inlineContent, 'Committed answer');
  assert.equal(controller.lastCursor, 'applied:1');
});

test('server terminal metadata stops the timer before projection catches up and retains live text', async () => {
  const { store, controller, checkpoints } = fixture();
  await controller.acceptWithBackpressure(entry('snapshot', { page: page() }));
  await controller.acceptWithBackpressure(entry('live', live()));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('1', 'generation', 'completed')));
  await controller.whenIdle();
  assert.equal(checkpoints.at(-1).agentRun.status, 'completed');
  assert.equal(store.getLiveSnapshot().text, 'Live answer');
  assert.equal(controller.lastCursor, null, 'an unacknowledged checkpoint cannot skip missing content');
  await controller.acceptWithBackpressure(entry('patches', { page: patches([block()]) }));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('1', 'generation', 'completed'), 'applied:1'));
  await controller.whenIdle();
  assert.equal(store.getLiveSnapshot(), null);
  assert.equal(controller.lastCursor, 'applied:1');
});

test('failed application never advances the resume cursor and replay remains idempotent', async () => {
  const { store, controller } = fixture();
  await controller.acceptWithBackpressure(entry('snapshot', { page: page() }));
  await controller.acceptWithBackpressure(entry('patches', { page: patches([block()]) }));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('1'), 'applied:1'));
  await controller.whenIdle();
  const conflict = entry('patches', { page: patches([block('Conflicting same revision')], '2') });
  await assert.rejects(controller.acceptWithBackpressure(conflict));
  assert.equal(controller.lastCursor, 'applied:1');
  assert.equal(store.getBlockSnapshot('answer').body.content.inlineContent, 'Committed answer');
});

async function rejectedPatchWithLoadedHistory() {
  const { store, controller } = fixture();
  const older = { ...block('Older answer'), blockId: 'older' };
  const tail = { ...block(), orderKey: { sourceSequence: '2', ordinal: 0 } };
  await controller.acceptWithBackpressure(entry('snapshot', {
    page: { ...page([tail], '2'), olderCursor: 'older-page', hasOlder: true },
  }));
  store.prependPage(page([older], '2'), store.getListSnapshot().viewEpoch);
  const applied = entry('checkpoint', checkpoint('2'), 'applied:2');
  await controller.acceptWithBackpressure(applied);

  const reference = { refId: 'session-event:older', revision: '2', byteLength: '3' };
  const replacement = {
    ...older, blockRevision: '2',
    body: { ...older.body, content: { inlineContent: null, sourceRef: reference } },
  };
  const conflict = entry('patches', { page: patches([replacement, { ...tail, blockId: 'collision' }], '3') });
  await assert.rejects(controller.acceptWithBackpressure(readPresentationSseBlock(wire([conflict]), identity)),
    /conflicting transcript block orderKey/);
  assert.deepEqual(store.getBlockSnapshot(older.blockId), older);
  assert.deepEqual(store.getListSnapshot().blockIds, ['older', 'answer']);
  assert.equal(store.getListSnapshot().appliedSourceHighWater, '2');
  assert.equal(controller.lastCursor, 'applied:2');
  return { store, controller, applied, reference, replacement };
}

test('a rejected patch leaves the acknowledged view ready and allows a valid retry', async () => {
  const { store, controller, applied, reference, replacement } = await rejectedPatchWithLoadedHistory();
  assert.equal(store.presentationContentReady(), true);
  assert.equal(store.getPresentationContentSnapshot(reference), null);
  await controller.acceptWithBackpressure(applied);

  const content = entry('content', { range: {
    schema: 'transcript.content.range.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1',
    projectionGeneration: 'generation', ...reference, startOffset: '0', endOffset: '3', content: 'new', hasMore: false,
  } });
  await assert.rejects(controller.acceptWithBackpressure(content), /no owning block/);

  const contentOnPublication = [];
  const unsubscribe = store.subscribeBlock(replacement.blockId, () => {
    contentOnPublication.push(store.getPresentationContentSnapshot(reference));
  });
  await controller.acceptWithBackpressure(entry('patches', { page: patches([replacement], '3') }));
  unsubscribe();
  assert.deepEqual(contentOnPublication, [{ content: '', complete: false, limited: false }]);
  await assert.rejects(controller.acceptWithBackpressure(entry('checkpoint', checkpoint('3'), 'applied:3')),
    /checkpoint content is not applied/);
  assert.equal(controller.lastCursor, 'applied:2');
  await controller.acceptWithBackpressure(content);
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('3'), 'applied:3'));
  assert.equal(store.getPresentationContentSnapshot(reference).content, 'new');
  assert.equal(controller.lastCursor, 'applied:3');

  store.releaseLoadedHistory();
  assert.deepEqual(store.getBlockSnapshot(replacement.blockId), replacement);
});

test('a rejected patch does not prevent releasing loaded history', async () => {
  const { store } = await rejectedPatchWithLoadedHistory();
  store.releaseLoadedHistory();
  assert.deepEqual(store.getListSnapshot().blockIds, ['answer']);
  assert.equal(store.getBlockSnapshot('older'), null);
});

test('an exact patch replay can deliver referenced content for an already loaded block', async () => {
  const store = createTranscriptViewStore();
  const reference = { refId: 'session-event:answer', revision: '1', byteLength: '3' };
  const answer = block('', { inlineContent: null, sourceRef: reference });
  store.openTail({ ...page([answer], '1'), resumeCursors: [{ streamId: 'workspace-transcript.v1', cursor: '0' }] });
  const controller = new WorkspacePresentationController({ ...identity, store });
  assert.equal(store.getPresentationContentSnapshot(reference), null);

  await controller.acceptWithBackpressure(entry('patches', { page: patches([answer]) }));
  await controller.acceptWithBackpressure(entry('content', { range: {
    schema: 'transcript.content.range.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1',
    projectionGeneration: 'generation', ...reference, startOffset: '0', endOffset: '3', content: 'abc', hasMore: false,
  } }));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('1'), 'applied:1'));
  assert.equal(store.getPresentationContentSnapshot(reference).content, 'abc');
  assert.equal(controller.lastCursor, 'applied:1');
});

test('reset preserves readable history until a valid replacement snapshot applies', async () => {
  const { store, controller } = fixture();
  await controller.acceptWithBackpressure(entry('snapshot', { page: page([block()], '1') }));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('1'), 'old:1'));
  await controller.acceptWithBackpressure(entry('reset', { reason: 'projectionInvalidated' }));
  assert.equal(store.getBlockSnapshot('answer').body.content.inlineContent, 'Committed answer');
  assert.equal(controller.lastCursor, null);
  await controller.acceptWithBackpressure(entry('snapshot', { page: page([block('Fresh answer')], '1', 'new-generation') }));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('1', 'new-generation'), 'new:1'));
  assert.equal(store.getBlockSnapshot('answer').body.content.inlineContent, 'Fresh answer');
  assert.equal(controller.lastCursor, 'new:1');
});

test('a late frame cannot write into another selected view', async () => {
  let current = true;
  const { store, controller } = fixture({ isCurrent: () => current });
  await controller.acceptWithBackpressure(entry('snapshot', { page: page() }));
  current = false;
  await controller.acceptWithBackpressure(entry('patches', { page: patches([block()]) }));
  assert.equal(store.getBlockSnapshot('answer'), null);
  assert.equal(controller.lastCursor, null);
});

test('pushed normal content appears progressively and the applied cursor waits for complete referenced bytes', async () => {
  const { store, controller } = fixture();
  const reference = { refId: 'session-event:answer', revision: '1', byteLength: '6' };
  await controller.acceptWithBackpressure(entry('snapshot', { page: page([block('', { inlineContent: null, sourceRef: reference })], '1') }));
  const content = (startOffset, endOffset, text, hasMore) => entry('content', { range: {
    schema: 'transcript.content.range.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation',
    ...reference, startOffset, endOffset, content: text, hasMore,
  } });
  await controller.acceptWithBackpressure(content('0', '3', 'abc', true));
  assert.equal(store.getPresentationContentSnapshot(reference).content, 'abc');
  await assert.rejects(controller.acceptWithBackpressure(entry('checkpoint', checkpoint('1'), 'too-early')), /content/);
  assert.equal(controller.lastCursor, null);
});

test('clean EOF reconnects from the applied cursor and does not mark a running task failed', async () => {
  const { controller } = fixture();
  const abort = new AbortController();
  const paths = [], cursors = [], delays = [];
  await streamWorkspacePresentation({ ...identity, controller, signal: abort.signal, onConnection() {},
    request: async (path, options) => {
      paths.push(path); cursors.push(options.headers?.['Last-Event-ID']);
      if (paths.length === 1) return new Response(wire([entry('snapshot', { page: page() }), entry('checkpoint', checkpoint(), 'applied:0')]), { headers: { 'content-type': 'text/event-stream' } });
      abort.abort();
      throw new DOMException('Aborted', 'AbortError');
    }, wait: async ms => { delays.push(ms); },
  }).catch(error => { assert.equal(error.name, 'AbortError'); });
  assert.equal(paths.length, 2);
  assert.equal(paths[0], '/api/workspaces/workspace/presentation/events?sessionId=session');
  assert.deepEqual(cursors, [undefined, 'applied:0']);
  assert.equal(delays.length, 1);
});

for (const stage of ['headers', 'body']) test(`${stage} silence has a deadline and releases the attempt before reconnect`, async () => {
  const { controller } = fixture();
  const abort = new AbortController();
  let requests = 0, firstSignal, cancelled = false;
  const promise = streamWorkspacePresentation({ ...identity, controller, signal: abort.signal, onConnection() {}, headersTimeoutMs: 5, silenceTimeoutMs: 5,
    request: async (_path, options) => {
      requests++;
      if (requests > 1) { abort.abort(); throw new DOMException('Aborted', 'AbortError'); }
      firstSignal = options.signal;
      if (stage === 'headers') return new Promise(() => {});
      return new Response(new ReadableStream({ cancel() { cancelled = true; } }), { headers: { 'content-type': 'text/event-stream' } });
    }, wait: async () => {},
  });
  await assert.rejects(promise, { name: 'AbortError' });
  assert.equal(firstSignal.aborted, true);
  assert.equal(requests, 2);
  if (stage === 'body') assert.equal(cancelled, true);
});

test('authorization rejection is permanent and never reconnects', async () => {
  const { controller } = fixture();
  let requests = 0;
  await assert.rejects(streamWorkspacePresentation({ ...identity, controller, signal: new AbortController().signal, onConnection() {},
    request: async () => { requests++; throw new ApiError('forbidden', 403); }, wait: async () => { throw new Error('must not retry'); },
  }), /forbidden/);
  assert.equal(requests, 1);
});


test('disconnect after applying a patch but before its checkpoint can replay safely from the previous cursor', async () => {
  const { controller, store } = fixture();
  await controller.acceptWithBackpressure(entry('snapshot', { page: page() }));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint(), 'applied:0'));
  await controller.acceptWithBackpressure(entry('patches', { page: patches([block()]) }));
  assert.equal(controller.lastCursor, 'applied:0');
  await controller.acceptWithBackpressure(entry('patches', { page: patches([block()]) }));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('1'), 'applied:1'));
  assert.equal(store.getBlockSnapshot('answer').body.content.inlineContent, 'Committed answer');
  assert.equal(controller.lastCursor, 'applied:1');
});

test('restoring loaded older history does not wait for bytes outside the pushed snapshot tail', async () => {
  const store = createTranscriptViewStore();
  const oldReference = { refId: 'session-event:historical', revision: '1', byteLength: '70000' };
  const old = { ...block('', { inlineContent: null, sourceRef: oldReference }), blockId: 'historical', orderKey: { sourceSequence: '1', ordinal: 0 } };
  const controller = new WorkspacePresentationController({ ...identity, store,
    applySnapshot: fresh => store.openTail({ ...fresh, blocks: [old, ...fresh.blocks] }),
  });
  await controller.acceptWithBackpressure(entry('snapshot', { page: page([{ ...block('Latest'), orderKey: { sourceSequence: '2', ordinal: 0 } }], '2') }));
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint('2'), 'applied:2'));
  assert.equal(store.getPresentationContentSnapshot(oldReference), null, 'older history retains its ordinary demand reader');
  assert.equal(controller.lastCursor, 'applied:2');
});

test('normal referenced answer retains live content through a terminal notice until its bytes arrive', async () => {
  const { store, controller } = fixture();
  const reference = { refId: 'session-event:answer', revision: '1', byteLength: '3' };
  await controller.acceptWithBackpressure(entry('snapshot', { page: page() }));
  await controller.acceptWithBackpressure(entry('live', live('abc')));
  const notice = { blockId: 'terminal', blockRevision: '1', orderKey: { sourceSequence: '1', ordinal: 1 },
    body: { kind: 'notice', noticeType: 'run_boundary', status: 'completed', content: { inlineContent: 'Done', sourceRef: null } } };
  await controller.acceptWithBackpressure(entry('patches', { page: patches([block('', { inlineContent: null, sourceRef: reference }), notice]) }));
  assert.equal(store.getLiveSnapshot().text, 'abc');
  await controller.acceptWithBackpressure(entry('content', { range: { schema: 'transcript.content.range.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation', ...reference, startOffset: '0', endOffset: '3', content: 'abc', hasMore: false } }));
  assert.equal(store.getLiveSnapshot(), null);
  assert.equal(store.getPresentationContentSnapshot(reference).content, 'abc');
});


test('immutable UTF-8 content replays idempotently and conflicting bytes fail without acknowledgment', async () => {
  const { store, controller } = fixture();
  const reference = { refId: 'session-event:unicode', revision: '1', byteLength: '6' };
  await controller.acceptWithBackpressure(entry('snapshot', { page: page([block('', { inlineContent: null, sourceRef: reference })], '1') }));
  const range = { schema: 'transcript.content.range.v1', sessionId: 'session', projectionVersion: 'transcript.projection.v1', projectionGeneration: 'generation', ...reference,
    startOffset: '0', endOffset: '6', content: '你好', hasMore: false };
  await controller.acceptWithBackpressure(entry('content', { range }));
  await controller.acceptWithBackpressure(entry('content', { range }));
  assert.equal(store.getPresentationContentSnapshot(reference).content, '你好');
  await assert.rejects(controller.acceptWithBackpressure(entry('content', { range: { ...range, content: '再见' } })), /conflicting/);
  assert.equal(controller.lastCursor, null);
});

test('repeated clean EOF without an applied checkpoint exhausts bounded retry instead of spinning forever', async () => {
  const { controller } = fixture();
  let requests = 0;
  const delays = [];
  await assert.rejects(streamWorkspacePresentation({ ...identity, controller, signal: new AbortController().signal, onConnection() {}, retryLimit: 2, random: () => 0.5,
    request: async () => { requests++; return new Response('', { headers: { 'content-type': 'text/event-stream' } }); },
    wait: async ms => { delays.push(ms); },
  }), /repeatedly ended/);
  assert.equal(requests, 3);
  assert.deepEqual(delays, [500, 1000]);
});

test('online recovery interrupts backoff and resumes the same applied view', async () => {
  const { controller } = fixture();
  controller.lastCursor = 'retained:cursor';
  const abort = new AbortController();
  const cursors = [];
  let wake, unsubscribed = false;
  await assert.rejects(streamWorkspacePresentation({ ...identity, controller, signal: abort.signal, onConnection() {},
    subscribeWake: callback => { wake = callback; return () => { unsubscribed = true; }; },
    request: async (_path, options) => {
      cursors.push(options.headers['Last-Event-ID']);
      if (cursors.length > 1) { abort.abort(); throw new DOMException('Aborted', 'AbortError'); }
      throw new TypeError('connection lost');
    },
    wait: (_ms, signal) => new Promise((resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true });
      wake(true);
    }),
  }), { name: 'AbortError' });
  assert.deepEqual(cursors, ['retained:cursor', 'retained:cursor']);
  assert.equal(unsubscribed, true);
});

test('comment heartbeats keep a silent model connected without inventing task progress or advancing a cursor', async () => {
  const { controller, checkpoints } = fixture();
  const abort = new AbortController();
  let requests = 0, stream;
  const encoding = new TextEncoder();
  const pending = streamWorkspacePresentation({ ...identity, controller, signal: abort.signal, onConnection() {}, silenceTimeoutMs: 80,
    request: async () => { requests++; return new Response(new ReadableStream({ start(value) { stream = value; } }), { headers: { 'content-type': 'text/event-stream' } }); },
  });
  for (let index = 0; index < 6; index++) {
    await new Promise(resolve => setTimeout(resolve, 20));
    stream.enqueue(encoding.encode(': heartbeat\n\n'));
  }
  abort.abort();
  await assert.rejects(pending, { name: 'AbortError' });
  assert.equal(requests, 1);
  assert.equal(controller.lastCursor, null);
  assert.equal(checkpoints.length, 0);
});


const navigationRow = id => ({ id, workspaceId: 'workspace', projectId: null, currentEnvironmentId: null,
  executionMode: 'local', title: id, origin: 'user',  status: 'active', deletedAt: null,
  isPinned: false, isUnread: false, hasActiveAgentRun: false, updatedAt: '2026-10-23T10:00:00Z',
  latestAttentionSequence: '0', readThroughSequence: '0', attentionRevision: '0', isManuallyUnread: false });

test('navigation chunks publish one complete snapshot without truncating the existing session list', async () => {
  const published = [];
  const { controller } = fixture({ onNavigation: rows => published.push(rows) });
  await controller.acceptWithBackpressure(entry('navigation', { snapshotId: 'n1', offset: 0, hasMore: true, sessions: [navigationRow('one')] }));
  assert.equal(published.length, 0);
  await controller.acceptWithBackpressure(entry('navigation', { snapshotId: 'n1', offset: 1, hasMore: false, sessions: [navigationRow('two')] }));
  assert.deepEqual(published[0].map(row => row.id), ['one', 'two']);
  await controller.acceptWithBackpressure(entry('navigation', { snapshotId: 'partial', offset: 0, hasMore: true, sessions: [navigationRow('old')] }));
  await controller.acceptWithBackpressure(entry('navigation', { snapshotId: 'reconnected', offset: 0, hasMore: false, sessions: [navigationRow('fresh')] }));
  assert.deepEqual(published[1].map(row => row.id), ['fresh']);
});

test('an incomplete navigation snapshot cannot be acknowledged and unknown hosted run states are rejected', async () => {
  const { controller } = fixture();
  await controller.acceptWithBackpressure(entry('navigation', { snapshotId: 'n1', offset: 0, hasMore: true, sessions: [navigationRow('one')] }));
  await assert.rejects(controller.acceptWithBackpressure(entry('checkpoint', checkpoint(), 'too-soon')), /navigation/);
  assert.equal(controller.lastCursor, null);
  assert.throws(() => readPresentationSseBlock(wire([entry('checkpoint', checkpoint('0', 'generation', 'interrupted'))]), identity));
  assert.doesNotThrow(() => readPresentationSseBlock(wire([entry('checkpoint', checkpoint('0', 'generation', 'cancelled'))]), identity));
});

test('bounded tool details apply before their delivery checkpoint and reject protocol extensions', async () => {
  const operations = [];
  const { controller } = fixture({ onOperation: detail => operations.push(detail) });
  const detail = { kind: 'call', callId: 'call', toolName: 'exec_command', normalizedInput: { command: 'pwd' },
    resultState: null, operations: [], previewTruncated: false, sourceEventId: 'event:call' };
  await controller.acceptWithBackpressure(entry('operation', { detail }));
  assert.deepEqual(operations, [detail]);
  assert.throws(() => readPresentationSseBlock(wire([entry('operation', { detail: { ...detail, modelContent: 'must not travel here' } })]), identity));
  assert.throws(() => readPresentationSseBlock(wire([entry('operation', { detail: { ...detail, normalizedInput: { command: 'x'.repeat(512 * 1024) } } })]), identity));
});


test('the API emitted public presentation fixtures are accepted without a second hand-maintained schema', async () => {
  const fixture = JSON.parse(readFileSync(new URL('../../../../../tests/fixtures/workspace-presentation.json', import.meta.url), 'utf8'));
  assert.equal(fixture.schema, 'workspace.presentation.fixtures.v1');
  for (const item of fixture.frames) {
    const cursor = item.kind === 'checkpoint' ? fixture.initialCursor : null;
    assert.deepEqual(readPresentationSseBlock(wire([{ cursor, item }]), fixture.scope), { cursor, item });
  }
  const store = createTranscriptViewStore();
  const controller = new WorkspacePresentationController({ ...fixture.scope, store });
  for (let index = 0; index < fixture.initialFrames.length; index++) {
    const item = fixture.initialFrames[index];
    const cursor = index === fixture.initialFrames.length - 1 ? fixture.initialCursor : null;
    await controller.acceptWithBackpressure(readPresentationSseBlock(wire([{ cursor, item }]), fixture.scope));
  }
  assert.equal(controller.lastCursor, fixture.initialCursor);
  assert.equal(store.getBlockSnapshot('message').body.content.inlineContent, 'Ready');
});

test('stable navigation-only connections replenish consecutive retries after sustained liveness', async () => {
  const store = createTranscriptViewStore();
  const controller = new WorkspacePresentationController({ ...identity, sessionId: null, store });
  const abort = new AbortController();
  const delays = [];
  let requests = 0, now = 0;
  await assert.rejects(streamWorkspacePresentation({ ...identity, sessionId: null, controller, signal: abort.signal, now: () => now, random: () => 0.5,
    onConnection() {}, retryLimit: 1,
    request: async () => {
      if (++requests === 4) { abort.abort(); throw new DOMException('Aborted', 'AbortError'); }
      const item = { ...envelope('navigation', { snapshotId: 'navigation', offset: 0, hasMore: false, sessions: [] }), sessionId: null };
      return new Response(new ReadableStream({ start(writer) { setImmediate(() => {
        now += 30_001; writer.enqueue(new TextEncoder().encode(wire([{ cursor: null, item }]))); writer.close();
      }); } }), { headers: { 'content-type': 'text/event-stream' } });
    }, wait: async delay => { delays.push(delay); now += delay; },
  }), { name: 'AbortError' });
  assert.equal(requests, 4);
  assert.deepEqual(delays, [500, 500, 500]);
});

test('visibility wake reconnects only a stale connection and fresh heartbeat bytes preserve the current stream', async context => {
  const { controller } = fixture();
  controller.lastCursor = 'retained:cursor';
  const abort = new AbortController();
  const cursors = [];
  let now = 0, wake, writer;
  context.mock.method(Date, 'now', () => now);
  const reading = streamWorkspacePresentation({ ...identity, controller, signal: abort.signal, onConnection() {},
    subscribeWake: callback => { wake = callback; return () => {}; },
    request: async (_path, options) => {
      cursors.push(options.headers['Last-Event-ID']);
      return new Response(new ReadableStream({ start(value) { writer = value; } }), { headers: { 'content-type': 'text/event-stream' } });
    }, wait: async () => {},
  });
  const tick = () => new Promise(resolve => setImmediate(resolve));
  await tick();
  wake(false); await tick();
  assert.equal(cursors.length, 1, 'visible focus alone does not reconnect a fresh connection');
  now = 12000;
  writer.enqueue(new TextEncoder().encode(': heartbeat\n\n'));
  await tick();
  now = 15000;
  wake(false); await tick();
  assert.equal(cursors.length, 1, 'a recent heartbeat keeps the connection fresh without task progress');
  now = 22001;
  wake(false); await tick();
  assert.deepEqual(cursors, ['retained:cursor', 'retained:cursor']);
  abort.abort();
  await assert.rejects(reading, { name: 'AbortError' });
});

test('browser online and visibility listeners are removed when their subscription is cancelled', async context => {
  class Surface extends EventTarget {
    registered = new Map();
    addEventListener(type, callback, options) { super.addEventListener(type, callback, options); this.registered.set(type, callback); }
    removeEventListener(type, callback, options) { super.removeEventListener(type, callback, options); this.registered.delete(type); }
  }
  const previousWindow = globalThis.window, previousDocument = globalThis.document;
  const windowSurface = new Surface(), documentSurface = Object.assign(new Surface(), { visibilityState: 'visible' });
  globalThis.window = windowSurface; globalThis.document = documentSurface;
  context.after(() => { globalThis.window = previousWindow; globalThis.document = previousDocument; });
  const { controller } = fixture();
  const abort = new AbortController();
  let requests = 0;
  const reading = streamWorkspacePresentation({ ...identity, controller, signal: abort.signal, onConnection() {},
    request: async () => { requests++; return new Response(new ReadableStream({}), { headers: { 'content-type': 'text/event-stream' } }); },
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(windowSurface.registered.has('online'), true);
  assert.equal(documentSurface.registered.has('visibilitychange'), true);
  abort.abort();
  await assert.rejects(reading, { name: 'AbortError' });
  assert.equal(windowSurface.registered.size, 0);
  assert.equal(documentSurface.registered.size, 0);
  windowSurface.dispatchEvent(new Event('online'));
  documentSurface.dispatchEvent(new Event('visibilitychange'));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests, 1, 'a disposed subscription cannot wake itself again');
});

test('invalid derived notification state fails at the actual SSE boundary before navigation is published', async () => {
  const published = [];
  const { controller } = fixture({ onNavigation: rows => published.push(rows) });
  const malformed = entry('navigation', { snapshotId: 'bad-attention', offset: 0, hasMore: false,
    sessions: [{ ...navigationRow('unread'), latestAttentionSequence: '5', readThroughSequence: '0', isUnread: false }] });
  assert.throws(() => readPresentationSseBlock(wire([malformed]), identity), /attention|navigation/);
  await assert.rejects(controller.acceptWithBackpressure(malformed), /attention|navigation/);
  assert.equal(published.length, 0);
  assert.equal(controller.lastCursor, null);
});


test('workspace navigation retains distinct Sessions without weakening workspace identity', () => {
  const value = entry('navigation', { snapshotId: 'workspace-sessions', offset: 0, hasMore: false,
    sessions: [navigationRow('current'), navigationRow('retained-history')] });
  const parsed = readPresentationSseBlock(wire([value]), identity);
  assert.deepEqual(parsed.item.sessions.map(session => session.id), ['current', 'retained-history']);
  assert.throws(() => readPresentationSseBlock(wire([{ ...value, item: { ...value.item, workspaceId: 'different-subscription' } }]), identity));
  assert.throws(() => readPresentationSseBlock(wire([entry('navigation', { snapshotId: 'foreign', offset: 0, hasMore: false,
    sessions: [{ ...navigationRow('foreign-history'), workspaceId: 'foreign' }] })]), identity));
});


test('activity frames deliver bound status without advancing applied water or checkpoint cursor', async () => {
  const activities = [];
  const { store, controller } = fixture({ onActivity: activity => activities.push(activity) });
  await controller.acceptWithBackpressure(entry('checkpoint', checkpoint(), 'applied:0'));
  for (const activity of ['thinking', 'working', 'waitingInput', 'retrying', 'preserving', null]) {
    const frame = entry('activity', { agentRunId: 'run', sourceHighWater: '17', activity });
    await controller.acceptWithBackpressure(readPresentationSseBlock(wire([frame]), identity));
    assert.deepEqual(activities.at(-1), frame.item);
    assert.equal(controller.lastCursor, 'applied:0');
    assert.equal(store.getListSnapshot().appliedSourceHighWater, '0');
  }
  assert.equal(activities.length, 6);
});

test('activity rejects invalid phases, fields, water, run and scope bindings and any cursor', async () => {
  const valid = { agentRunId: 'run', sourceHighWater: '17', activity: 'working' };
  const activities = [];
  const { controller } = fixture({ onActivity: activity => activities.push(activity) });
  const invalid = [
    { activity: 'executing' }, { activity: ['working'] }, { unexpected: true },
    { sourceHighWater: 17 }, { sourceHighWater: '01' }, { sourceHighWater: '-1' },
    { sourceHighWater: '18446744073709551616' }, { agentRunId: '' },
    { sessionId: 'other' }, { workspaceId: 'other' },
  ].map(changes => entry('activity', { ...valid, ...changes }));
  const missing = entry('activity', valid);
  delete missing.item.activity;
  invalid.push(missing, entry('activity', valid, 'must-not-ack'));
  for (const frame of invalid) {
    assert.throws(() => readPresentationSseBlock(wire([frame]), identity));
    await assert.rejects(controller.acceptWithBackpressure(frame));
  }
  assert.deepEqual(activities, []);
  assert.equal(controller.lastCursor, null);
});

test('disposed or superseded presentation subscriptions cannot apply activity', async () => {
  for (const stop of ['dispose', 'scope']) {
    let current = true;
    const activities = [];
    const { controller } = fixture({ isCurrent: () => current, onActivity: activity => activities.push(activity) });
    if (stop === 'dispose') controller.dispose();
    else current = false;
    await controller.acceptWithBackpressure(entry('activity', { agentRunId: 'run', sourceHighWater: '17', activity: 'thinking' }));
    assert.deepEqual(activities, []);
    assert.equal(controller.lastCursor, null);
  }
});


test('pending questions restore and clear from authoritative delivery without advancing a cursor', async () => {
  const received = [];
  const { controller } = fixture({ onQuestion: frame => received.push(frame) });
  const question = { questionId: 'question', continuationId: 'continuation', turnId: 'turn', question: 'Choose a delivery format', options: ['Summary', 'Task list'] };
  const frame = entry('question', { agentRunId: 'run', sourceHighWater: '17', question });
  await controller.acceptWithBackpressure(readPresentationSseBlock(wire([frame]), identity));
  assert.deepEqual(received.at(-1), frame.item);
  await controller.acceptWithBackpressure(entry('question', { agentRunId: 'run', sourceHighWater: '18', question: null }));
  assert.equal(received.at(-1).question, null);
  assert.equal(controller.lastCursor, null);
  const invalid = [
    { question: { ...question, unexpected: true } }, { question: { ...question, continuationId: '' } },
    { question: { ...question, question: '' } }, { question: { ...question, options: [1] } },
    { question: { ...question, options: [''] } }, { sourceHighWater: '01' }, { sessionId: 'other' }, { agentRunId: '' },
  ].map(changes => entry('question', { ...frame.item, ...changes }));
  invalid.push({ ...frame, cursor: 'must-not-ack' });
  for (const value of invalid) {
    assert.throws(() => readPresentationSseBlock(wire([value]), identity));
    await assert.rejects(controller.acceptWithBackpressure(value));
  }
  controller.dispose();
  await controller.acceptWithBackpressure(frame);
  assert.equal(received.length, 2);
});
