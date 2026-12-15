// @vitest-environment jsdom
import { act, cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { configureApi } from "../../src/api";
import { changeLanguage } from "../../src/i18n";
import { TranscriptBlockList } from "../../src/chat/TranscriptBlockList";
import { createTranscriptViewStore } from "../../src/chat/transcriptViewStore";
import { validateOperation } from "../../src/chat/sessionEvents";
import type { TaskPlan } from "../../src/chat/taskPlan";

vi.mock("../../src/chat/MarkdownContent", () => ({ MarkdownContent: ({ text }: { text: string }) => <p>{text}</p> }));

beforeEach(async () => {
  configureApi({ apiBaseUrl: "https://example.test" });
  await changeLanguage("en");
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  vi.stubGlobal("fetch", async () => Response.json({ turns: [], bindings: [], sessionId: "session" }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const first = { plan: [{ step: "Inspect code", status: "in_progress" }, { step: "Run tests", status: "pending" }] } as const;
const next = { plan: [{ step: "Inspect code", status: "completed" }, { step: "Run tests", status: "in_progress" }] } as const;
const done = { plan: [{ step: "Inspect code", status: "completed" }, { step: "Run tests", status: "completed" }] } as const;

const identity = { sessionId: "session", projectionVersion: "transcript.projection.v1", projectionGeneration: "generation" };
const text = (sequence: number, value: string, kind = "userText") => ({
  blockId: "text" + sequence, blockRevision: "1", orderKey: { sourceSequence: String(sequence), ordinal: 0 },
  body: { ... (kind === "userText" ? { kind } : kind === "assistantText" ? { kind, status: "completed" }
    : { kind: "notice", noticeType: kind, status: "completed" }), content: { inlineContent: value, sourceRef: null } },
});
const update = (sequence: number, taskPlan?: TaskPlan, status = "completed") => ({
  blockId: "plan" + sequence, blockRevision: status === "running" ? "1" : "2", orderKey: { sourceSequence: String(sequence), ordinal: 0 },
  presentation: { agentRunId: "run", sourceType: status === "running" ? "tool_call" : "tool_result", durationMs: null,
    displayTarget: null, observedAtMs: Date.now(), operation: taskPlan ? { taskPlan } : null },
  body: { kind: "tool", callId: "call" + sequence, toolName: "update_plan", status, summary: "update_plan", summaryRef: null, outputRef: null },
});
const page = (blocks: unknown[], hasOlder = false) => ({
  schema: "transcript.page.v1", ...identity, sourceHighWater: "10", blocks, hasOlder, olderCursor: hasOlder ? "earlier" : null,
  resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "10" }],
});
function chat(blocks: unknown[], hasOlder = false) {
  const store = createTranscriptViewStore();
  const epoch = store.openTail(page(blocks, hasOlder));
  const view = (running: boolean) => <TranscriptBlockList store={store} sessionId="session" running={running}
    loadingHistory={false} loadingOlderHistory={false} onLoadOlderHistory={async () => {}} />;
  return { store, epoch, view, ...render(view(true)) };
}

test("a successful tool revision updates one independent card, preserving commentary and unfinished progress on stop", () => {
  const { store, epoch, view, rerender } = chat([text(1, "Inspect"), update(2, first),
    text(3, "Phase note", "model_process_summary"), update(4, undefined, "running")]);
  const card = screen.getByRole("region", { name: "Task plan" });
  expect(within(card).getByText("Inspect code").closest("li")?.getAttribute("aria-current")).toBe("step");
  expect(screen.getByText("Phase note")).toBeTruthy();
  expect(screen.queryByText(/update_plan/)).toBeNull();
  act(() => { store.applyPatchPage({ schema: "transcript.patch.page.v1", ...identity, throughSourceHighWater: "11",
    nextSourceHighWater: "11", hasMore: false, patches: [{ schema: "transcript.patch.v1", ...identity,
      sourceHighWater: "11", streamId: "workspace-transcript.v1", appliedCursor: "11", upserts: [update(4, next)], removals: [] }] }, epoch); });
  expect(screen.getByRole("region", { name: "Task plan" })).toBe(card);
  expect(within(card).getByText("Run tests").closest("li")?.getAttribute("aria-current")).toBe("step");
  rerender(view(false));
  expect(within(card).getAllByRole("listitem")).toHaveLength(2);
  expect(card.querySelector("[aria-current]")).toBeNull();
});

test("streaming keeps the same finished checklist under the answer and above a single timer", () => {
  const { store, epoch } = chat([text(1, "Check"), update(2, done)]);
  const plan = screen.getByRole("region", { name: "Task plan" });
  for (const [revision, value] of ["The answer", "The answer grows"].entries()) {
    act(() => { store.applyLiveOverlay({ messageId: "live", turnId: "turn", afterSourceHighWater: "10",
      revision: revision + 1, text: value, reasoning: null }, epoch); });
    const answer = screen.getByText(value);
    expect(screen.getByRole("region", { name: "Task plan" })).toBe(plan);
    expect(answer.compareDocumentPosition(plan) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(plan.compareDocumentPosition(screen.getByRole("status")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  }
  act(() => { store.openTail(page([text(1, "Check"), update(2, done), text(3, "Final", "assistantText")])); });
  expect(screen.queryByRole("region", { name: "Task plan" })).toBeNull();
  expect(screen.getByText("Final")).toBeTruthy();
});

test("supplement and new turn label the prior plan until a new successful result replaces it", () => {
  const initial = [text(1, "Inspect"), update(2, first), text(3, "Check tests too", "turn_supplement")];
  const { store } = chat(initial);
  const label = "Plan from before your last message";
  expect(screen.getByRole("region", { name: label })).toBeTruthy();
  const turn = [...initial, update(4, undefined, "failed"), text(5, "Continue")];
  act(() => { store.openTail(page(turn)); });
  expect(screen.getByRole("region", { name: label }).querySelector("[aria-current]")).toBeNull();
  act(() => { store.openTail(page([...turn, update(6, next)])); });
  expect(screen.queryByText(label)).toBeNull();
  expect(screen.getAllByRole("listitem")).toHaveLength(2);
  act(() => { store.openTail(page([...turn, update(6, done)])); });
  expect(screen.getByRole("region", { name: "Task plan" })).toBeTruthy();
  act(() => { store.openTail(page([...turn, update(6, done), text(7, "All tested", "assistantText")])); });
  expect(screen.queryByRole("region", { name: "Task plan" })).toBeNull();
  expect(screen.getByText("All tested")).toBeTruthy();
});

test("a partial history restores a plan outside the page and newer tool results take precedence", async () => {
  vi.stubGlobal("fetch", async () => Response.json({ turns: [], bindings: [], sessionId: "session",
    lastTaskPlan: { agentRunId: "run", sourceSequence: "2", latestUserSequence: "3", taskPlan: first } }));
  const { store } = chat([text(5, "Continuing", "model_process_summary")], true);
  await screen.findByText("Plan from before your last message");
  act(() => { store.openTail(page([text(5, "Continuing", "model_process_summary"), update(6, next)], true)); });
  expect(screen.queryByText("Plan from before your last message")).toBeNull();
  expect(screen.getAllByRole("listitem")).toHaveLength(2);
});

test("malformed and failed plans are rejected at both protocol boundaries", () => {
  const operation = { callId: "call", toolName: "update_plan", status: "ok", resultState: "successWithOutput", taskPlan: first };
  expect(validateOperation(operation, "call")).toEqual(operation);
  for (const taskPlan of [{ plan: [] }, { plan: [first.plan[0], first.plan[0]] }, { ...first, extra: true },
    { plan: [{ step: "x", status: "inProgress" }] }, { ...first, explanation: null }]) {
    expect(() => validateOperation({ ...operation, taskPlan }, "call")).toThrow();
    expect(() => createTranscriptViewStore().openTail(page([update(1, taskPlan as unknown as TaskPlan)]))).toThrow();
  }
  expect(() => validateOperation({ ...operation, resultState: "failed" }, "call")).toThrow();
  expect(() => createTranscriptViewStore().openTail(page([update(1, first, "failed")]))).toThrow();
});
