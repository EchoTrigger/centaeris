import type { z } from "zod";
import * as api from "./IdentityGroups.generated";

// The wire shapes and scalar constraints come from Django. Keep only invariants
// spanning fields, related rows or a collection at this boundary.
function distinct(values: readonly unknown[]) {
  return new Set(values).size === values.length;
}

const validUserId = (id: string) => id.length < 19 || id <= "9223372036854775807";
const attribute = api.AttributeCondition.shape.attribute;
export const sampleValue = api.SampleValue;
export const exclusiveSet = api.RuleAssignment.shape.exclusiveSet;

function validClause({ operator, values }: api.BasicConditionOutput["conditions"][number]) {
  if (values.some(value => typeof value === "string" && (!value.trim() || value.includes("\0")))) return false;
  if (operator === "in") return values.length > 0 && values.length <= 64 && distinct(values);
  return values.length === (operator === "exists" ? 0 : 1);
}

function validRule(rule: api.IdentityRuleOutput) {
  return !rule.name.includes("\0") && distinct(rule.targets.map(t => t.groupId))
    && distinct(rule.excludedUserIds) && rule.excludedUserIds.every(validUserId)
    && (rule.condition.mode !== "basic" || rule.condition.conditions.every(validClause));
}

export const clauseSchema = api.BasicCondition.shape.conditions.element.refine(validClause);
export const ruleSchema = api.IdentityRule.refine(validRule);
export type Impact = api.RuleImpactOutput;

function validImpact(value: Impact) {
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
}

function validRetention({ count, earliest, latest }: api.RetentionOutput) {
  if (!count) return earliest === null && latest === null;
  return earliest !== null && latest !== null && Date.parse(earliest) <= Date.parse(latest);
}

function validSummary(row: api.RuleSummaryOutput) {
  return validRetention(row.retained) && distinct(row.availableActions) && distinct(row.blockedActions.map(item => item.action))
    && row.blockedActions.every(item => !row.availableActions.includes(item.action))
    && distinct(row.candidateTargets.map(t => t.id)) && distinct(row.publishedTargets.map(t => t.id));
}

const previewBody = api.IdentityRulePreviewBody.refine(input => {
  if ("rule" in input && !validRule(input.rule)) return false;
  if (input.intent !== "test" || input.observation.kind !== "sample") return true;
  return input.rule.condition.mode !== "directory"
    && Object.keys(input.observation.sampleAttributes).every(key => attribute.safeParse(key).success);
});

const preview = api.IdentityRulePreview200Response.refine(result => {
  if (result.kind === "impact") return validImpact(result.impact)
    && (result.retention === null || validRetention(result.retention));
  if (result.kind !== "test" || result.result.kind !== "member") return true;
  const { currentEffectiveGroupIds, currentConflictingGroupIds } = result.result;
  return distinct([...currentEffectiveGroupIds, ...currentConflictingGroupIds]);
});

type Errors = Partial<Record<number, typeof api.ErrorResponse | typeof api.RuleChangeError
  | typeof api.IdentityRulePreview400Response>>;
const readErrors: Errors = {
  401: api.IdentityRuleIndex401Response, 403: api.IdentityRuleIndex403Response,
  404: api.IdentityRuleIndex404Response, 500: api.IdentityRuleIndex500Response,
};
const searchErrors: Errors = {
  ...readErrors, 400: api.SearchIdentityRules400Response, 409: api.SearchIdentityRules409Response,
};
const commandErrors: Errors = {
  ...readErrors, 400: api.IdentityRulePreview400Response, 409: api.IdentityRulePreview409Response,
  503: api.IdentityRulePreview503Response,
};

function read<P extends z.ZodType, S extends z.ZodType>(params: P, success: S) {
  return { params, status: 200, success, errors: readErrors } as const;
}

function action<P extends z.ZodType, B extends z.ZodType>(
  params: P, body: B, result: typeof api.ActivateIdentityRule200Response,
) {
  const success = result.refine(item => item.kind === "historical" || validImpact(item.impact));
  return { params, body, status: 200, success, errors: commandErrors } as const;
}

export const operations = {
  identityRuleIndex: read(api.IdentityRuleIndexParams, api.IdentityRuleIndex200Response.refine(
    ({ rules }) => distinct(rules.map(rule => rule.ruleId)) && rules.every(validSummary),
  )),
  identityRuleDetails: read(api.IdentityRuleDetailsParams, api.IdentityRuleDetails200Response.refine(
    ({ summary, candidate, published }) => validSummary(summary) && validRule(candidate) && (!published || validRule(published)),
  )),
  identityRuleOptions: read(api.IdentityRuleOptionsParams, api.IdentityRuleOptions200Response.refine(
    ({ providers, targets }) => distinct(providers.map(p => p.id)) && distinct(targets.map(t => t.id))
      && providers.every(p => distinct(p.attributes) && distinct(p.directoryGroups.map(g => g.id))),
  )),
  identityGroupRules: read(api.IdentityGroupRulesParams, api.IdentityGroupRules200Response.refine(
    ({ links }) => distinct(links.map(row => row.kind === "rule" ? row.summary.ruleId : row.ruleId))
      && links.every(row => validRetention(row.retained) && (row.kind !== "rule" || validSummary(row.summary))),
  )),
  identityMemberRules: read(api.IdentityMemberRulesParams, api.IdentityMemberRules200Response.refine(
    ({ userId, sources }) => validUserId(userId) && distinct(sources.map(s => s.ruleId)),
  )),
  searchIdentityRules: {
    params: api.SearchIdentityRulesParams, body: api.SearchIdentityRulesBody, status: 200,
    success: api.SearchIdentityRules200Response.refine(row => distinct(row.ruleIds)), errors: searchErrors,
  },
  identityRulePreview: {
    params: api.IdentityRulePreviewParams, body: previewBody, status: 200, success: preview, errors: commandErrors,
  },
  createIdentityRule: {
    params: api.CreateIdentityRuleParams, body: api.CreateIdentityRuleBody.refine(row => validRule(row.rule)),
    status: 201, success: api.CreateIdentityRule201Response, errors: commandErrors,
  },
  updateIdentityRule: {
    params: api.UpdateIdentityRuleParams, body: api.UpdateIdentityRuleBody.refine(row => validRule(row.rule)),
    status: 200, success: api.UpdateIdentityRule200Response, errors: commandErrors,
  },
  activateIdentityRule: action(api.ActivateIdentityRuleParams, api.ActivateIdentityRuleBody, api.ActivateIdentityRule200Response),
  deactivateIdentityRule: action(api.DeactivateIdentityRuleParams, api.DeactivateIdentityRuleBody, api.DeactivateIdentityRule200Response),
  revokeIdentityRule: action(api.RevokeIdentityRuleParams, api.RevokeIdentityRuleBody, api.RevokeIdentityRule200Response),
  deleteIdentityRule: action(api.DeleteIdentityRuleParams, api.DeleteIdentityRuleBody, api.DeleteIdentityRule200Response),
  changeIdentityExclusiveSet: action(api.ChangeIdentityExclusiveSetParams, api.ChangeIdentityExclusiveSetBody,
    api.ChangeIdentityExclusiveSet200Response),
} as const;
