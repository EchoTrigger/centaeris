"""Strict public contracts for workspace rule administration."""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app_core.identity_cel_basic import BasicRule
from app_core.identity_contract import AttributePath

from .schema import ErrorResponse, StrictSchema


Key = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f]+$")]
UserId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
Identifier = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
Revision = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ExclusiveSet = Annotated[str, Field(max_length=64, pattern=r"^[^\x00-\x1f]*$")]
SampleText = Annotated[str, Field(max_length=4096)]
SampleList = Annotated[list[SampleText] | list[int], Field(max_length=256)]


class GroupOption(StrictSchema):
    id: str
    name: str


class ProviderFields(StrictSchema):
    id: str
    display_name: str
    attributes: list[str]
    directory_groups: list[GroupOption]


class RetainedRule(StrictSchema):
    rule_id: Identifier
    name: str
    count: int


class RuleTarget(GroupOption):
    manual_count: int
    managed: bool
    exclusive_set: ExclusiveSet
    restricted_count: int
    retained_rules: list[RetainedRule]


class BasicCondition(BasicRule):
    mode: Literal["basic"]


class ExpressionCondition(StrictSchema):
    mode: Literal["advanced"]
    expression: str = Field(min_length=1, max_length=2048, repr=False)


class DirectoryCondition(StrictSchema):
    mode: Literal["directory"]
    directory_group_id: Identifier


class RuleAssignment(StrictSchema):
    group_id: Key
    exclusive_set: ExclusiveSet


class IdentityRule(StrictSchema):
    name: str = Field(min_length=1, max_length=100)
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
    count: int
    earliest: str | None
    latest: str | None


class RuleSummary(StrictSchema):
    rule_id: Identifier
    state: Literal["active", "inactive"]
    version: int
    has_changes: bool
    source_available: bool
    retained: Retention
    rule: IdentityRule


class RuleEditor(StrictSchema):
    revision: Revision
    providers: list[ProviderFields]
    groups: list[RuleTarget]
    rules: list[RuleSummary]


class RuleDetails(StrictSchema):
    revision: Revision
    item: RuleSummary
    published: IdentityRule | None


class ContributingRules(StrictSchema):
    rule_ids: list[Identifier]


class PreviewSave(StrictSchema):
    revision: Revision
    intent: Literal["save"]
    rule_id: Identifier | None = None
    rule: IdentityRule


class PreviewTest(StrictSchema):
    revision: Revision
    intent: Literal["test"]
    rule_id: Identifier | None = None
    rule: IdentityRule
    membership_id: Key | None = None
    sample_attributes: dict[AttributePath, SampleText | int | SampleList] | None = Field(
        default=None, max_length=32, repr=False,
    )

    @model_validator(mode="after")
    def one_observation(self):
        if (self.membership_id is None) == (self.sample_attributes is None) or (
            {"membership_id", "sample_attributes"} <= self.model_fields_set
        ):
            raise ValueError("identity_rule_observation_required")
        return self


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


class RuleConflict(StrictSchema):
    group_id: str
    reason: Literal["manual_members", "restricted_source", "attribute_unavailable", "exclusive_set",
                    "duplicate_rule", "target_limit", "duplicate_name"]


class RuleTestResult(StrictSchema):
    matched: bool | None
    reason: Literal["matched", "not_matched", "missing", "invalid_type", "needs_verification", "directory_unavailable"]
    paused: bool
    excluded: bool
    effective_group_ids: list[str]
    conflicting_group_ids: list[str]
    verified_at: str | None


class ImpactCounts(StrictSchema):
    added: int
    retained: int
    removed: int
    pending: int | None


class GroupImpact(ImpactCounts):
    group_id: Key


class RuleImpact(ImpactCounts):
    members: int
    assignments: int
    conflicts: int
    resolved: int
    independent: int
    groups: list[GroupImpact]


class RulePreview(StrictSchema):
    affected_group_ids: list[str]
    conflicts: list[RuleConflict]
    test: RuleTestResult | None
    impact: RuleImpact | None
    confirmation: str | None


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


class RuleResult(StrictSchema):
    revision: Revision
    rule_id: Identifier | None
    impact: RuleImpact | None


class RuleFieldError(ErrorResponse):
    field: str
