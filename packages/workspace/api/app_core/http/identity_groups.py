"""Workspace administration of sign-in rules and restricted library audiences."""
from collections import defaultdict
from hashlib import sha256
import json
from typing import Literal
from uuid import UUID

from django.db import transaction
from django.db.models import Count
from ninja import Router, Status
from pydantic import Field

from app_core.identity import configured_sources, register_provider
from app_core.identity_groups import refresh_directory_groups, revoke_rule_matches
from app_core.identity_mapping import GroupConditions
from app_core.models import (
    DirectoryConnection, DirectoryGroup, IdentityAuditEvent, IdentityGroup, IdentityGroupRule,
    IdentityProviderRegistration, Source, SourceAudience, WorkspaceGroup,
)
from app_core.workspace_access import WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, workspace_membership_for

from .response_schema import COMMON_ERROR_RESPONSES
from .schema import StrictSchema
from .security import session_auth


router = Router(tags=["workspace-members"], by_alias=True)
RULES = "/workspaces/{workspace_id}/identity-groups"
AUDIENCE = "/workspaces/{workspace_id}/sources/{source_id}/audience"


class GroupOption(StrictSchema):
    id: str
    name: str


class ProviderFields(StrictSchema):
    id: str
    display_name: str
    attributes: list[str]
    directory_groups: list[GroupOption]


class RuleTarget(GroupOption):
    manual_count: int


class RuleFields(StrictSchema):
    group_id: str = Field(min_length=1, max_length=64)
    provider_id: str = Field(min_length=1, max_length=64)
    exclusive_set: str = Field(max_length=64, pattern=r"^[^\x00-\x1f]*$")


class AttributeRule(RuleFields, GroupConditions):
    pass


class DirectoryRule(RuleFields):
    directory_group_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")

    def matching_key(self):
        return self.directory_group_id


class RuleUpdate(StrictSchema):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    rules: list[AttributeRule | DirectoryRule] = Field(max_length=512)


class RuleEditor(RuleUpdate):
    providers: list[ProviderFields]
    groups: list[RuleTarget]


class Conflict(StrictSchema):
    group_id: str
    reason: Literal["manual_members", "restricted_source", "attribute_unavailable", "exclusive_set", "duplicate_rule"]


class Preview(StrictSchema):
    affected_group_ids: list[str]
    conflicts: list[Conflict]


class AudienceUpdate(StrictSchema):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    group_ids: list[str] = Field(json_schema_extra={"uniqueItems": True})


class AudienceEditor(AudienceUpdate):
    groups: list[GroupOption]


