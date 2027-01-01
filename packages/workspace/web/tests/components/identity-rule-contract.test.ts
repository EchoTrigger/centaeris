import { expect, test } from "vitest";
import { operations, ruleSchema } from "../../src/routes/IdentityGroupContract";
import {
  activationPreview, group, index, item, memberResult, options, revision, rule, testPreview,
} from "./identity-group.samples";

const { identityRulePreview: preview, identityRuleIndex, identityRuleOptions } = operations;
const target = rule.targets[0];
const condition = { mode: "basic", match: "all" };
const clause = { attribute: "user", operator: "lengthAtMost", values: [8] };
const sample = { kind: "sample", sampleAttributes: { user: "00000001" } };
const input = { revision, intent: "test", rule, observation: sample };
const testMember = { ...testPreview, result: memberResult };

test("rule names use Unicode code points in writes, details and summaries", () => {
  for (const char of ["A", "🎓"]) {
    const name = char.repeat(100);
    const candidate = { ...rule, name };
    expect(ruleSchema.parse(candidate)).toEqual(candidate);
    expect(identityRuleIndex.success.parse({ ...index, rules: [{ ...item, name }] }).rules[0].name).toBe(name);
    expect(operations.identityRuleDetails.success.parse({
      revision, summary: { ...item, name }, candidate, published: null, canChangeProvider: true, directoryGroups: [],
    }).candidate).toEqual(candidate);
    expect(ruleSchema.safeParse({ ...candidate, name: name + char }).success).toBe(false);
  }
});

test("only canonical fields and disjoint condition branches are accepted", () => {
  expect(ruleSchema.parse(rule)).toEqual(rule);
  for (const invalid of [
    { extra: 1 }, { provider_id: rule.providerId, providerId: undefined },
    { targets: [{ ...target, extra: true }] }, { condition: { ...rule.condition, expression: "true" } },
    { condition: { ...rule.condition, mode: "other" } },
    { condition: { mode: "advanced", expression: "  " } },
    { targets: [] }, { targets: Array.from({ length: 101 }, (_, i) => ({ ...target, groupId: "g" + i })) },
    { targets: [target, { ...target, exclusiveSet: "other" }] },
    { excludedUserIds: [1] }, { excludedUserIds: ["9223372036854775808"] }, { excludedUserIds: ["1", "1"] },
    { name: "" }, { name: "   " },
  ]) {
    const candidate = { ...rule, ...invalid };
    expect(ruleSchema.safeParse(candidate).success).toBe(false);
    expect(preview.body.safeParse({ ...input, rule: candidate }).success).toBe(false);
    expect(operations.createIdentityRule.body.safeParse({ rule: candidate, revision, requestId: item.ruleId }).success).toBe(false);
  }
});

test("condition operands have exact types, arity and distinct values", () => {
  for (const change of [
    { operator: "unknown" }, { values: ["8"] }, { values: [true] }, { values: [1.5] },
    { values: [0] }, { values: [2 ** 53] }, { values: [8, 9] },
    { operator: "in", values: ["a", "a"] }, { operator: "exists", values: ["a"] },
    { operator: "in", values: ["1", 1] }, { operator: "in", values: Array.from({ length: 65 }, (_, i) => i) },
  ]) {
    const candidate = { ...rule, condition: { ...condition, conditions: [{ ...clause, ...change }] } };
    expect(ruleSchema.safeParse(candidate).success).toBe(false);
  }
});

