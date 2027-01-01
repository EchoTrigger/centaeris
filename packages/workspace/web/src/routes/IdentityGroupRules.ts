import { z } from "zod";
import { memberLabel } from "../memberLabel";
import { HistoricalImpact as historicalImpact, RuleImpact as ruleImpact } from "./IdentityGroupImpact.generated";

export const exclusionLimit = 100;

export function canExclude(rule: Rule, userId: string) {
  return rule.excludedUserIds.length < exclusionLimit || rule.excludedUserIds.includes(userId);
}

// Provisioned accounts may share a display name and have no email address.
// Show the stable account ID only where the usual label is ambiguous.
export function withRuleLabels<T extends Parameters<typeof memberLabel>[0]>(members: T[]) {
  const counts = new Map<string, number>();
  for (const member of members) {
    const label = memberLabel(member);
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  return members.map(member => {
    const label = memberLabel(member);
    return { ...member, ruleLabel: counts.get(label) === 1 ? label : label + " · " + member.userId };
  });
}

const text = z.string().refine(s => Boolean(s.trim()) && !s.includes("\0"));
const revision = z.string().regex(/^[a-f0-9]{64}$/);
const count = z.int().nonnegative();
const date = z.iso.datetime({ offset: true }).nullable();
const attribute = z.string().max(128).regex(/^[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z_][A-Za-z0-9_-]*){0,7}$/);
const id = z.guid().lowercase();
const option = z.strictObject({ id: text, name: text });
const source = z.strictObject({
  id: text, displayName: text, attributes: z.array(attribute).max(32), directoryGroups: z.array(option.extend({ id })),
});
const group = option.extend({
  manualCount: count, managed: z.boolean(), exclusiveSet: z.string(), restrictedCount: count,
  retainedRules: z.array(z.strictObject({ ruleId: id, name: text, count })),
});
const userId = z.string().regex(/^[1-9]\d{0,18}$/).refine(value => value.length < 19 || value <= "9223372036854775807");
const value = text.max(256);
export const operators = ["equals", "in", "contains", "exists", "lengthAtMost"] as const;
const clause = z.strictObject({
  attribute, operator: z.enum(operators),
  values: z.union([z.array(value).max(64), z.array(z.int()).max(64)]),
}).refine(({ operator, values }) => {
  if (operator === "exists") return values.length === 0;
  if (operator === "in") return values.length > 0 && new Set<number | string>(values).size === values.length;
  if (operator === "lengthAtMost") return values.length === 1 && typeof values[0] === "number" && values[0] > 0;
  return values.length === 1;
});
const condition = z.discriminatedUnion("mode", [
  z.strictObject({ mode: z.literal("basic"), match: z.enum(["all", "any"]), conditions: z.array(clause).min(1).max(16) }),
  z.strictObject({ mode: z.literal("advanced"), expression: text.max(2048) }),
  z.strictObject({ mode: z.literal("directory"), directoryGroupId: id }),
]);
export const exclusiveSet = z.string().max(64).refine(s => [...s].every(c => c.charCodeAt(0) >= 32));
export const ruleSchema = z.strictObject({
  name: text.max(100), providerId: text, condition,
  targets: z.array(z.strictObject({ groupId: text, exclusiveSet })).min(1).max(100)
    .refine(items => new Set(items.map(item => item.groupId)).size === items.length),
  excludedUserIds: z.array(userId).max(exclusionLimit).refine(ids => new Set(ids).size === ids.length),
});
const summary = z.strictObject({
  ruleId: id, state: z.enum(["active", "inactive"]), version: count, hasChanges: z.boolean(),
  sourceAvailable: z.boolean(), retained: z.strictObject({ count, earliest: date, latest: date }), rule: ruleSchema,
});
const uniqueIds = (items: { id: string }[]) => new Set(items.map(i => i.id)).size === items.length;
export const catalogSchema = z.strictObject({
  revision, providers: z.array(source).refine(uniqueIds), groups: z.array(group).refine(uniqueIds),
  rules: z.array(summary).refine(items => new Set(items.map(i => i.ruleId)).size === items.length),
});
export const detailSchema = z.strictObject({ revision, item: summary, published: ruleSchema.nullable() });
export const memberSchema = z.strictObject({ members: z.array(z.strictObject({
  membershipId: text, userId, email: z.string(), displayName: z.string(),
  role: z.enum(["owner", "admin", "member"]), createdAt: text, identityGroupsPaused: z.boolean().nullish(),
})).transform(members => withRuleLabels(members)) });
export const contributorSchema = z.strictObject({ ruleIds: z.array(id) });
const impact = ruleImpact.refine(value => {
  const { groups, distribution, members, assignments } = value;
  if (new Set(groups.map(row => row.groupId)).size !== groups.length) return false;
  if (members > assignments || (members === 0) !== (assignments === 0)) return false;
  if (distribution === null && (assignments || groups.filter(row => row.relation === "direct").length !== 1)) return false;
  if (groups.length && !groups.some(row => row.relation === "direct")) return false;

  const totals = { added: 0, retained: 0, removed: 0, reissued: 0 };
  for (const row of groups) {
    const { effective, distribution: d } = row;
    if (!row.name.trim() || row.resolved > effective.gained || row.independent > effective.unchanged) return false;
    if (row.relation === "related" || !distribution) {
      if (d || row.independent || row.pending !== 0) return false;
      continue;
    }
    if (!d || d.reissued > d.added || d.reissued + row.independent > d.removed) return false;
    if (d.added + d.retained + d.removed - d.reissued > members) return false;
    for (const key of ["added", "retained", "removed", "reissued"] as const) totals[key] += d[key];
  }
  if (distribution && (distribution.added !== totals.added || distribution.retained !== totals.retained
    || distribution.removed !== totals.removed || distribution.reissued !== totals.reissued)) return false;
  if (totals.added + totals.retained + totals.removed - totals.reissued !== assignments) return false;

  // Cross-group member totals are deduplicated by the API. Only their bounds can be checked here.
  function withinGroups(total: number | null, counts: (number | null)[]) {
    if (total === null) return counts.includes(null);
    let upper = 0;
    for (const count of counts) {
      if (count === null || count > total) return false;
      upper += count;
    }
    return total <= upper;
  }
  return withinGroups(value.effectiveMembersChanged, groups.map(row => row.effective.lost + row.effective.gained))
    && value.resolved <= value.effectiveMembersChanged && value.independent <= members
    && (["conflicts", "resolved", "independent", "pending"] as const)
      .every(key => withinGroups(value[key], groups.map(row => row[key])));
});
const test = z.strictObject({
  matched: z.boolean().nullable(),
  reason: z.enum(["matched", "not_matched", "missing", "invalid_type", "needs_verification", "directory_unavailable"]),
  paused: z.boolean(), excluded: z.boolean(), effectiveGroupIds: z.array(text),
  conflictingGroupIds: z.array(text), verifiedAt: date,
});
export const previewSchema = z.strictObject({
  affectedGroupIds: z.array(text),
  conflicts: z.array(z.strictObject({
    groupId: z.string(), reason: z.enum(["manual_members", "restricted_source", "attribute_unavailable",
      "exclusive_set", "duplicate_rule", "target_limit", "duplicate_name"]),
  })),
  test: test.nullable(), impact: impact.nullable(), confirmation: text.nullable(),
}).refine(({ affectedGroupIds, impact }) => {
  if (!impact) return true;
  const ids = new Set(affectedGroupIds);
  return ids.size === affectedGroupIds.length && ids.size === impact.groups.length
    && impact.groups.every(row => ids.has(row.groupId));
});

