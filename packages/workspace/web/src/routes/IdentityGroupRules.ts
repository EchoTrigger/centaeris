import { ApiError } from "../api";
import { AttributeCondition } from "./IdentityGroups.generated";
import { t } from "../i18n";
import { conflictGroupId, type RuleCatalog, type RuleCondition } from "./IdentityGroupApi";

type Basic = Extract<RuleCondition, { kind: "basic" }>;
export type Field = Omit<Basic["conditions"][number], "values"> & { values: string[]; numeric: boolean };
export type Provider = RuleCatalog["providers"][number];

export function blankField(): Field {
  return { attribute: "", operator: "equals", values: [""], numeric: false };
}

function values(field: Field) {
  return field.numeric
    ? field.values.map(v => /^-?(0|[1-9][0-9]*)$/.test(v) ? Number(v) : NaN)
    : field.values;
}

export function invalid(field: Field) {
  const result = values(field);
  return !AttributeCondition.shape.values.safeParse(result).success
    || new Set<string | number>(result).size !== result.length;
}

export type ConditionDraft = {
  kind: RuleCondition["kind"]; match: Basic["match"]; fields: Field[]; expression: string; directoryGroupId: string;
};

export function conditionDraft(condition?: RuleCondition, provider?: Provider): ConditionDraft {
  return {
    kind: condition?.kind ?? (provider && !provider.attributes.length ? "directory" : "basic"),
    match: condition?.kind === "basic" ? condition.match : "all",
    fields: condition?.kind === "basic" ? condition.conditions.map(c => ({
      ...c, values: c.values.map(String), numeric: typeof c.values[0] === "number",
    })) : [blankField()],
    expression: condition?.kind === "cel" ? condition.expression : "",
    directoryGroupId: condition?.kind === "directory" ? condition.directoryGroupId : "",
  };
}

export function selectedCondition(draft: ConditionDraft, provider?: Provider): RuleCondition | null {
  const { kind, directoryGroupId, expression, match, fields } = draft;
  if (!provider) return null;
  if (kind === "directory") return provider.directoryGroups.some(g => g.id === directoryGroupId)
    ? { kind, directoryGroupId } : null;
  if (!provider.attributes.length) return null;
  if (kind === "cel") return expression.trim() && Array.from(expression).length <= 2048 ? { kind, expression } : null;
  if (fields.some(c => !provider.attributes.includes(c.attribute) || c.values.some(v => !v.trim()) || invalid(c))) return null;
  return { kind, match, conditions: fields.map(c => ({
    attribute: c.attribute, operator: c.operator, values: values(c),
  })) };
}

export function ruleError(error: unknown, catalog: RuleCatalog) {
  const reasons: Record<string, string> = {
    identity_group_manual_members: "manual_members", identity_group_restricted_source: "restricted_source",
    identity_group_attribute_unavailable: "attribute_unavailable", identity_group_exclusive_set: "exclusive_set",
    identity_group_duplicate_rule: "duplicate_rule", identity_group_limit: "limit",
    identity_group_expression_invalid: "expressionInvalid", identity_group_user_invalid: "userInvalid",
    identity_group_evaluator_unavailable: "unavailableEvaluator", identity_groups_invalid: "invalid",
  };
  const code = error instanceof ApiError ? error.message : "";
  const refresh = ["identity_groups_changed", "identity_rule_state", "identity_rule_not_found"].includes(code)
    || !(error instanceof ApiError);
  const groupId = conflictGroupId(error);
  const group = catalog.groups.find(g => g.id === groupId);
  const message = t(`identityGroups.${refresh ? code ? "changed" : "uncertain" : reasons[code] || "saveFailed"}`);
  return { refresh, code, message: group ? `${group.name} · ${message}` : message };
}
