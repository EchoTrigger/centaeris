// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ContextUsage, SessionInfo } from "../../src/components/SessionInfo";
import { apiJson } from "../../src/api";

vi.mock("../../src/i18n", () => ({ useTranslation: () => ({
  t: (key: string, data?: { percent: number }) => data ? String(data.percent) + "% used" : key,
}) }));
vi.mock("../../src/api", () => ({ apiJson: vi.fn() }));
const request = vi.mocked(apiJson);
const response = (sessionId = "session", usedTokens = 1) => ({
  schema: "session.context_usage.v1", sessionId,
  contextUsage: { usedTokens, maxContextTokens: 100, breakdown: null },
});
beforeEach(() => {
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  request.mockResolvedValue(response());
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); request.mockReset(); vi.useRealTimers(); });

const output = (id: string) => ({
  artifactRef: "artifact:" + id, filename: id + ".txt", downloadUrl: "/api/artifacts/" + id + "/download",
  publishedAt: "2026-11-07T00:30:00.583921+00:00",
});

test("output pagination retries in place and opens the selected artifact without losing the expanded list", async () => {
  const open = vi.fn();
  request.mockResolvedValueOnce(response())
    .mockResolvedValueOnce({ sessionId: "session", outputs: ["a","b","c","d","e"].map(output), nextCursor: "page:2" })
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce({ sessionId: "session", outputs: [output("f")], nextCursor: null });
  const props = { id: "info", sessionId: "session", activeRunId: null, contextRevision: "1", onShowArtifact: open };
  const view = render(<SessionInfo {...props} floating={false} />);
  fireEvent.click(await screen.findByText("sessionInfo.more"));
  fireEvent.click(await screen.findByText("agentChat.retry"));
  const published = new Date(output("f").publishedAt);
  const localTime = published.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  const file = await screen.findByRole("button", { name: "f.txt", description: localTime });
  expect(file.querySelector("time")?.title).toBe(published.toLocaleString());
  fireEvent.click(file);
  expect(open).toHaveBeenCalledWith(output("f"), { elementId: expect.any(String) });
  expect(request.mock.calls[3][0]).toBe("/api/sessions/session/outputs?cursor=page%3A2");
  view.rerender(<SessionInfo {...props} floating />);
  expect(screen.getAllByText(/\.txt$/)).toHaveLength(6);
  expect(screen.queryByText("sessionInfo.more")).toBeNull();
  expect(request).toHaveBeenCalledTimes(4);
});

test.each([undefined, "2026-11-07", "not a time"])("outputs reject missing or invalid publication times (%s)", async publishedAt => {
  request.mockResolvedValueOnce(response())
    .mockResolvedValueOnce({ sessionId: "session", outputs: [{ ...output("bad"), publishedAt }], nextCursor: null });
  render(<SessionInfo id="info" sessionId="session" activeRunId={null} floating={false} contextRevision="1" onShowArtifact={vi.fn()} />);
  await screen.findByRole("alert");
  expect(screen.queryByText("bad.txt")).toBeNull();
});

test("the meter uses native input while estimates retain their own values and disappear on revocation", async () => {
  const breakdown = {
    messageTokens: 21, systemToolTokens: 14, systemPromptTokens: 0, mcpToolTokens: 9,
    mcpTools: [{ name: "lookup", providerId: "docs", tokens: 9 }],
  };
  request.mockResolvedValueOnce({ ...response(), contextUsage: { ...response("session", 12).contextUsage, breakdown } })
    .mockRejectedValueOnce(new Error("session_not_found"));
  const view = render(<ContextUsage sessionId="session" contextRevision="1" />);
  const meter = await screen.findByRole("meter", { name: "sessionInfo.context" });
  expect(meter.getAttribute("aria-valuenow")).toBe("12");
  expect(meter.getAttribute("aria-valuemax")).toBe("100");
  expect(screen.getByText("12% used")).toBeTruthy();
  expect(screen.getByText("≈21")).toBeTruthy();
  expect(screen.getByText("≈14.0%")).toBeTruthy();
  expect(screen.getByText("context.Messages")).toBeTruthy();
  expect(screen.queryByText("context.System prompt")).toBeNull();
  expect(screen.queryByText(/Free space|buffer|refresh|updated|compacting/i)).toBeNull();
  fireEvent.click(screen.getByText("context.MCP tools", { selector: "summary" }));
  expect(screen.getByText("lookup")).toBeTruthy();
  expect(screen.getAllByText("≈9")).toHaveLength(2);
  view.rerender(<ContextUsage sessionId="session" contextRevision="2" />);
  await screen.findByRole("alert");
  expect(screen.queryByRole("meter")).toBeNull();
  expect(screen.queryByText("lookup")).toBeNull();
  expect(screen.queryByText("12 / 100")).toBeNull();
});