test("trial inputs preserve leading zeroes and distinguish unknown evidence from a missing observation", () => {
  for (const observation of [
    sample, { kind: "member", membershipId: "m1" }, { ...sample, sampleAttributes: {} },
    { ...sample, sampleAttributes: { user: [1, 2] } },
  ]) {
    const data = { ...input, observation };
    expect(preview.body.parse(data)).toEqual(data);
  }
  for (const invalid of [
    { observation: undefined }, { observation: { ...sample, membershipId: "m1" } },
    { observation: { ...sample, membershipId: null } }, { intent: "invalid" }, { extra: true },
    { sampleAttributes: sample.sampleAttributes }, { rule: { ...rule, condition: { mode: "directory", directoryGroupId: item.ruleId } } },
  ]) expect(preview.body.safeParse({ ...input, ...invalid }).success).toBe(false);
  for (const sampleAttributes of [
    { "a[0]": 1 }, { user: true }, { user: ["a", 1] }, { user: "x".repeat(4097) }, { user: Array(257).fill(1) },
    Object.fromEntries(Array.from({ length: 33 }, (_, i) => ["a" + i, 1])),
  ]) {
    expect(preview.body.safeParse({ ...input, observation: { ...sample, sampleAttributes } }).success).toBe(false);
  }
});

test("previews reject mixed outcomes, missing nullable counts and contradictory evidence", () => {
  for (const result of [testPreview, testMember, activationPreview]) {
    expect(preview.success.parse(result)).toEqual(result);
  }
  expect(activationPreview.impact.pending).toBeNull();
  for (const result of [
    { ...testPreview, extra: true }, { ...activationPreview, result: testPreview.result },
    { ...activationPreview, impact: { ...activationPreview.impact, pending: undefined } },
    { ...activationPreview, impact: { ...activationPreview.impact, members: -1 } },
    { ...testMember, result: { ...memberResult, currentEffectiveGroupIds: ["x"], currentConflictingGroupIds: ["x"] } },
    { ...testMember, result: { ...memberResult, verifiedAt: "invalid" } },
  ]) expect(preview.success.safeParse(result).success).toBe(false);
});

test("list and option responses reject duplicates, negative counters, malformed dates and blank names", () => {
  const provider = options.providers[0];
  expect(identityRuleIndex.success.parse(index)).toEqual(index);
  expect(identityRuleOptions.success.parse(options)).toEqual(options);
  for (const invalid of [
    { secret: "fixture" }, { revision: undefined }, { rules: [item, item] },
    { rules: [{ ...item, version: -1 }] },
    { rules: [{ ...item, retained: { ...item.retained, count: -1 } }] },
    { rules: [{ ...item, retained: { ...item.retained, earliest: "invalid" } }] },
    { rules: [{ ...item, retained: { count: 1, earliest: null, latest: null } }] },
    { rules: [{ ...item, retained: { count: 0, earliest: null, latest: "2030-02-02T00:00:00Z" } }] },
    { rules: [{ ...item, retained: {
      count: 2, earliest: "2030-02-02T00:00:00Z", latest: "2030-02-02T00:00:00+08:00",
    } }] },
    { rules: [{ ...item, blockedActions: [{ action: "activate", reason: "attributeUnavailable" }] }] },
  ]) expect(identityRuleIndex.success.safeParse({ ...index, ...invalid }).success).toBe(false);
  for (const invalid of [
    { providers: [provider, provider] }, { targets: [group, group] }, { targets: [{ ...group, manualCount: -1 }] },
    { providers: [{ ...provider, attributes: ["bad key"] }] }, { targets: [{ ...group, name: "  " }] },
  ]) expect(identityRuleOptions.success.safeParse({ ...options, ...invalid }).success).toBe(false);
});

test("only declared error statuses and public fields reach the consumer", () => {
  expect(preview.errors[400]?.parse({ error: "invalid", field: "rule.condition.expression" })).toEqual({
    error: "invalid", field: "rule.condition.expression",
  });
  expect(preview.errors[400]?.safeParse({ error: "invalid", field: 3 }).success).toBe(false);
  expect(preview.errors[400]?.safeParse({ error: "invalid", message: "private" }).success).toBe(false);
  expect(preview.errors[409]?.safeParse({ error: "identity_groups_changed", reason: "unknown" }).success).toBe(false);
  expect(preview.errors[418]).toBeUndefined();
  expect(identityRuleIndex.errors[409]).toBeUndefined();
  expect(operations.createIdentityRule.status).toBe(201);
});
