"""Strict public contracts for workspace rule administration."""
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, field_validator, model_validator

from app_core.identity_cel_basic import BasicRule
from app_core.identity_contract import AttributePath
from app_core.identity_mapping import Code

from .schema import ErrorResponse, StrictSchema


Key = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f]+$")]
UserId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
Identifier = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
Revision = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ExclusiveSet = Annotated[str, Field(max_length=64, pattern=r"^[^\x00-\x1f]*$")]
Count = Annotated[int, Field(ge=0, le=9_007_199_254_740_991)]
Timestamp = Annotated[str, Field(json_schema_extra={"format": "date-time"})]
SampleText = Annotated[str, Field(max_length=4096)]
_ATTRIBUTE_PATHS = TypeAdapter(list[AttributePath])
type SampleValue = (
    SampleText | Code
    | Annotated[list[SampleText], Field(max_length=256)]
    | Annotated[list[Code], Field(max_length=256)]
)


class GroupOption(StrictSchema):
    id: Key
    name: str = Field(pattern=r"\S")


class ProviderFields(StrictSchema):
    id: Key
    display_name: str = Field(pattern=r"\S")
    attributes: list[AttributePath]
    directory_groups: list[GroupOption]


class RuleTarget(GroupOption):
    manual_count: Count
    managed: bool
    exclusive_set: ExclusiveSet
    restricted_count: Count


class BasicCondition(BasicRule):
    mode: Literal["basic"]


class ExpressionCondition(StrictSchema):
    mode: Literal["advanced"]
    expression: str = Field(min_length=1, max_length=2048, pattern=r"\S", repr=False)


class DirectoryCondition(StrictSchema):
    mode: Literal["directory"]
    directory_group_id: Identifier


class RuleAssignment(StrictSchema):
    group_id: Key
    exclusive_set: ExclusiveSet


class IdentityRule(StrictSchema):
    name: str = Field(min_length=1, max_length=100, pattern=r"\S")
    provider_id: Key
    condition: BasicCondition | ExpressionCondition | DirectoryCondition = Field(discriminator="mode")
    targets: list[RuleAssignment] = Field(min_length=1, max_length=100)
    excluded_user_ids: list[UserId] = Field(max_length=100)

    @model_validator(mode="after")
    def distinct_ids(self):
        if (len({target.group_id for target in self.targets}) != len(self.targets)
                or len(set(self.excluded_user_ids)) != len(self.excluded_user_ids)
                or any(int(key) >= 2**63 for key in self.excluded_user_ids)):
            raise ValueError("invalid_identity_rule_ids")
        return self


class Retention(StrictSchema):
    count: Count
    earliest: Timestamp | None
    latest: Timestamp | None


class PreviewSave(StrictSchema):
    revision: Revision
    intent: Literal["save"]
    rule_id: Identifier | None = None
    rule: IdentityRule


class SampleObservation(StrictSchema):
    kind: Literal["sample"]
    sample_attributes: dict[str, SampleValue] = Field(
        max_length=32, repr=False, json_schema_extra={"propertyNames": TypeAdapter(AttributePath).json_schema()},
    )

    # Use propertyNames and additionalProperties so validators also reject a
    # key that does not match the attribute path pattern.
    @field_validator("sample_attributes")
    @classmethod
    def valid_paths(cls, sample):
        _ATTRIBUTE_PATHS.validate_python(list(sample))
        return sample


class MemberObservation(StrictSchema):
    kind: Literal["member"]
    membership_id: Key


class PreviewTest(StrictSchema):
    revision: Revision
    intent: Literal["test"]
    rule_id: Identifier | None = None
    rule: IdentityRule
    observation: SampleObservation | MemberObservation = Field(discriminator="kind")


class PreviewAction(StrictSchema):
    revision: Revision
    intent: Literal["activate", "deactivate", "revoke"]
    rule_id: Identifier