test("no delivery, missing input and a historical window stay distinct from zero", async () => {
  request.mockResolvedValueOnce({ ...response(), contextUsage: null })
    .mockResolvedValueOnce({ ...response(), contextUsage: { ...response().contextUsage, usedTokens: null } })
    .mockResolvedValueOnce({ ...response(), contextUsage: { ...response().contextUsage, maxContextTokens: null } })
    .mockResolvedValueOnce(response("session", 0));
  const view = render(<ContextUsage sessionId="session" contextRevision="1" />);
  await screen.findByText("contextUsagePicker.waitingForTheFirstRequest");
  view.rerender(<ContextUsage sessionId="session" contextRevision="2" />);
  await screen.findByText("— / 100");
  expect(screen.queryByRole("meter")).toBeNull();
  view.rerender(<ContextUsage sessionId="session" contextRevision="3" />);
  await screen.findByText("1 / —");
  expect(screen.queryByRole("meter")).toBeNull();
  view.rerender(<ContextUsage sessionId="session" contextRevision="4" />);
  await screen.findByText("0 / 100");
  expect(screen.getByRole("meter").getAttribute("aria-valuenow")).toBe("0");
});

test("output refresh rejects mismatched sessions and invalid file URLs", async () => {
  request.mockResolvedValueOnce(response())
    .mockResolvedValueOnce({ sessionId: "other", outputs: [output("private")], nextCursor: null })
    .mockResolvedValueOnce({ sessionId: "session", outputs: [{ ...output("bad"), downloadUrl: "/wrong" }], nextCursor: null })
    .mockResolvedValueOnce({ sessionId: "session", outputs: [output("published")], nextCursor: null });
  const props = { id: "info", sessionId: "session", floating: false, contextRevision: "2", onShowArtifact: vi.fn() };
  const view = render(<SessionInfo {...props} activeRunId="run" />);
  const retry = await screen.findByText("agentChat.retry");
  await act(async () => { fireEvent.click(retry); });
  expect(screen.queryByText(/\.txt$/)).toBeNull();
  expect(screen.getByRole("alert")).toBeTruthy();
  view.rerender(<SessionInfo {...props} activeRunId={null} />);
  expect(await screen.findByText("published.txt")).toBeTruthy();
});

test.each([
  [0, "0%"], [49, "0%"], [99, "0%"], [100, "1%"], [156, "2%"],
] as const)("context usage displays %i of 10K as %s without changing the token count", async (tokens, expected) => {
  const sample = response("session", tokens);
  sample.contextUsage.maxContextTokens = 10000;
  request.mockResolvedValueOnce(sample);
  render(<ContextUsage sessionId="session" contextRevision="1" />);
  await screen.findByText(expected + " used");
  expect(screen.getByText(tokens + " / 10K")).toBeTruthy();
});

test("an active Run does not repeatedly read unchanged context usage while idle", async () => {
  vi.useFakeTimers();
  await act(async () => { render(<ContextUsage sessionId="session" contextRevision="7" />); });
  expect(screen.getByText("1 / 100")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(request).toHaveBeenCalledTimes(1);
});

test("context revisions coalesce behind one in-flight read and repeated revisions do not reread", async () => {
  let finish!: (value: unknown) => void;
  request.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; })).mockResolvedValue(response("session", 2));
  const view = render(<ContextUsage sessionId="session" contextRevision="7" />);
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  view.rerender(<ContextUsage sessionId="session" contextRevision="8" />);
  view.rerender(<ContextUsage sessionId="session" contextRevision="9" />);
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => { finish(response()); });
  await screen.findByText("2 / 100");
  expect(request).toHaveBeenCalledTimes(2);
  view.rerender(<ContextUsage sessionId="session" contextRevision="9" />);
  expect(request).toHaveBeenCalledTimes(2);
});

test("a hidden tab defers context reads and performs one calibration on becoming visible", async () => {
  vi.useFakeTimers();
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  const view = render(<ContextUsage sessionId="session" contextRevision="7" />);
  expect(request).not.toHaveBeenCalled();
  view.rerender(<ContextUsage sessionId="session" contextRevision="8" />);
  view.rerender(<ContextUsage sessionId="session" contextRevision="9" />);
  expect(request).not.toHaveBeenCalled();
  visibility.mockReturnValue("visible");
  await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
  expect(screen.getByText("1 / 100")).toBeTruthy();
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
  const view = render(<ContextUsage sessionId="session" contextRevision="7" />);
  await waitFor(() => expect(oldSignal?.aborted).toBe(false));
  view.rerender(<ContextUsage sessionId="other" contextRevision="1" />);
  await screen.findByText("2 / 100");
  expect(oldSignal?.aborted).toBe(true);
  await act(async () => { finish(response("session", 99)); });
  expect(screen.getByText("2 / 100")).toBeTruthy();
  expect(screen.queryByText("99 / 100")).toBeNull();
});

test("a failed context read stays bounded until a new authoritative revision or visibility calibration", async () => {
  vi.useFakeTimers();
  request.mockRejectedValueOnce(new Error("offline"));
  const view = render(<ContextUsage sessionId="session" contextRevision="7" />);
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => { view.rerender(<ContextUsage sessionId="session" contextRevision="8" />); });
  expect(screen.getByText("1 / 100")).toBeTruthy();
  expect(request).toHaveBeenCalledTimes(2);
});