def _revision(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _admin(request, workspace_id, *, lock=False):
    lookup = locked_workspace_membership_for if lock else workspace_membership_for
    return lookup(request.user, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES)


def _catalog(workspace_id):
    groups = list(WorkspaceGroup.objects.filter(workspace_id=workspace_id, kind="custom")
                  .annotate(manualCount=Count("members")).order_by("pk").values("id", "name", "manualCount"))
    sources = {
        source.provider_id: source for source, _ in configured_sources()
        if source.workspace_ids is None or workspace_id in source.workspace_ids
    }
    directories = defaultdict(list)
    for provider_id, group_id, name in DirectoryGroup.objects.filter(
        connection_id__in=sources, connection__managed=True, deleted_at__isnull=True,
    ).order_by("display_name", "pk").values_list("connection_id", "pk", "display_name"):
        directories[provider_id].append({"id": str(group_id), "name": name})
    rules = IdentityGroupRule.objects.filter(target__group__workspace_id=workspace_id).select_related("target")
    existing = {(rule.target_id, rule.provider_id): rule for rule in rules}
    config = {
        "providers": [
            {"id": key, "displayName": source.display_name, "attributes": sorted(source.allowed_attributes),
             "directoryGroups": directories[key]}
            for key, source in sorted(sources.items()) if source.allowed_attributes or directories[key]
        ],
        "groups": groups,
        "rules": [
            {"groupId": rule.target_id, "providerId": rule.provider_id,
             "exclusiveSet": rule.target.exclusive_set,
             **({"directoryGroupId": str(rule.directory_group_id)} if rule.directory_group_id else rule.conditions)}
            for _, rule in sorted(existing.items())
        ],
    }
    config["revision"] = _revision([config, [str(existing[k].pk) for k in sorted(existing)],
                                    {key: source.revision for key, source in sources.items()}])
    return config, existing, sources, {(pid, option["id"]) for pid, options in directories.items() for option in options}


@router.get(RULES, auth=session_auth, response={200: RuleEditor} | COMMON_ERROR_RESPONSES)
def workspace_identity_groups(request, workspace_id: str):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    return _catalog(workspace_id)[0]


def _diff(payload, current, groups, sources, directories):
    changes, conflicts, targets, desired = set(), set(), {}, {}
    exclusive_rules = {}
    for rule in payload.rules:
        gid = rule.group_id
        key = gid, rule.provider_id
        if key in desired:
            conflicts.add((gid, "duplicate_rule"))
        if groups[gid]:
            conflicts.add((gid, "manual_members"))
        exclusive = rule.exclusive_set.strip()
        if targets.setdefault(gid, exclusive) != exclusive:
            conflicts.add((gid, "exclusive_set"))
        if exclusive:
            signature = rule.provider_id, exclusive, rule.matching_key()
            other = exclusive_rules.setdefault(signature, gid)
            if other != gid:
                conflicts.update(((gid, "exclusive_set"), (other, "exclusive_set")))
        replacement = IdentityGroupRule(target_id=gid, provider_id=rule.provider_id)
        if isinstance(rule, DirectoryRule):
            replacement.directory_group_id = UUID(rule.directory_group_id)
            replacement.conditions = {}
            available = (rule.provider_id, rule.directory_group_id) in directories
        else:
            replacement.conditions = rule.model_dump(include={"match", "conditions"})
            source = sources.get(rule.provider_id)
            available = source and rule.attributes <= source.allowed_attributes
        desired[key] = replacement
        old = current.get(key)
        if (not old or old.conditions != replacement.conditions or old.target.exclusive_set != exclusive
                or old.directory_group_id != replacement.directory_group_id):
            if not available:
                conflicts.add((gid, "attribute_unavailable"))
            changes.add(key)
    changes.update(current.keys() - desired.keys())
    removed = {gid for gid, _ in current} - targets.keys()
    for gid in SourceAudience.objects.filter(group_id__in=removed).values_list("group_id", flat=True):
        conflicts.add((gid, "restricted_source"))
    preview = {
        "affectedGroupIds": sorted({gid for gid, _ in changes}),
        "conflicts": [{"groupId": gid, "reason": reason} for gid, reason in sorted(conflicts)],
    }
    return preview, changes, desired, targets, removed


def _edit(request, workspace_id, payload, *, save):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    if save:
        # Lock providers before the workspace, in the same order as login and directory updates.
        provider_ids = set(IdentityGroupRule.objects.filter(
            target__group__workspace_id=workspace_id,
        ).values_list("provider_id", flat=True))
        provider_ids.update(rule.provider_id for rule in payload.rules)
        list(IdentityProviderRegistration.objects.select_for_update().filter(pk__in=provider_ids).order_by("pk"))
        if not _admin(request, workspace_id, lock=True):
            return Status(404, {"error": "workspace_not_found"})
    config, current, sources, directories = _catalog(workspace_id)
    if payload.revision != config["revision"]:
        return Status(409, {"error": "identity_groups_changed"})
    groups = {g["id"]: g["manualCount"] for g in config["groups"]}
    if any(rule.group_id not in groups for rule in payload.rules):
        return Status(400, {"error": "identity_groups_invalid"})
    preview, changes, desired, targets, removed = _diff(payload, current, groups, sources, directories)
    if not save:
        return preview
    if preview["conflicts"]:
        return Status(409, {"error": "identity_groups_conflict"})
    if not changes:
        return config
    for key in sorted({pid for gid, pid in changes if (gid, pid) in desired}):
        register_provider(sources[key])
    replaced = [current[k].pk for k in changes if k in current]
    revoke_rule_matches(replaced, request.user.pk)
    IdentityGroupRule.objects.filter(pk__in=replaced).delete()
    IdentityGroup.objects.filter(pk__in=removed).delete()
    for gid in preview["affectedGroupIds"]:
        if gid in targets:
            IdentityGroup.objects.update_or_create(group_id=gid, defaults={"exclusive_set": targets[gid]})
    created = IdentityGroupRule.objects.bulk_create([desired[key] for key in sorted(changes) if key in desired])
    directory_rules = defaultdict(set)
    for rule in created:
        if rule.directory_group_id:
            directory_rules[rule.provider_id].add(rule.pk)
    for connection in DirectoryConnection.objects.filter(pk__in=directory_rules):
        refresh_directory_groups(connection, rule_ids=directory_rules[connection.pk], actor_id=request.user.pk)
    updated = _catalog(workspace_id)[0]
    IdentityAuditEvent.objects.bulk_create([
        IdentityAuditEvent(action="identity_group_rules_saved", outcome="success", actor_id=request.user.pk,
                           workspace_id=workspace_id, resource_type="workspace_group", resource_id=gid,
                           revision=updated["revision"])
        for gid in preview["affectedGroupIds"]
    ])
    return updated


@router.post(RULES + "/preview", auth=session_auth, response={200: Preview} | COMMON_ERROR_RESPONSES)
def preview_identity_groups(request, workspace_id: str, payload: RuleUpdate):
    return _edit(request, workspace_id, payload, save=False)


@router.put(RULES, auth=session_auth, response={200: RuleEditor} | COMMON_ERROR_RESPONSES)
@transaction.atomic
def save_identity_groups(request, workspace_id: str, payload: RuleUpdate):
    return _edit(request, workspace_id, payload, save=True)


def _audience(source):
    groups = list(WorkspaceGroup.objects.filter(
        workspace_id=source.workspace_id, kind="custom", identity_group__isnull=False,
    ).order_by("pk").values("id", "name"))
    selected = list(source.audience.order_by("group_id").values_list("group_id", flat=True))
    grants = set(source.grants.values_list("workspaceGroup_id", flat=True))
    revision = _revision([source.pk, groups, selected, sorted(grants)])
    return {"groups": groups, "groupIds": selected, "revision": revision}, grants


@router.get(AUDIENCE, auth=session_auth, response={200: AudienceEditor} | COMMON_ERROR_RESPONSES)
def source_audience(request, workspace_id: str, source_id: str):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "source_not_found"})
    source = Source.objects.filter(pk=source_id, workspace_id=workspace_id).exclude(status="deleted").first()
    if not source:
        return Status(404, {"error": "source_not_found"})
    return _audience(source)[0]