class PreviewDelete(StrictSchema):
    revision: Revision
    intent: Literal["delete"]
    rule_id: Identifier
    remove_assignments: bool


class PreviewExclusiveSet(StrictSchema):
    revision: Revision
    intent: Literal["changeExclusiveSet"]
    group_id: Key
    exclusive_set: ExclusiveSet


PreviewRequest = Annotated[
    PreviewSave | PreviewTest | PreviewAction | PreviewDelete | PreviewExclusiveSet,
    Field(discriminator="intent"),
]


class FieldIssue(StrictSchema):
    scope: Literal["field"]
    field: Literal["rule.name", "rule.providerId", "rule.condition"]
    reason: Literal["duplicate_name", "attribute_unavailable"]


class TargetIssue(StrictSchema):
    scope: Literal["target"]
    group_id: Key
    reason: Literal["manual_members", "restricted_source", "exclusive_set", "duplicate_rule"]


class WorkspaceIssue(StrictSchema):
    scope: Literal["workspace"]
    reason: Literal["target_limit"]
    limit: Count
    current: Count
    requested: Count


class RuleIssue(StrictSchema):
    scope: Literal["rule"]
    rule_id: Identifier
    reason: Literal["provider_locked", "invalid_state"]


Issue = Annotated[FieldIssue | TargetIssue | WorkspaceIssue | RuleIssue, Field(discriminator="scope")]


class SampleResult(StrictSchema):
    kind: Literal["sample"]
    matched: bool
    reason: Literal["matched", "not_matched", "missing", "invalid_type"]


class MemberResult(StrictSchema):
    kind: Literal["member"]
    matched: bool | None
    reason: Literal["matched", "not_matched", "needs_verification", "directory_unavailable"]
    paused: bool
    excluded: bool
    current_effective_group_ids: list[Key]
    current_conflicting_group_ids: list[Key]
    observed_at: Timestamp
    verified_at: Timestamp | None

    @model_validator(mode="after")
    def disjoint_groups(self):
        if set(self.current_effective_group_ids).intersection(self.current_conflicting_group_ids):
            raise ValueError("inconsistent_member_groups")
        return self


class AssignmentChanges(StrictSchema):
    added: Count
    removed: Count
    retained: Count
    reissued: Count

    @model_validator(mode="after")
    def reissued_subset(self):
        if self.reissued > min(self.added, self.removed):
            raise ValueError("invalid_reissued_assignments")
        return self


class EffectiveChanges(StrictSchema):
    gained: Count
    lost: Count
    unchanged: Count


class ImpactCounts(StrictSchema):
    distribution: AssignmentChanges | None
    pending: Count | None
    conflicts: Count
    resolved: Count
    independent: Count


class GroupImpact(ImpactCounts):
    group_id: Key
    name: str = Field(min_length=1, max_length=160)
    relation: Literal["direct", "related"]
    restricted_count: Count
    effective: EffectiveChanges

    @model_validator(mode="after")
    def valid_subsets(self):
        if self.resolved > self.effective.gained or self.independent > self.effective.unchanged:
            raise ValueError("invalid_effective_impact")
        if self.distribution is None and (self.pending != 0 or self.independent):
            raise ValueError("invalid_unassigned_impact")
        return self


class RuleImpact(ImpactCounts):
    members: Count
    assignments: Count
    effective_members_changed: Count
    groups: list[GroupImpact]

    @model_validator(mode="after")
    def valid_groups(self):
        if len({g.group_id for g in self.groups}) != len(self.groups):
            raise ValueError("duplicate_group_impact")
        if any((g.distribution is not None) != (self.distribution is not None and g.relation == "direct")
               for g in self.groups):
            raise ValueError("invalid_group_distribution")
        if self.distribution is None:
            if self.assignments or self.members or sum(g.relation == "direct" for g in self.groups) != 1:
                raise ValueError("invalid_exclusive_impact")
        else:
            totals = self.distribution
            if self.assignments != totals.added + totals.removed + totals.retained - totals.reissued:
                raise ValueError("invalid_assignment_count")
            if self.members > self.assignments or not self.members and self.assignments:
                raise ValueError("invalid_member_count")
            for field in AssignmentChanges.model_fields:
                if sum(getattr(g.distribution, field) for g in self.groups if g.distribution) != getattr(totals, field):
                    raise ValueError("invalid_distribution_total")
        if (self.pending is None) != any(g.pending is None for g in self.groups):
            raise ValueError("invalid_pending_scope")
        return self