export const receiptSchema = z.union([
  z.strictObject({ revision, ruleId: id.nullable(), impact: impact.nullable() }),
  z.strictObject({
    kind: z.literal("historical"), revision, ruleId: id.nullable(), requestId: id,
    action: z.enum(["create", "update", "activate", "deactivate", "revoke", "delete", "changeExclusiveSet"]),
    historicalImpact: historicalImpact.nullable(),
  }),
]);

export type Catalog = z.infer<typeof catalogSchema>;
export type Provider = z.infer<typeof source>;
export type Rule = z.infer<typeof ruleSchema>;
export type Item = z.infer<typeof summary>;
export type Preview = z.infer<typeof previewSchema>;
export type Member = z.infer<typeof memberSchema>["members"][number];
export type Action = { intent: "activate" | "deactivate" | "revoke" | "delete"; ruleId: string }
  | { intent: "changeExclusiveSet"; groupId: string; exclusiveSet: string };
export type Field = Omit<z.infer<typeof clause>, "values"> & { values: string[]; numeric: boolean };
export type Draft = Omit<Rule, "condition"> & {
  mode: Rule["condition"]["mode"]; match: "all" | "any"; fields: Field[];
  expression: string; directoryGroupId: string;
};

export function blankField(): Field {
  return { attribute: "", operator: "equals", values: [""], numeric: false };
}

export function draft(rule?: Rule): Draft {
  const c = rule?.condition;
  return {
    name: rule?.name ?? "", providerId: rule?.providerId ?? "", targets: rule?.targets ?? [],
    excludedUserIds: rule?.excludedUserIds ?? [], mode: c?.mode ?? "basic",
    match: c?.mode === "basic" ? c.match : "all",
    fields: c?.mode === "basic" ? c.conditions.map(row => ({
      ...row, values: row.values.map(String), numeric: typeof row.values[0] === "number",
    })) : [blankField()],
    expression: c?.mode === "advanced" ? c.expression : "",
    directoryGroupId: c?.mode === "directory" ? c.directoryGroupId : "",
  };
}

const integer = z.string().regex(/^-?(0|[1-9]\d*)$/).transform(Number).pipe(z.int());
export function numericValue(input: string) {
  return integer.safeParse(input).data ?? NaN;
}
function toClause(field: Field) {
  return { attribute: field.attribute, operator: field.operator, values: field.numeric ? field.values.map(numericValue) : field.values };
}
export function invalid(field: Field) {
  return !clause.safeParse(toClause(field)).success;
}
export function candidate(d: Draft) {
  return ruleSchema.safeParse({
    name: d.name.trim(), providerId: d.providerId, targets: d.targets, excludedUserIds: d.excludedUserIds,
    condition: d.mode === "basic" ? { mode: d.mode, match: d.match, conditions: d.fields.map(toClause) }
      : d.mode === "advanced" ? { mode: d.mode, expression: d.expression }
        : { mode: d.mode, directoryGroupId: d.directoryGroupId },
  }).data;
}

export function groupName(catalog: Catalog, id: string) {
  return catalog.groups.find(group => group.id === id)?.name ?? id;
}
