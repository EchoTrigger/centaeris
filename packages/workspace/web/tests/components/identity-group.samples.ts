import type { Impact } from "../../src/routes/IdentityGroupContract";
import type {
  GroupRules, Item, MemberRules, Preview, Rule, RuleDetails, RuleIndex, RuleOptions,
} from "../../src/routes/IdentityGroupRules";

export const endpoint = "/api/workspaces/ws/identity-groups";
export const revision = "1".repeat(64);
export const next = "2".repeat(64);
export const ruleId = "40413199-9c04-467c-92a4-8be50f23a6d9";
export const otherId = "42624736-36c0-4af3-8f3c-40d85da53ab7";
export const directoryGroupId = "79da85e8-7bf8-493a-b2cb-e828627db3a8";
export const member = { membershipId: "m1", userId: "9007199254740993", role: "member", email: "", displayName: "Lee",
  createdAt: "2026-03-09T18:06:13+00:00", identityGroupsPaused: false };
export const rule: Rule = {
  name: "Short ID", providerId: "main", targets: [{ groupId: "g1", exclusiveSet: "category" }], excludedUserIds: [],
  condition: { mode: "basic", match: "all", conditions: [{ attribute: "user", operator: "lengthAtMost", values: [8] }] },
};

export const target = { id: "g1", name: "Target" };
export const item: Item = {
  ruleId, name: rule.name, publishedName: null, state: "inactive", publication: "neverPublished", version: 0,
  source: { id: "main", displayName: "Campus", status: "available" },
  candidateTargets: [target], publishedTargets: [], availableActions: ["test", "edit", "activate", "delete"], blockedActions: [],
  retained: { count: 0, earliest: null, latest: null },
};
export const active: Item = {
  ...item, version: 1, publication: "unchanged", publishedName: rule.name, publishedTargets: [target],
  state: "active", availableActions: ["test", "deactivate"],
};
export const group = { ...target, manualCount: 0, managed: true, exclusiveSet: "category", restrictedCount: 2 };
export const index: RuleIndex = { revision, rules: [item], availableActions: ["create"], blockedActions: [] };
export const details: RuleDetails = { revision, summary: item, candidate: rule, published: null, canChangeProvider: true, directoryGroups: [] };
export const options: RuleOptions = {
  revision, providers: [
    { id: "main", displayName: "Campus", attributes: ["user", "role"], directoryGroups: [] },
    { id: "directory", displayName: "Directory", attributes: [], directoryGroups: [{ id: directoryGroupId, name: "Research" }] },
  ],
  targets: [group, { ...group, id: "g2", name: "Manual", manualCount: 1, managed: false, restrictedCount: 0, exclusiveSet: "" },
    { ...group, id: "g3", name: "Another", managed: false, restrictedCount: 0, exclusiveSet: "" }],
  limits: { targets: 100, exclusions: 100, executions: 512 },
};
export const groupRules: GroupRules = {
  revision, group, links: [], availableActions: ["changeExclusiveSet"], blockedActions: [],
  conflictCount: 0, effectiveCount: 1, conflicts: [],
};
export const contribution: MemberRules["sources"][number] = {
  ruleId, name: active.name, source: active.source, state: "active", availableActions: active.availableActions,
  expiresAt: "2030-03-09T18:06:13Z", exclusionStatus: "deactivateFirst",
};
export const memberRules: MemberRules = {
  revision, groupId: group.id, membershipId: member.membershipId, userId: member.userId, sources: [contribution],
};
export const preview: Preview = { revision, intent: "save", kind: "validation", affectedGroupIds: ["g1"] };
export const observation = { kind: "sample", matched: true, reason: "matched" } as const;
export const testPreview = { revision, intent: "test", kind: "test", result: observation } as const;
export const memberResult = { kind: "member", matched: null, reason: "needs_verification", paused: false, excluded: false,
  currentEffectiveGroupIds: [], currentConflictingGroupIds: [], verifiedAt: null, observedAt: member.createdAt } as const;
export const distribution = { added: 0, retained: 0, removed: 0, reissued: 0 };
export const effective = { gained: 0, lost: 0, unchanged: 0 };
export const metrics = { pending: 0, conflicts: 0, resolved: 0, independent: 0 };
export const row: Impact["groups"][number] = {
  groupId: "g1", name: "Target", relation: "direct", restrictedCount: 0, distribution, effective, ...metrics,
};
export const impact: Impact = { ...metrics, distribution, members: 0, assignments: 0, effectiveMembersChanged: 0, groups: [row] };
export const activation: Impact = { ...impact, pending: null, groups: [{ ...row, pending: null }] };
export const exclusive: Impact = { ...impact, distribution: null, groups: [{ ...row, distribution: null }] };
export const removed = { ...distribution, removed: 3 };
export const revocation: Impact = {
  ...impact, members: 3, assignments: 3, distribution: removed, effectiveMembersChanged: 2, resolved: 1, independent: 1,
  groups: [
    { ...row, name: "教学资料", distribution: removed, effective: { ...effective, lost: 1, unchanged: 1 }, independent: 1 },
    { ...row, groupId: "g3", name: "研究资料", relation: "related", restrictedCount: 2,
      distribution: null, effective: { ...effective, gained: 1 }, resolved: 1 },
  ],
};
export function example(intent: string) {
  if (intent === "changeExclusiveSet") return exclusive;
  if (intent === "activate") return activation;
  if (intent === "revoke") return revocation;
  if (intent === "delete") return { ...impact, groups: [] };
  return impact;
}

export const activationPreview = {
  revision, kind: "impact", intent: "activate", subject: { kind: "rule", ruleId },
  impact: activation, retention: null, confirmation: "confirm-activate", expiresAt: "2030-04-09T18:06:13Z",
} as const;
export const deletionPreview = { ...activationPreview, intent: "delete", retention: item.retained, confirmation: "confirm-delete", impact: example("delete") } as const;
export const receipt = { kind: "saved", revision: next, ruleId } as const;