# The old envelope has no per-group eligibility deltas. Only persisted receipts may use it.
class HistoricalCounts(StrictSchema):
    added: Count
    retained: Count
    removed: Count
    pending: Count | None


class HistoricalGroupImpact(HistoricalCounts):
    group_id: Key


class HistoricalImpact(HistoricalCounts):
    members: Count
    assignments: Count
    conflicts: Count
    resolved: Count
    independent: Count
    groups: list[HistoricalGroupImpact]


class HistoricalRuleResult(StrictSchema):
    kind: Literal["historical"]
    revision: Revision
    rule_id: Identifier | None
    action: Literal["create", "update", "activate", "deactivate", "revoke", "delete", "changeExclusiveSet"]
    request_id: Identifier
    historical_impact: HistoricalImpact | None


class RuleSubject(StrictSchema):
    kind: Literal["rule"]
    rule_id: Identifier


class GroupSubject(StrictSchema):
    kind: Literal["group"]
    group_id: Key


ImpactSubject = Annotated[RuleSubject | GroupSubject, Field(discriminator="kind")]
ImpactIntent = Literal["activate", "deactivate", "revoke", "delete", "changeExclusiveSet"]


class ValidationPreview(StrictSchema):
    kind: Literal["validation"]
    intent: Literal["save"]
    revision: Revision
    affected_group_ids: list[Key]


class TestPreview(StrictSchema):
    kind: Literal["test"]
    intent: Literal["test"]
    revision: Revision
    result: SampleResult | MemberResult = Field(discriminator="kind")


class ImpactPreview(StrictSchema):
    kind: Literal["impact"]
    intent: ImpactIntent
    subject: ImpactSubject
    revision: Revision
    impact: RuleImpact
    retention: Retention | None
    confirmation: str = Field(min_length=1, max_length=2048, repr=False)
    expires_at: Timestamp


class ConflictPreview(StrictSchema):
    kind: Literal["conflict"]
    intent: Literal["save", "test", "activate", "deactivate", "revoke", "delete", "changeExclusiveSet"]
    revision: Revision
    issues: list[Issue] = Field(min_length=1)


RulePreview = Annotated[
    ValidationPreview | TestPreview | ImpactPreview | ConflictPreview, Field(discriminator="kind"),
]


class RuleWrite(StrictSchema):
    revision: Revision
    request_id: Identifier


class SaveRule(RuleWrite):
    rule: IdentityRule


class RuleAction(RuleWrite):
    confirmation: str = Field(min_length=1, max_length=2048, repr=False)


class DeleteRule(RuleAction):
    remove_assignments: bool


class ChangeExclusiveSet(RuleAction):
    exclusive_set: ExclusiveSet


class SavedRule(StrictSchema):
    kind: Literal["saved"]
    rule_id: Identifier
    revision: Revision
    request_id: Identifier


class AppliedRule(StrictSchema):
    kind: Literal["applied"]
    intent: ImpactIntent
    subject: ImpactSubject
    revision: Revision
    request_id: Identifier
    impact: RuleImpact


class RuleFieldError(ErrorResponse):
    field: Literal["rule.condition.expression"]


class RuleChangeError(ErrorResponse):
    reason: Literal["revisionChanged", "confirmationExpired", "impactChanged", "invalidState", "requestIdReused"]
