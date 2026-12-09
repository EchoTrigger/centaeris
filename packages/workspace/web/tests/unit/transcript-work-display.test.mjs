import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createJsxSubjectLoader } from "./jsxSubject.mjs";
import { renderer, nodes } from "./componentHarness.mjs";
import { createTranscriptViewStore } from "../../src/chat/transcriptViewStore.ts";
import { hasCommittedSupplement } from "../../src/chat/transcriptTurns.ts";

const stub = code => `data:text/javascript;base64,${Buffer.from(code).toString("base64")}`;
const loader = createJsxSubjectLoader(new Map([
  ["./useTranscriptCitations", stub('export const useTranscriptCitations=()=>({bindings:new Map(),error:false});')],
  ["./useTranscriptTurnMetadata", stub('export const useTranscriptTurnMetadata=()=>new Map();')],
  ["./TranscriptBlockContent", stub('import {createElement} from "' + import.meta.resolve("react") + '"; export const TranscriptBlockRow=({blockId})=>createElement("span",null,blockId); export const TranscriptFailureNotice=()=>null; export const TranscriptLiveTail=()=>null; export const TranscriptToolGroupCard=({runEnded})=>createElement("span",{"data-tool-run-ended":String(runEnded)});')],
]));
const { TranscriptBlockList } = await import(await loader(fileURLToPath(new URL("../../src/chat/TranscriptBlockList.tsx", import.meta.url))));

function render(blocks, extra = {}) {
  const list = { blockIds: blocks.map(block => block.blockId), hasOlder: false };
  const store = { ...createTranscriptViewStore(), getListSnapshot: () => list,
    getBlockSnapshot: id => blocks.find(block => block.blockId === id) };
  return renderToStaticMarkup(createElement(TranscriptBlockList, { store, sessionId: "session",
    loadingHistory: false, loadingOlderHistory: false, onLoadOlderHistory: async () => {}, ...extra }));
}
const user = { blockId: "user", body: { kind: "userText" }, orderKey: { sourceSequence: "2" } };
const pending = { text: "same input", startedAtMs: 1000, sessionId: "session", agentRunId: "current-run" };
const committedUser = (run, id = "committed") => ({ ...user, blockId: id, presentation: { agentRunId: run } });

test("the work clock stays visible without an empty disclosure before and after the final answer", async () => {
  const { WorkProgress } = await import(await loader(fileURLToPath(new URL("../../src/chat/WorkProgress.tsx", import.meta.url))));
  for (const finalStarted of [false, true]) {
    const markup = renderToStaticMarkup(createElement(WorkProgress, { running: !finalStarted, finalStarted, hasProcess: false, startedAtMs: 1000 }));
    assert.equal((markup.match(/workProgressHeader/g) || []).length, 1);
    assert.doesNotMatch(markup, /aria-expanded=/);
  }
});

test("final-only turns keep their answer and duration without an expansion control", () => {
  const answer = { blockId: "final-answer", body: { kind: "assistantText" }, orderKey: { sourceSequence: "3" } };
  const markup = render([user, answer], { startedAtMs: 1000, completedAtMs: 10000 });
  assert.ok(markup.includes("final-answer"));
  assert.ok(markup.includes("workProgress.worked"));
  assert.doesNotMatch(markup, /aria-expanded=/);
  const tool = { blockId: "tool", body: { kind: "tool" }, orderKey: { sourceSequence: "3" } };
  assert.match(render([user, tool, answer]), /aria-expanded="false"/);
});

test("the pending input reserves the metadata row without displaying fake copy controls", () => {
  const markup = render([], { pendingUserMessage: pending });
  assert.match(markup, /class="workspaceUserMessageMeta workspaceUserMessageMetaPlaceholder" aria-hidden="true"/);
});

