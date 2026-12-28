type Condition = {
  attribute: string;
  operator: "equals" | "in" | "contains" | "exists";
  values: string[] | number[];
};

type Rule = {
  groupId: string;
  providerId: string;
  exclusiveSet: string;
  match: "all" | "any";
  conditions: Condition[];
};

export type Configuration = {
  revision: string;
  providers: { id: string; displayName: string; attributes: string[] }[];
  groups: { id: string; name: string; manualCount: number }[];
  rules: Rule[];
};

const reasons = ["manual_members", "restricted_source", "attribute_unavailable", "exclusive_set", "duplicate_rule"] as const;
export type Preview = {
  affectedGroupIds: string[];
  conflicts: { groupId: string; reason: typeof reasons[number] }[];
};

function exact(value: unknown, keys: string[]) {
  return !!value && typeof value === "object" && !Array.isArray(value)
    && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}

const text = (value: unknown) => typeof value === "string" && !!value.trim();

function validCondition(item: Condition) {
  return exact(item, ["attribute", "operator", "values"]) && text(item.attribute)
    && Array.isArray(item.values) && (item.values.every(text) || item.values.every(Number.isSafeInteger))
    && (item.operator === "exists" ? item.values.length === 0
      : item.operator === "in" ? item.values.length > 0 && item.values.length <= 64
        : ["contains", "equals"].includes(item.operator) && item.values.length === 1);
}

export function configuration(data: Configuration) {
  if (!exact(data, ["revision", "providers", "groups", "rules"]) || !text(data.revision)
    || !Array.isArray(data.providers) || !data.providers.every(p => exact(p, ["id", "displayName", "attributes"])
      && text(p.id) && text(p.displayName) && Array.isArray(p.attributes) && p.attributes.every(text))
    || !Array.isArray(data.groups) || !data.groups.every(g => exact(g, ["id", "name", "manualCount"])
      && text(g.id) && text(g.name) && Number.isSafeInteger(g.manualCount) && g.manualCount >= 0)
    || !Array.isArray(data.rules) || !data.rules.every(r =>
      exact(r, ["groupId", "providerId", "exclusiveSet", "match", "conditions"])
      && data.groups.some(g => g.id === r.groupId) && text(r.providerId) && typeof r.exclusiveSet === "string"
      && ["all", "any"].includes(r.match) && Array.isArray(r.conditions) && r.conditions.length > 0
      && r.conditions.length <= 16 && r.conditions.every(validCondition))) throw new Error("identity_groups_invalid");
  return data;
}

export function preview(data: Preview, groups: Configuration["groups"]) {
  const known = (id: string) => groups.some(group => group.id === id);
  if (!exact(data, ["affectedGroupIds", "conflicts"])
    || !Array.isArray(data.affectedGroupIds) || !data.affectedGroupIds.every(known)
    || !Array.isArray(data.conflicts) || !data.conflicts.every(c =>
      exact(c, ["groupId", "reason"]) && known(c.groupId) && reasons.includes(c.reason))) {
    throw new Error("identity_group_preview_invalid");
  }
  return data;
}

export type Field = Omit<Condition, "values"> & { values: string[]; numeric: boolean };
export type Draft = Omit<Rule, "conditions"> & { conditions: Field[] };

export function draft(rule: Rule): Draft {
  return { ...rule, conditions: rule.conditions.map(c => ({
    ...c, values: c.values.map(String), numeric: typeof c.values[0] === "number",
  })) };
}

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
  return result.some(v => typeof v === "number" && !Number.isSafeInteger(v))
    || new Set<string | number>(result).size !== result.length;
}

export function complete(rule: Draft) {
  return rule.groupId && rule.providerId && rule.conditions.every(c =>
    c.attribute && c.values.every(text) && !invalid(c));
}

export function serialize(rule: Draft): Rule {
  return { ...rule, conditions: rule.conditions.map(c => ({
    attribute: c.attribute, operator: c.operator, values: values(c),
  })) };
}