@router.put(AUDIENCE, auth=session_auth, response={200: AudienceEditor} | COMMON_ERROR_RESPONSES)
@transaction.atomic
def save_source_audience(request, workspace_id: str, source_id: str, payload: AudienceUpdate):
    if not _admin(request, workspace_id, lock=True):
        return Status(404, {"error": "source_not_found"})
    source = Source.objects.select_for_update().filter(pk=source_id, workspace_id=workspace_id).exclude(
        status="deleted",
    ).first()
    if not source:
        return Status(404, {"error": "source_not_found"})
    config, grants = _audience(source)
    if payload.revision != config["revision"]:
        return Status(409, {"error": "source_audience_changed"})
    desired = set(payload.group_ids)
    if len(desired) != len(payload.group_ids) or not desired <= {g["id"] for g in config["groups"]}:
        return Status(400, {"error": "source_audience_invalid"})
    if desired and not grants <= desired:
        return Status(409, {"error": "source_audience_conflict"})
    existing = set(config["groupIds"])
    if desired == existing:
        return config
    source.audience.filter(group_id__in=existing - desired).delete()
    SourceAudience.objects.bulk_create([SourceAudience(source=source, group_id=gid) for gid in desired - existing])
    updated = _audience(source)[0]
    IdentityAuditEvent.objects.create(action="source_audience_saved", outcome="success", actor_id=request.user.pk,
                                      workspace_id=workspace_id, resource_type="source", resource_id=source.pk,
                                      revision=updated["revision"])
    return updated