test("admission preserves the timer reconciliation identity and start time, including a new Session", async context => {
  const harness = new URL("./componentHarness.mjs", import.meta.url).href;
  const lifecycleLoader = createJsxSubjectLoader(new Map([
    ["react", stub(`export * from ${JSON.stringify(import.meta.resolve("react"))}; export {useState,useRef,useMemo,useCallback,useEffect,useLayoutEffect} from ${JSON.stringify(harness)}; export const useImperativeHandle=()=>{}; export const useSyncExternalStore=(_subscribe,read)=>read();`)],
    ["./useTranscriptCitations", stub('export const useTranscriptCitations=()=>({bindings:new Map(),error:false});')],
    ["./useTranscriptTurnMetadata", stub(`import {context} from ${JSON.stringify(harness)}; export const useTranscriptTurnMetadata=()=>context.workTimes;`)],
    ["./TranscriptBlockContent", stub('export const TranscriptBlockRow=()=>null; export const TranscriptFailureNotice=()=>null; export const TranscriptLiveTail=()=>null; export const TranscriptToolGroupCard=()=>null;')],
  ]));
  const { TranscriptBlockList: List } = await import(await lifecycleLoader(fileURLToPath(new URL("../../src/chat/TranscriptBlockList.tsx", import.meta.url))));
  let blocks = [];
  let snapshot = { blockIds: [], hasOlder: false, viewEpoch: 1 };
  const store = { ...createTranscriptViewStore(), getListSnapshot: () => snapshot,
    getBlockSnapshot: id => blocks.find(block => block.blockId === id) };
  const props = { store, sessionId: null, pendingUserMessage: { ...pending, sessionId: null, agentRunId: null }, running: true, startedAtMs: pending.startedAtMs };
  const oldWindow = globalThis.window;
  globalThis.window = { requestAnimationFrame() { return 1; }, cancelAnimationFrame() {} };
  const environment = { workTimes: new Map() };
  const subject = renderer(List.type, props, environment);
  context.after(() => { subject.unmount(); globalThis.window = oldWindow; });
  const identity = () => {
    const turn = nodes(subject.tree, node => node.props.className === "workspaceTranscriptTurn").at(-1);
    const work = nodes(turn, node => node.type.name === "WorkProgress")[0];
    assert.ok(work, "the same work period remains displayed");
    return [turn.key, work.key, work.type, work.props.startedAtMs];
  };
  await subject.settle(); const before = identity();
  props.sessionId = "session"; props.pendingUserMessage = pending;
  await subject.settle(); assert.deepEqual(identity(), before, "acquiring the durable Session and run IDs must not remount the timer");
  blocks = [committedUser("current-run")]; snapshot = { ...snapshot, blockIds: ["committed"] };
  await subject.settle(); assert.deepEqual(identity(), before);
  props.pendingUserMessage = null;
  await subject.settle(); assert.deepEqual(identity(), before, "clearing the accepted placeholder must not remount the timer");
  props.startedAtMs = 3000;
  environment.workTimes.set("2", { startedAtMs: 3000, completedAtMs: null, artifacts: [] });
  await subject.settle(); assert.deepEqual(identity(), before, "the later server start must not reset the submitted work clock");
  props.running = false;
  environment.workTimes.clear();
  await subject.settle();
  assert.deepEqual(identity(), before, "the timer remains visible while admission and metadata reads catch up");
  assert.equal(nodes(subject.tree, node => node.type.name === "WorkProgress")[0].props.running, true);
  props.completedAtMs = 9000;
  environment.workTimes.set("2", { startedAtMs: 3000, completedAtMs: 9000, artifacts: [] });
  await subject.settle();
  assert.deepEqual(identity(), before, "completion keeps the same start rather than subtracting admission time");
  const finished = nodes(subject.tree, node => node.type.name === "WorkProgress")[0];
  assert.equal(finished.props.running, false);
  assert.equal(finished.props.completedAtMs, 9000);
  const admitted = nodes(subject.tree, node => node.props.className === "workspaceTranscriptTurn")[0];
  props.pendingUserMessage = { ...pending, startedAtMs: 2000, agentRunId: "next-run" };
  await subject.settle();
  assert.equal(nodes(subject.tree, node => node.props.className === "workspaceTranscriptTurn")[0].key, admitted.key,
    "the next send must not remount the preceding work period");
  props.pendingUserMessage = null;
  props.sessionId = "other-session";
  await subject.settle();
  assert.equal(nodes(subject.tree, node => node.type.name === "WorkProgress")[0].props.startedAtMs, 3000,
    "a local submission clock must not leak to another Session with the same run ID");
});

test("accepted input stays visible until its own committed user message arrives", () => {
  for (const blocks of [[], [committedUser("previous-run")], [user]]) {
    const markup = render(blocks, { pendingUserMessage: pending });
    assert.match(markup, /data-block-id="pending:user"/);
    assert.equal((markup.match(/workProgress.working/g) || []).length, 1);
  }
});

test("a shorter authoritative tail replaces the pending bubble and timer by run identity", () => {
  // The former page held many user messages; a tail reload need not increase that count.
  const markup = render([committedUser("current-run")], {
    pendingUserMessage: { ...pending, baselineUserBlocks: 10 }, running: true, startedAtMs: 1000,
  });
  assert.doesNotMatch(markup, /data-block-id="pending:user"/);
  assert.equal((markup.match(/workProgress.working/g) || []).length, 1);
  assert.doesNotMatch(markup, /workProgress.worked/);
});

test("identical consecutive input text does not acknowledge a different run", () => {
  const old = { ...committedUser("previous-run"), body: { kind: "userText", content: { inlineContent: pending.text, sourceRef: null } } };
  assert.match(render([old], { pendingUserMessage: pending }), /data-block-id="pending:user"/);
  assert.doesNotMatch(render([old, committedUser("current-run", "new")], { pendingUserMessage: pending }), /data-block-id="pending:user"/);
});

test("an acceptance receipt alone and another Session cannot replace or leak an input", () => {
  assert.match(render([user], { pendingUserMessage: { ...pending, agentRunId: null } }), /data-block-id="pending:user"/);
  assert.doesNotMatch(render([], { pendingUserMessage: { ...pending, sessionId: "other-session" } }), /data-block-id="pending:user"/);
});

