import { ApiError, apiResponse } from '../api.ts';
import { abortableDelay } from './abortableDelay.ts';
import { PRESENTATION_MAX_FRAME_BYTES, PresentationProtocolError, readPresentationSseBlock, type PresentationEntry, type PresentationIdentity } from './workspacePresentationProtocol.ts';

type PresentationController = Readonly<{
  lastCursor: string | null;
  acceptWithBackpressure(entry: PresentationEntry): Promise<void>;
}>;
type Options = PresentationIdentity & Readonly<{
  controller: PresentationController;
  signal: AbortSignal;
  request?: typeof apiResponse;
  wait?: typeof abortableDelay;
  headersTimeoutMs?: number;
  silenceTimeoutMs?: number;
  now?: () => number;
  random?: () => number;
  isOnline?: () => boolean;
  subscribeWake?: (wake: (force?: boolean) => void) => () => void;
}>;
export class PresentationTimeoutError extends Error {}
function abortError() { return new DOMException('Aborted', 'AbortError'); }

async function bounded<T>(read: Promise<T>, milliseconds: number, signal: AbortSignal, expire: () => void): Promise<T> {
  if (signal.aborted) { void read.catch(() => {}); throw abortError(); }
  let timer: ReturnType<typeof setTimeout> | undefined;
  let onAbort: (() => void) | undefined;
  const timeout = new Promise<T>((_resolve, reject) => {
    timer = setTimeout(() => {
      // Reject before aborting so this attempt retains its actual failure cause.
      reject(new PresentationTimeoutError('presentation stream became inactive'));
      expire();
    }, milliseconds);
    onAbort = () => reject(abortError());
    signal.addEventListener('abort', onAbort, { once: true });
  });
  try { return await Promise.race([read, timeout]); }
  finally {
    clearTimeout(timer);
    if (onAbort) signal.removeEventListener('abort', onAbort);
  }
}

async function readPresentationStream(response: Response, identity: PresentationIdentity, controller: PresentationController,
  signal: AbortSignal, silenceTimeoutMs: number, expire: () => void, onActivity: () => void) {
  if (!response.headers.get('content-type')?.toLowerCase().startsWith('text/event-stream')) {
    throw new PresentationProtocolError('presentation response is not an event stream');
  }
  const reader = response.body?.getReader();
  if (!reader) throw new PresentationProtocolError('presentation stream body is unavailable');
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, { once: true });
  const decoder = new TextDecoder('utf-8', { fatal: true });
  const encoder = new TextEncoder();
  let buffer = '';
  try {
    while (!signal.aborted) {
      // Any received bytes, including comment heartbeats, prove connection
      // liveness. Business progress and durable acknowledgement remain separate.
      const { value, done } = await bounded(reader.read(), silenceTimeoutMs, signal, expire);
      if (signal.aborted) throw abortError();
      if (done) {
        // An incomplete frame is never delivered or acknowledged on EOF.
        break;
      }
      if (value.byteLength > 0) onActivity();
      buffer += decoder.decode(value, { stream: true });
      let boundary: RegExpExecArray | null;
      while ((boundary = /\r?\n\r?\n/.exec(buffer)) !== null) {
        const block = buffer.slice(0, boundary.index);
        buffer = buffer.slice(boundary.index + boundary[0].length);
        if (encoder.encode(block).byteLength > PRESENTATION_MAX_FRAME_BYTES) throw new PresentationProtocolError('presentation frame is too large');
        const entry = readPresentationSseBlock(block, identity);
        if (!entry) continue;
        await controller.acceptWithBackpressure(entry);
      }
      if (encoder.encode(buffer).byteLength > PRESENTATION_MAX_FRAME_BYTES) throw new PresentationProtocolError('presentation frame is too large');
    }
    if (signal.aborted) throw abortError();
  } finally {
    signal.removeEventListener('abort', cancel);
    // A broken underlying source must not hold up recovery while cancel settles.
    void reader.cancel().catch(() => {});
    try { reader.releaseLock(); } catch { /* cancellation can still own a pending read */ }
  }
}

function browserWake(wake: (force?: boolean) => void) {
  if (typeof window === 'undefined') return () => {};
  const online = () => wake(true);
  const visible = () => { if (document.visibilityState === 'visible') wake(); };
  window.addEventListener('online', online);
  document.addEventListener('visibilitychange', visible);
  return () => { window.removeEventListener('online', online); document.removeEventListener('visibilitychange', visible); };
}

const STABLE_CONNECTION_MS = 30_000;
const INITIAL_BACKOFF_MS = 500;
const MAX_CLIENT_BACKOFF_MS = 8_000;
const MAX_TIMER_DELAY_MS = 2_147_483_647;

