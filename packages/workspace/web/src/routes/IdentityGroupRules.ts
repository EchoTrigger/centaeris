import { z } from "zod";
import { withRuleLabels } from "../memberLabel";
import { clauseSchema, type operations, ruleSchema } from "./IdentityGroupContract";

type Success<K extends keyof typeof operations> = z.output<typeof operations[K]["success"]>;
export type RuleIndex = Success<"identityRuleIndex">;
export type Item = RuleIndex["rules"][number];
export type RuleDetails = Success<"identityRuleDetails">;
export type RuleOptions = Success<"identityRuleOptions">;
export type Provider = RuleOptions["providers"][number];
export type GroupRules = Success<"identityGroupRules">;
export type MemberRules = Success<"identityMemberRules">;
export type Rule = z.output<typeof ruleSchema>;
export type Preview = Success<"identityRulePreview">;
export type PreviewInput = z.input<typeof operations.identityRulePreview.body>;
export type Action = Omit<Extract<PreviewInput, { ruleId: string }>, "revision" | "removeAssignments">
  | Omit<Extract<PreviewInput, { groupId: string }>, "revision">;

// The member directory is a separate API. Only the picker needs disambiguated labels.
const text = z.string().refine(s => Boolean(s.trim()) && !s.includes("\0"));
const userId = z.string().regex(/^[1-9]\d{0,18}$/).refine(value => value.length < 19 || value <= "9223372036854775807");
export const memberSchema = z.strictObject({ members: z.array(z.strictObject({
  membershipId: text, userId, email: z.string(), displayName: z.string(),
  role: z.enum(["owner", "admin", "member"]), createdAt: text, identityGroupsPaused: z.boolean().nullish(),
})).transform(members => withRuleLabels(members)) });
export type Member = z.output<typeof memberSchema>["members"][number];

export const operators = ["equals", "in", "contains", "exists", "lengthAtMost"] as const satisfies readonly Field["operator"][];
export type Field = Omit<z.output<typeof clauseSchema>, "values"> & { values: string[]; numeric: boolean };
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
  return !clauseSchema.safeParse(toClause(field)).success;
}
export function candidate(d: Draft) {
  return ruleSchema.safeParse({
    name: d.name.trim(), providerId: d.providerId, targets: d.targets, excludedUserIds: d.excludedUserIds,
    condition: d.mode === "basic" ? { mode: d.mode, match: d.match, conditions: d.fields.map(toClause) }
      : d.mode === "advanced" ? { mode: d.mode, expression: d.expression }
        : { mode: d.mode, directoryGroupId: d.directoryGroupId },
  }).data;
}

export function groupName(groups: Item["candidateTargets"], id: string) {
  return groups.find(group => group.id === id)?.name ?? id;
}

export function ruleGroups(item: Item) {
  return [...item.candidateTargets, ...item.publishedTargets];
}