test("an idle request without work evidence has no completed work label", () => {
  const markup = render([user]);
  assert.ok(markup.includes("user"));
  assert.ok(!markup.includes("workProgress.worked"));
});
test("one real failure keeps its visible content and one work period", () => {
  const boundary = { blockId: "empty", body: { kind: "notice", noticeType: "run_boundary", content: { inlineContent: "", sourceRef: null } } };
  const failure = { blockId: "failure", body: { kind: "notice", noticeType: "run_boundary", content: { inlineContent: "error", sourceRef: null } }, orderKey: { sourceSequence: "3" } };
  const markup = render([boundary, user, failure], { startedAtMs: 1000, completedAtMs: 10000 });
  assert.equal((markup.match(/workProgress.worked/g) || []).length, 1);
  assert.ok(markup.includes("failure"));
});
test("a silent cancellation keeps partial content and the completed work period", () => {
  const partial = { blockId: "partial-answer", body: { kind: "assistantText" }, orderKey: { sourceSequence: "3" } };
  const cancelled = { blockId: "cancelled-boundary", body: { kind: "notice", noticeType: "run_boundary", content: { inlineContent: "", sourceRef: null } },
    presentation: { sourceType: "agent_run_interrupted", agentRunId: "current-run", observedAtMs: 10000 }, orderKey: { sourceSequence: "4" } };
  const markup = render([user, partial, cancelled], { startedAtMs: 1000, completedAtMs: 10000 });
  assert.ok(markup.includes("partial-answer"));
  assert.ok(!markup.includes("cancelled-boundary"));
  assert.ok(markup.includes("workProgress.worked"));
  assert.equal(markup, render([user, partial], { startedAtMs: 1000, completedAtMs: 10000 }));
});
test("an active or pending request has one working indicator even without process content", () => {
  assert.equal((render([user], { running: true }).match(/workProgress.working/g) || []).length, 1);
  assert.equal((render([], { pendingUserMessage: { ...pending, agentRunId: null } }).match(/workProgress.working/g) || []).length, 1);
});

test("confirmed terminal time is passed to unresolved tool groups without inventing a receipt", () => {
  const tool = { blockId: "tool", body: { kind: "tool", status: "running" }, orderKey: { sourceSequence: "3" } };
  assert.match(render([user, tool], { completedAtMs: 10000 }), /data-tool-run-ended="true"/);
  assert.match(render([user, tool], { running: true }), /data-tool-run-ended="false"/);
});

test("an uncommitted terminal submission keeps its input and stops working without a Core event", () => {
  for (const status of ["failed", "cancelled", "completed"]) {
    const markup = render([], { pendingUserMessage: { ...pending, status, completedAtMs: 10000 }, running: false });
    assert.ok(markup.includes(pending.text));
    assert.ok(!markup.includes("workProgress.working"));
    assert.equal((markup.match(/workProgress.worked/g) || []).length, 1);
    assert.equal(markup.includes('role="status"'),false);
    assert.equal(markup.includes("agentChat.retry"), false);
  }
});

test("Steer stays visible when its surrounding process folds after the final answer", () => {
  const before = { blockId: "before", body: { kind: "tool" }, orderKey: { sourceSequence: "3" } };
  const input = { blockId: "message:turn:supplement:input", body: { kind: "notice", noticeType: "turn_supplement" }, orderKey: { sourceSequence: "4" } };
  const after = { blockId: "after", body: { kind: "tool" }, orderKey: { sourceSequence: "5" } };
  const answer = { blockId: "answer", body: { kind: "assistantText" }, orderKey: { sourceSequence: "6" } };
  const markup = render([user, before, input, after, answer], { completedAtMs: 10000 });
  assert.ok(markup.includes(input.blockId));
  assert.ok(markup.includes("answer"));
  assert.equal((markup.match(/aria-label="workProgress.worked[^"]*"/g) || []).length, 1);
});

test("a pending Steer is scoped to its Session and reconciles by identity rather than text", () => {
  const pendingInput = { supplementId: "current-input", sessionId: "session", agentRunId: "run", text: "追加内容" };
  const old = { blockId: "message:turn:supplement:older-input", body: { kind: "notice", noticeType: "turn_supplement", content: { inlineContent: pendingInput.text, sourceRef: null } } };
  const current = { ...old, blockId: "message:turn:supplement:current-input" };
  const read = id => [old, current].find(block => block.blockId === id);
  assert.equal(hasCommittedSupplement(pendingInput, "session", [old.blockId], read), false);
  assert.equal(hasCommittedSupplement(pendingInput, "session", [current.blockId], read), true);
  assert.equal(hasCommittedSupplement(pendingInput, "other", [current.blockId], read), false);
  assert.ok(render([user], { pendingSupplements: [pendingInput], running: true }).includes(pendingInput.text));
  assert.ok(!render([user], { sessionId: "other", pendingSupplements: [pendingInput] }).includes(pendingInput.text));
});