function browserOnline() { return typeof navigator === 'undefined' || navigator.onLine !== false; }
function retryAfterDeadline(value: string | null, now: number) {
  if (!value) return 0;
  if (/^\d+$/.test(value.trim())) return now + Number(value) * 1000;
  const deadline = Date.parse(value);
  return Number.isFinite(deadline) ? deadline : 0;
}

export async function streamWorkspacePresentation({ workspaceId, sessionId, controller, signal,
  request = apiResponse, wait = abortableDelay, headersTimeoutMs = 15_000, silenceTimeoutMs = 30_000,
  subscribeWake = browserWake, now = Date.now, random = Math.random, isOnline = browserOnline }: Options) {
  if (![headersTimeoutMs, silenceTimeoutMs].every(value => Number.isFinite(value) && value > 0)) throw new Error('presentation deadlines must be positive');
  const identity = { workspaceId, sessionId };
  const query = new URLSearchParams();
  if (sessionId !== null) query.set('sessionId', sessionId);
  const path = `/api/workspaces/${encodeURIComponent(workspaceId)}/presentation/events${query.size ? `?${query}` : ""}`;
  let retryDelay = INITIAL_BACKOFF_MS, lastActivity = 0;
  let activeAttempt: AbortController | null = null;
  let backoff: AbortController | null = null;
  let resumeOffline: (() => void) | null = null;
  const unsubscribe = subscribeWake(force => {
    if (signal.aborted) return;
    resumeOffline?.();
    if (!force && activeAttempt && now() - lastActivity < Math.min(silenceTimeoutMs, 10_000)) return;
    activeAttempt?.abort();
    backoff?.abort();
  });
  const waitUntilOnline = async () => {
    while (!isOnline()) {
      if (signal.aborted) throw abortError();
      await new Promise<void>((resolve, reject) => {
        const cleanup = () => { resumeOffline = null; signal.removeEventListener('abort', cancel); };
        const cancel = () => { cleanup(); reject(abortError()); };
        resumeOffline = () => { cleanup(); resolve(); };
        signal.addEventListener('abort', cancel, { once: true });
      });
    }
  };
  try {
    while (!signal.aborted) {
      await waitUntilOnline();
      if (signal.aborted) throw abortError();
      const attempt = new AbortController();
      activeAttempt = attempt;
      lastActivity = now();
      const attemptSignal = AbortSignal.any([signal, attempt.signal]);
      let serverNotBefore = 0;
      try {
        const headers: Record<string, string> = { Accept: 'text/event-stream' };
        if (controller.lastCursor !== null) headers['Last-Event-ID'] = controller.lastCursor;
        const pending = request(path, { signal: attemptSignal, headers, timeoutMs: null }).then(response => {
          if (attemptSignal.aborted) { void response.body?.cancel().catch(() => {}); throw abortError(); }
          return response;
        });
        const response = await bounded(pending, headersTimeoutMs, attemptSignal, () => attempt.abort());
        if (!response.ok) throw new ApiError('presentation stream request failed', response.status, null, response.headers.get('Retry-After'));
        const connectedAt = now();
        await readPresentationStream(response, identity, controller, attemptSignal, silenceTimeoutMs, () => attempt.abort(), () => {
          lastActivity = now();
          if (lastActivity - connectedAt >= STABLE_CONNECTION_MS) retryDelay = INITIAL_BACKOFF_MS;
        });
        // Clean EOF also resumes the subscription from the applied cursor.
      } catch (error) {
        if (signal.aborted) throw abortError();
        if (error instanceof ApiError && [400, 401, 403, 404].includes(error.status)) throw error;
        if (error instanceof PresentationProtocolError) throw error;
        if (error instanceof ApiError) serverNotBefore = retryAfterDeadline(error.retryAfter, now());
      } finally { attempt.abort(); activeAttempt = null; }
      const jitter = 0.5 + Math.max(0, Math.min(1, random()));
      const clientDelay = Math.min(Math.round(retryDelay * jitter), MAX_CLIENT_BACKOFF_MS);
      retryDelay = Math.min(retryDelay * 2, MAX_CLIENT_BACKOFF_MS);
      let delay = Math.max(clientDelay, serverNotBefore - now());
      while (delay > 0) {
        backoff = new AbortController();
        try { await wait(Math.min(delay, MAX_TIMER_DELAY_MS), AbortSignal.any([signal, backoff.signal])); }
        catch (error) {
          if (signal.aborted || !backoff.signal.aborted) throw error;
        } finally { backoff = null; }
        // Wakes can skip client backoff. Keep waiting out the server cooldown
        // after every wake or timer chunk, even when it exceeds one timer's range.
        delay = Math.max(0, serverNotBefore - now());
      }
    }
    throw abortError();
  } finally { unsubscribe(); }
}
