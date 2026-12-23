import assert from "node:assert/strict";
import test from "node:test";
import { validateCitationSnapshot, createCitationRefresher } from "../../src/chat/citationSnapshot.ts";

const summary = { citationId: "citation:1", passage: null, inputRef: "input", displayName: "Material", sourceToolCallId: "call", sourceUrl: "/api/citations/citation:1" };
const snapshot = (sequence = 2) => ({ schema: "workspace.citations.v3", answer: null, sessionId: "session", agentRunId: "run", throughSequence: sequence, citations: [summary] });

test("snapshot validates identity, exact fields, duplicates and safe source URLs", () => {
  assert.deepEqual(validateCitationSnapshot(snapshot(), "session", "run"), snapshot());
  for (const bad of [{ ...snapshot(), agentRunId: "other" }, { ...snapshot(), extra: true },
    { ...snapshot(), citations: [summary, summary] },
    { ...snapshot(), citations: [{ ...summary, sourceUrl: "https://external.invalid" }] }]) {
    assert.throws(() => validateCitationSnapshot(bad, "session", "run"));
  }
});

test("only verified, ordered passage ranges are accepted by the current snapshot version", () => {
  const passage = { startLine: 3, endLine: 4, pageStart: 1, pageEnd: 2 };
  const read = value => validateCitationSnapshot({ ...snapshot(), citations: [{ ...summary, passage: value }] }, "session", "run");
  assert.deepEqual(read(passage).citations[0].passage, passage);
  assert.throws(() => validateCitationSnapshot({ ...snapshot(), schema: "workspace.citations.v2" }, "session", "run"));
  for (const invalid of [undefined, {}, { ...passage, endLine: 2 }, { ...passage, startLine: 0 }, { ...passage, extra: 1 },
    { ...passage, pageEnd: null }, { ...passage, pageStart: 3 }, { ...passage, pageStart: "1" }]) {
    assert.throws(() => read(invalid));
  }
});

test("explicit answers only reference distinct known citations in first-use order", () => {
  const first = { ref: "S201", citationId: summary.citationId, number: 1 };
  const answer = { sourceSequence: "2", references: [first] };
  const validate = (value, scope) => validateCitationSnapshot(value, "session", "run", scope);
  const { answer: _, ...missing } = snapshot();
  assert.throws(() => validate(missing));
  assert.throws(() => validate({ ...snapshot(), schema: "workspace.citations.v1" }));
  assert.deepEqual(validate({ ...snapshot(), answer }).answer, answer);
  assert.deepEqual(validate({ ...snapshot(), answer: { sourceSequence: null, references: [] } }).answer.references, []);
  for (const bad of [{}, { ...answer, unknown: 1 }, { ...answer, sourceSequence: null },
    { ...answer, sourceSequence: 2 }, { ...answer, sourceSequence: "02" },
    { ...answer, references: [first, { ...first, number: 2 }] },
    ...[{ ref: "S0" }, { ref: "S001" }, { ref: "S201,S202" }, { ref: "x" }, { citationId: "citation:2" },
      { number: 0 }, { number: 1.5 }, { number: "1" }, { unknown: "x" }]
      .map(change => ({ ...answer, references: [{ ...first, ...change }] }))]) {
    assert.throws(() => validate({ ...snapshot(), answer: bad }));
  }
  const filtered = { ...snapshot(), answer: { ...answer, references: [{ ...first, number: 3 }] } };
  assert.throws(() => validate(filtered));
  assert.deepEqual(validate(filtered, "tool"), filtered);
});

test("refresh merges concurrent requests, follows up after new event, and abort never applies", async () => {
  const pending = [], applied = [];
  const refresh = createCitationRefresher({ sessionId: "session", agentRunId: "run",
    load: () => new Promise((resolve) => pending.push(resolve)), apply: (value) => applied.push(value) });
  const first = refresh.request();
  const second = refresh.request();
  assert.equal(pending.length, 1);
  pending.shift()(snapshot());
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(pending.length, 1);
  refresh.dispose();
  pending.shift()(snapshot(3));
  await Promise.all([first, second]);
  assert.equal(applied.length, 1);
});

test("failed refresh does not clear state and a later refresh can recover", async () => {
  let fail = true;
  let current = snapshot();
  const refresh = createCitationRefresher({ sessionId: "session", agentRunId: "run",
    load: async () => { if (fail) throw new Error("offline"); return snapshot(3); },
    apply: (value) => { current = value; } });
  await assert.rejects(refresh.request(), /offline/);
  assert.equal(current.throughSequence, 2);
  fail = false;
  await refresh.request();
  assert.equal(current.throughSequence, 3);
  refresh.dispose();
});
