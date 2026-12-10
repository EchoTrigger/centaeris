// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ContextUsagePicker } from "../../src/components/ContextUsagePicker";
import { apiJson } from "../../src/api";

vi.mock("../../src/i18n", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock("../../src/api", () => ({ apiJson: vi.fn() }));
const request = vi.mocked(apiJson);
const response = (sessionId = "session", usedTokens = 1) => ({
  schema: "session.context_usage.v1", sessionId,
  contextUsage: { usedTokens, maxContextTokens: 100, usedPercentage: usedTokens },
});
beforeEach(() => {
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  request.mockResolvedValue(response());
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); request.mockReset(); vi.useRealTimers(); });

test("an active Run does not repeatedly read unchanged context usage while idle", async () => {
  vi.useFakeTimers();
  await act(async () => { render(<ContextUsagePicker sessionId="session" isRunning contextRevision="7" />); });
  expect(screen.getByText("1 / 100 (1%)")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(request).toHaveBeenCalledTimes(1);
});

test("context revisions coalesce behind one in-flight read and repeated revisions do not reread", async () => {
  let finish!: (value: unknown) => void;
  request.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; })).mockResolvedValue(response("session", 2));
  const view = render(<ContextUsagePicker sessionId="session" isRunning contextRevision="7" />);
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  view.rerender(<ContextUsagePicker sessionId="session" isRunning contextRevision="8" />);
  view.rerender(<ContextUsagePicker sessionId="session" isRunning contextRevision="9" />);
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => { finish(response()); });
  await screen.findByText("2 / 100 (2%)");
  expect(request).toHaveBeenCalledTimes(2);
  view.rerender(<ContextUsagePicker sessionId="session" isRunning contextRevision="9" />);
  expect(request).toHaveBeenCalledTimes(2);
});

test("a hidden tab defers context reads and performs one calibration on becoming visible", async () => {
  vi.useFakeTimers();
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  const view = render(<ContextUsagePicker sessionId="session" isRunning contextRevision="7" />);
  expect(request).not.toHaveBeenCalled();
  view.rerender(<ContextUsagePicker sessionId="session" isRunning contextRevision="8" />);
  view.rerender(<ContextUsagePicker sessionId="session" isRunning contextRevision="9" />);
  expect(request).not.toHaveBeenCalled();
  visibility.mockReturnValue("visible");
  await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
  expect(screen.getByText("1 / 100 (1%)")).toBeTruthy();
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(request).toHaveBeenCalledTimes(1);
});

test("switching sessions cancels the old read and never installs an old response", async () => {
  let finish!: (value: unknown) => void;
  let oldSignal: AbortSignal | undefined;
  request.mockImplementationOnce((_path, options) => {
    oldSignal = options?.signal ?? undefined;
    return new Promise(resolve => { finish = resolve; });
  }).mockResolvedValue(response("other", 2));
  const view = render(<ContextUsagePicker sessionId="session" isRunning contextRevision="7" />);
  await waitFor(() => expect(oldSignal?.aborted).toBe(false));
  view.rerender(<ContextUsagePicker sessionId="other" isRunning contextRevision="1" />);
  await screen.findByText("2 / 100 (2%)");
  expect(oldSignal?.aborted).toBe(true);
  await act(async () => { finish(response("session", 99)); });
  expect(screen.getByText("2 / 100 (2%)")).toBeTruthy();
  expect(screen.queryByText("99 / 100 (99%)")).toBeNull();
});

test("a failed context read stays bounded until a new authoritative revision or visibility calibration", async () => {
  vi.useFakeTimers();
  request.mockRejectedValueOnce(new Error("offline"));
  const view = render(<ContextUsagePicker sessionId="session" isRunning contextRevision="7" />);
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => { view.rerender(<ContextUsagePicker sessionId="session" isRunning contextRevision="8" />); });
  expect(screen.getByText("1 / 100 (1%)")).toBeTruthy();
  expect(request).toHaveBeenCalledTimes(2);
});
