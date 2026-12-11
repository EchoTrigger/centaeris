import assert from 'node:assert/strict';
import test from 'node:test';
import { ApiError, apiResponse, configureApi } from '../../src/api.ts';
import { streamWorkspacePresentation } from '../../src/chat/workspacePresentationTransport.ts';

const identity = { workspaceId: 'workspace', sessionId: null };
const watchdog = { timeout: 5_000 };
const tick = () => new Promise(resolve => setImmediate(resolve));
const navigation = snapshotId => `data: ${JSON.stringify({ schema: 'workspace.presentation.v1', ...identity, kind: 'navigation', snapshotId, offset: 0, hasMore: false, sessions: [] })}\n\n`;
const response = body => new Response(body, { headers: { 'content-type': 'text/event-stream' } });
const base = abort => ({
  ...identity,
  controller: { lastCursor: null, async acceptWithBackpressure() {} },
  signal: abort.signal,
  random: () => 0.5,
  wait: async () => {},
  subscribeWake: () => () => {},
});

test('a live subscription recovers from repeated network errors and EOF with capped jittered backoff', watchdog, async () => {
  for (const [random, expected] of [[0, [250, 500, 1000, 2000, 4000, 4000, 4000, 4000]], [1, [750, 1500, 3000, 6000, 8000, 8000, 8000, 8000]]]) {
    let now = 0, requests = 0;
    const delays = [], snapshots = [];
    const abort = new AbortController();
    await assert.rejects(streamWorkspacePresentation({ ...base(abort), now: () => now, random: () => random,
      controller: { lastCursor: null, async acceptWithBackpressure({ item }) {
        snapshots.push(item.snapshotId);
        if (item.snapshotId === 'recovered') abort.abort();
      } },
      request: async () => {
        requests++;
        if (requests > expected.length + 1) abort.abort();
        if (requests > expected.length) return response(navigation('recovered'));
        if (requests % 2 === 0) throw new TypeError('network interrupted');
        return response(navigation('same'));
      },
      wait: async delay => { delays.push(delay); now += delay; },
    }), { name: 'AbortError' });
    assert.equal(requests, 9);
    assert.deepEqual(delays, expected);
    assert.deepEqual(snapshots, ['same', 'same', 'same', 'same', 'recovered']);
  }
});

test('repeated online wakes can interrupt active attempts and client backoff', watchdog, async () => {
  let wake, requests = 0, interruptedWaits = 0;
  const abort = new AbortController();
  await assert.rejects(streamWorkspacePresentation({ ...base(abort), now: () => 0,
    subscribeWake: callback => { wake = callback; return () => {}; },
    request: async () => {
      if (++requests === 9) abort.abort();
      else setImmediate(wake, true);
      return response(new ReadableStream());
    },
    wait: (_delay, signal) => new Promise((_resolve, reject) => {
      interruptedWaits++;
      signal.addEventListener('abort', () => reject(signal.reason), { once: true });
      wake(true);
    }),
  }), { name: 'AbortError' });
  assert.equal(requests, 9);
  assert.equal(interruptedWaits, 8);
});

test('offline pages wait for an online signal instead of attempting requests', watchdog, async () => {
  let online = false, wake, requests = 0;
  const abort = new AbortController();
  const pending = streamWorkspacePresentation({ ...base(abort), isOnline: () => online,
    subscribeWake: callback => { wake = callback; return () => {}; },
    request: async () => { requests++; abort.abort(); return response(''); },
  });
  const rejected = assert.rejects(pending, { name: 'AbortError' });
  await tick();
  assert.equal(requests, 0);
  wake(false);
  await tick();
  assert.equal(requests, 0);
  online = true;
  wake(true);
  await rejected;
  assert.equal(requests, 1);
});

test('offline waits are cancellable without a surviving event listener', watchdog, async () => {
  let unsubscribed = 0;
  const abort = new AbortController();
  const pending = streamWorkspacePresentation({ ...base(abort), isOnline: () => false,
    subscribeWake: () => () => { unsubscribed++; }, request: async () => { throw new Error('offline request'); },
  });
  const rejected = assert.rejects(pending, { name: 'AbortError' });
  await tick();
  abort.abort();
  await rejected;
  assert.equal(unsubscribed, 1);
});

