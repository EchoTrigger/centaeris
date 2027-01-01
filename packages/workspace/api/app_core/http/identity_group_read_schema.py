"""Strict read contracts for rule administration, group links and effective sources."""
from typing import Annotated, Literal

from pydantic import Field

from .identity_group_schema import (
    Count, GroupOption, Identifier, IdentityRule, Key, ProviderFields, Retention, Revision, RuleTarget, Timestamp, UserId,
)
from .schema import StrictSchema


RuleActionName = Literal["edit", "test", "activate", "deactivate", "revoke", "delete"]
RuleName = Annotated[str, Field(min_length=1, max_length=100, pattern=r"\S")]


class RuleSource(StrictSchema):
    id: Key
    display_name: str = Field(min_length=1)
    status: Literal["available", "providerUnavailable", "attributeUnavailable", "directoryUnavailable"]


class BlockedRuleAction(StrictSchema):
    action: Literal["edit", "test", "activate"]
    reason: Literal["providerUnavailable", "attributeUnavailable", "directoryUnavailable"]


class RuleSummary(StrictSchema):
    rule_id: Identifier
    name: RuleName
    published_name: RuleName | None
    state: Literal["active", "inactive"]
    version: Count
    publication: Literal["neverPublished", "unchanged", "changed"]
    source: RuleSource
    candidate_targets: list[GroupOption]
    published_targets: list[GroupOption]
    retained: Retention
    available_actions: list[RuleActionName]
    blocked_actions: list[BlockedRuleAction]


class BlockedCreation(StrictSchema):
    action: Literal["create"]
    reason: Literal["providerUnavailable", "manualMembers"]


class RuleIndex(StrictSchema):
    revision: Revision
    rules: list[RuleSummary]
    available_actions: list[Literal["create"]]
    blocked_actions: list[BlockedCreation]


class RuleSearch(StrictSchema):
    revision: Revision
    query: str = Field(min_length=1, max_length=2048, pattern=r"\S", repr=False)


class RuleSearchResult(StrictSchema):
    revision: Revision
    rule_ids: list[Identifier]


class RuleDetails(StrictSchema):
    revision: Revision
    summary: RuleSummary
    candidate: IdentityRule
    published: IdentityRule | None
    can_change_provider: bool
    directory_groups: list[GroupOption]


class RuleLimits(StrictSchema):
    targets: Literal[100]
    exclusions: Literal[100]
    executions: Literal[512]


class RuleOptions(StrictSchema):
    revision: Revision
    providers: list[ProviderFields]
    targets: list[RuleTarget]
    limits: RuleLimits


class GroupRuleLink(StrictSchema):
    kind: Literal["rule"]
    summary: RuleSummary
    relations: list[Literal["candidateTarget", "publishedTarget", "retainedAssignment"]] = Field(min_length=1)
    retained: Retention


class DeletedRetention(StrictSchema):
    kind: Literal["deletedRetention"]
    rule_id: Identifier
    name: RuleName
    retained: Retention
    available_actions: list[Literal["revoke"]]


class PublishedRule(StrictSchema):
    rule_id: Identifier
    name: RuleName


class ConflictingGroup(StrictSchema):
    group: GroupOption
    rules: list[PublishedRule]


class GroupRules(StrictSchema):
    revision: Revision
    group: RuleTarget
    available_actions: list[Literal["create", "changeExclusiveSet"]]
    blocked_actions: list[BlockedCreation]
    links: list[Annotated[GroupRuleLink | DeletedRetention, Field(discriminator="kind")]]
    effective_count: Count
    conflict_count: Count
    conflicts: list[ConflictingGroup]


class MemberSource(PublishedRule):
    source: RuleSource
    state: Literal["active", "inactive", "deletedRetention"]
    expires_at: Timestamp
    available_actions: list[RuleActionName]
    exclusion_status: Literal["available", "excluded", "limitReached", "deactivateFirst", "unavailable"]


class MemberRules(StrictSchema):
    revision: Revision
    group_id: Key
    membership_id: Key
    user_id: UserId
    sources: list[MemberSource]