test('Retry-After above a minute survives online and visibility wakes', watchdog, async () => {
  let now = 0, wake;
  const requests = [], delays = [];
  const abort = new AbortController();
  await assert.rejects(streamWorkspacePresentation({ ...base(abort), now: () => now,
    subscribeWake: callback => { wake = callback; return () => {}; },
    request: async () => {
      requests.push(now);
      if (requests.length === 1) throw new ApiError('busy', 429, null, '90');
      abort.abort();
      return response('');
    },
    wait: (delay, signal) => {
      delays.push(delay);
      if (delays.length > 2) { now += delay; return Promise.resolve(); }
      return new Promise((_resolve, reject) => {
        signal.addEventListener('abort', () => reject(signal.reason), { once: true });
        now += 500;
        wake(delays.length === 1);
      });
    },
  }), { name: 'AbortError' });
  assert.deepEqual(requests, [0, 90_000]);
  assert.deepEqual(delays, [90_000, 89_500, 89_000]);
});

test('Retry-After HTTP dates beyond the maximum timer delay wait in chunks', watchdog, async () => {
  const epoch = Date.parse('2026-10-23T10:00:00Z');
  const cooldown = 30 * 24 * 60 * 60 * 1000;
  let now = epoch;
  const requests = [], delays = [];
  const abort = new AbortController();
  await assert.rejects(streamWorkspacePresentation({ ...base(abort), now: () => now,
    request: async () => {
      requests.push(now);
      if (requests.length === 1) return new Response(null, { status: 503, headers: { 'Retry-After': new Date(epoch + cooldown).toUTCString() } });
      abort.abort();
      return response('');
    },
    wait: async delay => { delays.push(delay); now += delay; },
  }), { name: 'AbortError' });
  assert.deepEqual(requests, [epoch, epoch + cooldown]);
  assert.deepEqual(delays, [2_147_483_647, cooldown - 2_147_483_647]);
});

test('aborting the scope cancels a server cooldown and removes its wake listeners', watchdog, async () => {
  let requests = 0, unsubscribed = 0, waiting;
  const started = new Promise(resolve => { waiting = resolve; });
  const abort = new AbortController();
  const pending = streamWorkspacePresentation({ ...base(abort),
    subscribeWake: () => () => { unsubscribed++; },
    request: async () => { requests++; throw new ApiError('busy', 503, null, '90'); },
    wait: (_delay, signal) => new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true });
      waiting();
    }),
  });
  await Promise.race([started, pending.catch(() => {})]);
  abort.abort();
  await assert.rejects(pending, { name: 'AbortError' });
  assert.equal(requests, 1);
  assert.equal(unsubscribed, 1);
});

test('terminal HTTP and protocol rejection do not reconnect', watchdog, async () => {
  for (const status of [400, 401, 403, 404]) {
    let requests = 0;
    await assert.rejects(streamWorkspacePresentation({ ...base(new AbortController()),
      request: async () => { requests++; throw new ApiError('permanent', status); },
      wait: async () => { assert.fail('terminal failures do not enter backoff'); },
    }), /permanent/);
    assert.equal(requests, 1);
  }
  let requests = 0;
  await assert.rejects(streamWorkspacePresentation({ ...base(new AbortController()),
    request: async () => { requests++; return new Response('proxy error'); },
  }), /not an event stream/);
  assert.equal(requests, 1);
});

test('the HTTP client retains Retry-After without changing the existing error payload', async context => {
  configureApi({ apiBaseUrl: 'https://synthetic.invalid' });
  const body = { error: 'rate_limited' };
  context.mock.method(globalThis, 'fetch', async () => new Response(JSON.stringify(body), { status: 429, headers: { 'Content-Type': 'application/json', 'Retry-After': '7' } }));
  await assert.rejects(apiResponse('/api/synthetic'), error => {
    assert.ok(error instanceof ApiError);
    assert.equal(error.message, 'rate_limited');
    assert.equal(error.status, 429);
    assert.deepEqual(error.payload, body);
    assert.equal(error.retryAfter, '7');
    return true;
  });
});
