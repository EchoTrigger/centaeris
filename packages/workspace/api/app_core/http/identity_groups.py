"""Workspace administration of sign-in rules and restricted library audiences."""
from collections import defaultdict
from hashlib import sha256
import json
from typing import Literal
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Prefetch
from django.db.models.functions import Now
from ninja import Body, Router, Status
from pydantic import Field

from app_core.identity import configured_sources, register_provider
from app_core.identity_cel_contract import CelInvalid, CelUnavailable
from app_core.identity_cel_runtime import evaluate_rules
from app_core.identity_contract import SsoRejected, VerifiedIdentity, attribute_value
from app_core.identity_groups import refresh_directory_groups, revoke_rule_matches
from app_core.identity_mapping import Code, GroupConditions
from app_core.models import (
    DirectoryConnection, DirectoryGroup, IdentityAuditEvent, IdentityGroup, IdentityGroupPolicy, IdentityGroupRule,
    IdentityGroupVerification, IdentityProviderRegistration, Source, SourceAudience, WorkspaceGroup, WorkspaceMembership,
)
from app_core.workspace_access import WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, workspace_membership_for

from .query import valid_query_fields
from .response_schema import COMMON_ERROR_RESPONSES
from .schema import StrictSchema
from .security import session_auth


router = Router(tags=["workspace-members"], by_alias=True)
RULES = "/workspaces/{workspace_id}/identity-groups"
ITEM = RULES + "/rules/{rule_id}"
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


class Assignment(StrictSchema):
    group_id: str = Field(min_length=1, max_length=64)
    exclusive_set: str = Field(max_length=64, pattern=r"^[^\x00-\x1f]*$")


class BasicCondition(StrictSchema, GroupConditions):
    kind: Literal["basic"]


class CelCondition(StrictSchema):
    kind: Literal["cel"]
    expression: str = Field(min_length=1, max_length=2048)


class DirectoryCondition(StrictSchema):
    kind: Literal["directory"]
    directory_group_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


class RuleFields(StrictSchema):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f]+$")
    provider_id: str = Field(min_length=1, max_length=64)
    condition: BasicCondition | CelCondition | DirectoryCondition = Field(discriminator="kind")
    targets: list[Assignment] = Field(min_length=1, max_length=100)
    excluded_user_ids: list[str] = Field(max_length=100, json_schema_extra={"uniqueItems": True})


class RuleRevision(StrictSchema):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class RuleUpdate(RuleRevision, RuleFields):
    pass


class RuleId(StrictSchema):
    id: str


class RuleEntry(RuleFields, RuleId):
    status: Literal["active", "inactive"]
    actions: list[Literal["view", "edit", "activate", "deactivate", "delete"]]


class RuleEditor(RuleRevision):
    providers: list[ProviderFields]
    groups: list[RuleTarget]
    rules: list[RuleEntry]


class AttributePreview(StrictSchema):
    provider_id: str = Field(min_length=1, max_length=64)
    condition: BasicCondition | CelCondition = Field(discriminator="kind")
    attributes: dict[str, str | Code | list[str] | list[Code] | bool | None] = Field(max_length=32)


class DirectoryPreview(StrictSchema):
    provider_id: str = Field(min_length=1, max_length=64)
    condition: DirectoryCondition
    user_id: str


class PreviewResult(StrictSchema):
    result: Literal["matched", "notMatched", "unknown"]


class RuleConflict(StrictSchema):
    error: str
    group_id: str | None = None


RULE_ERRORS = COMMON_ERROR_RESPONSES | {409: RuleConflict}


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


def _sources(workspace_id):
    return {
        source.provider_id: source for source, _ in configured_sources()
        if source.workspace_ids is None or workspace_id in source.workspace_ids
    }


def _entry(policy):
    edges = list(policy.rules.all())
    first = edges[0]
    if first.directory_group_id:
        condition = {"kind": "directory", "directoryGroupId": str(first.directory_group_id)}
    else:
        kind = "cel" if "expression" in policy.conditions else "basic"
        condition = {"kind": kind, **policy.conditions}
    return RuleEntry.model_validate({
        "id": str(policy.pk), "name": policy.name, "providerId": first.provider_id,
        "condition": condition,
        "targets": [{"groupId": row.target_id, "exclusiveSet": row.target.exclusive_set} for row in edges],
        "excludedUserIds": [str(user.pk) for user in policy.excluded_users.all()],
        "status": "active" if policy.enabled else "inactive",
        "actions": ["view", "deactivate"] if policy.enabled else ["edit", "activate", "delete"],
    })


def _catalog(workspace_id):
    groups = list(WorkspaceGroup.objects.filter(workspace_id=workspace_id, kind="custom")
                  .annotate(manualCount=Count("members")).order_by("pk").values("id", "name", "manualCount"))
    sources = _sources(workspace_id)
    directories = defaultdict(list)
    for provider_id, group_id, name in DirectoryGroup.objects.filter(
        connection_id__in=sources, connection__managed=True, deleted_at__isnull=True,
    ).order_by("display_name", "pk").values_list("connection_id", "pk", "display_name"):
        directories[provider_id].append({"id": str(group_id), "name": name})
    policies = IdentityGroupPolicy.objects.filter(workspace_id=workspace_id).prefetch_related(
        Prefetch("rules", queryset=IdentityGroupRule.objects.select_related("target").order_by("target_id")),
        Prefetch("excluded_users", queryset=get_user_model().objects.only("pk").order_by("pk")),
    ).order_by("pk")
    current = {str(policy.pk): policy for policy in policies if policy.rules.all()}
    config = {
        "providers": [
            {"id": key, "displayName": source.display_name, "attributes": sorted(source.allowed_attributes),
             "directoryGroups": directories[key]}
            for key, source in sorted(sources.items()) if source.allowed_attributes or directories[key]
        ],
        "groups": groups,
        "rules": [_entry(policy).model_dump(by_alias=True) for policy in current.values()],
    }
    config["revision"] = _revision([
        config, [str(row.pk) for policy in current.values() for row in policy.rules.all()],
        {key: source.revision for key, source in sources.items()},
    ])
    return config, current, sources


def _conflict(reason, group_id=None):
    return Status(409, {"error": "identity_group_" + reason, "groupId": group_id})


def _valid_users(workspace_id, ids):
    if not ids:
        return True
    if any(not uid.isascii() or not uid.isdigit() or len(uid) > 19
           or uid.startswith("0") or int(uid) >= 2**63 for uid in ids):
        return False
    return WorkspaceMembership.objects.filter(workspace_id=workspace_id, user_id__in=ids).count() == len(ids)


def _evaluate(source, condition, attributes):
    if not source or not attributes.keys() <= source.allowed_attributes:
        return _conflict("attribute_unavailable")
    if isinstance(condition, BasicCondition):
        if not condition.attributes <= source.allowed_attributes:
            return _conflict("attribute_unavailable")
        rule = GroupConditions.model_validate(condition.model_dump(exclude={"kind"}))
    else:
        rule = condition.expression
    values, invalid = [], set()
    for name, raw in attributes.items():
        value = attribute_value(raw)
        if value is None:
            invalid.add(name)
        else:
            values.append((name, value))
    sample = VerifiedIdentity(source.provider_id, "", "", frozenset(), tuple(values),
                              invalid_attributes=frozenset(invalid))
    try:
        return evaluate_rules((rule,), sample, source)[0]
    except CelInvalid:
        return Status(400, {"error": "identity_group_expression_invalid"})
    except CelUnavailable:
        return Status(503, {"error": "identity_group_evaluator_unavailable"})


def _preview(workspace_id, payload):
    source = _sources(workspace_id).get(payload.provider_id)
    if isinstance(payload, AttributePreview):
        match = _evaluate(source, payload.condition, payload.attributes)
        if isinstance(match, Status):
            return match
    else:
        if not _valid_users(workspace_id, [payload.user_id]):
            return Status(400, {"error": "identity_group_user_invalid"})
        group_id = payload.condition.directory_group_id
        if not source or not DirectoryGroup.objects.filter(
            pk=group_id, connection_id=source.provider_id, connection__managed=True, deleted_at__isnull=True,
        ).exists():
            return _conflict("attribute_unavailable")
        verified = IdentityGroupVerification.objects.filter(
            membership__workspace_id=workspace_id, membership__user_id=payload.user_id,
            membership__suspended_at__isnull=True, identity__user_id=payload.user_id,
            identity__provider_id=source.provider_id, identity__provider_fingerprint=source.fingerprint,
            revision_id=source.revision, revision__provider_id=source.provider_id,
            revision__provider__enabled=True, revision__provider__active_revision=source.revision,
            access_revision=F("revision__provider__access_revision"),
            expires_at__gt=Now(), directory_verified=True,
            identity__directory_user__connection_id=source.provider_id,
            identity__directory_user__linked_user_id=payload.user_id,
            identity__directory_user__deleted_at__isnull=True, identity__directory_user__active=True,
        )
        match = verified.annotate(in_group=Exists(DirectoryGroup.objects.filter(
            pk=group_id, connection_id=source.provider_id, connection__managed=True, deleted_at__isnull=True,
            members__identity_id=OuterRef("identity_id"),
        ))).values_list("in_group", flat=True).first()
        if match is None:
            return {"result": "unknown"}
    return {"result": "matched" if match else "notMatched"}


def _matching_key(condition):
    if isinstance(condition, BasicCondition):
        return condition.matching_key()
    if isinstance(condition, CelCondition):
        return "cel", condition.expression
    return "directory", condition.directory_group_id


def _diff(workspace_id, config, policy, fields):
    groups = {group["id"]: group["manualCount"] for group in config["groups"]}
    rules = [RuleEntry.model_validate(item) for item in config["rules"]
             if not policy or item["id"] != str(policy.pk)]
    if fields:
        if not fields.name.strip() or any(target.group_id not in groups for target in fields.targets):
            return Status(400, {"error": "identity_groups_invalid"})
        if not _valid_users(workspace_id, fields.excluded_user_ids):
            return Status(400, {"error": "identity_group_user_invalid"})
        rules.append(fields)
    assigned, targets, exclusive_rules = set(), {}, {}
    for rule in rules:
        match = _matching_key(rule.condition)
        for target in rule.targets:
            gid, exclusive = target.group_id, target.exclusive_set.strip()
            key = gid, rule.provider_id
            if key in assigned:
                return _conflict("duplicate_rule", gid)
            assigned.add(key)
            if groups[gid]:
                return _conflict("manual_members", gid)
            if targets.setdefault(gid, exclusive) != exclusive:
                return _conflict("exclusive_set", gid)
            if exclusive and exclusive_rules.setdefault((rule.provider_id, exclusive, match), gid) != gid:
                return _conflict("exclusive_set", gid)
    if len(assigned) > 512:
        return _conflict("limit")
    removed = {row.target_id for row in policy.rules.all()} - targets.keys() if policy else set()
    restricted = SourceAudience.objects.filter(group_id__in=removed).values_list("group_id", flat=True).first()
    if restricted:
        return _conflict("restricted_source", restricted)
    return removed


def _save(workspace_id, policy, fields, actor_id):
    directory = isinstance(fields.condition, DirectoryCondition)
    directory_id = UUID(fields.condition.directory_group_id) if directory else None
    conditions = {} if directory else fields.condition.model_dump(exclude={"kind"})
    targets = {target.group_id: target.exclusive_set.strip() for target in fields.targets}
    retained, replaced = [], []
    if policy:
        for row in policy.rules.all():
            if (policy.conditions == conditions and row.provider_id == fields.provider_id
                    and row.directory_group_id == directory_id
                    and targets.get(row.target_id) == row.target.exclusive_set):
                retained.append(row.pk)
                del targets[row.target_id]
            else:
                replaced.append(row.pk)
        if replaced:
            revoke_rule_matches(replaced, actor_id)
            IdentityGroupRule.objects.filter(pk__in=replaced).delete()
        new_exclusions = set(fields.excluded_user_ids) - {str(user.pk) for user in policy.excluded_users.all()}
        if retained and new_exclusions:
            revoke_rule_matches(retained, actor_id, user_ids=new_exclusions)
    else:
        policy = IdentityGroupPolicy(workspace_id=workspace_id)
    policy.name = fields.name.strip()
    policy.conditions = conditions
    policy.save()
    policy.excluded_users.set(fields.excluded_user_ids)
    for gid, exclusive in targets.items():
        IdentityGroup.objects.update_or_create(group_id=gid, defaults={"exclusive_set": exclusive})
    IdentityGroupRule.objects.bulk_create([
        IdentityGroupRule(policy=policy, provider_id=fields.provider_id, target_id=gid, directory_group_id=directory_id)
        for gid in targets
    ])
    return str(policy.pk)


def _write(request, workspace_id, action, revision, rule_id=None, fields=None):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    if action != "delete" and request.GET:
        return Status(400, {"error": "identity_groups_invalid"})
    config, policies, sources = _catalog(workspace_id)
    if revision != config["revision"]:
        return Status(409, {"error": "identity_groups_changed"})
    provider_ids = set()
    if rule_id is not None:
        if rule_id not in policies:
            return Status(404, {"error": "identity_rule_not_found"})
        previous = _entry(policies[rule_id])
        if action not in previous.actions:
            return Status(409, {"error": "identity_rule_state"})
        provider_ids.add(previous.provider_id)
        if action == "activate":
            fields = previous
    if fields:
        if fields.provider_id not in sources:
            return _conflict("attribute_unavailable")
        provider_ids.add(fields.provider_id)
        if not isinstance(fields.condition, DirectoryCondition):
            # Use the isolated compiler before taking any database write locks.
            result = _evaluate(sources[fields.provider_id], fields.condition, {})
            if isinstance(result, Status):
                return result

    with transaction.atomic():
        # Login and directory writes lock providers before the workspace.
        list(IdentityProviderRegistration.objects.select_for_update().filter(pk__in=provider_ids).order_by("pk"))
        if not _admin(request, workspace_id, lock=True):
            return Status(404, {"error": "workspace_not_found"})
        config, policies, sources = _catalog(workspace_id)
        if revision != config["revision"]:
            return Status(409, {"error": "identity_groups_changed"})
        policy = policies.get(rule_id)
        if rule_id is not None and (not policy or action not in _entry(policy).actions):
            return Status(409, {"error": "identity_rule_state"})
        removed = set()
        if action != "deactivate":
            removed = _diff(workspace_id, config, policy, fields)
            if isinstance(removed, Status):
                return removed
        if fields:
            source = sources.get(fields.provider_id)
            if not source:
                return _conflict("attribute_unavailable")
            if isinstance(fields.condition, DirectoryCondition) and not DirectoryGroup.objects.filter(
                pk=fields.condition.directory_group_id, connection_id=source.provider_id,
                connection__managed=True, deleted_at__isnull=True,
            ).exists():
                return _conflict("attribute_unavailable")
            try:
                register_provider(source)
            except SsoRejected:
                return Status(409, {"error": "identity_groups_changed"})

        actor_id = request.user.pk
        if action in {"create", "edit"}:
            rule_id = _save(workspace_id, policy, fields, actor_id)
            audit = "identity_group_rules_saved"
        elif action == "delete":
            revoke_rule_matches([row.pk for row in policy.rules.all()], actor_id)
            policy.delete()
            audit = "identity_group_deleted"
        else:
            policy.enabled = action == "activate"
            policy.save(update_fields=["enabled"])
            if policy.enabled and isinstance(fields.condition, DirectoryCondition):
                connection = DirectoryConnection.objects.get(pk=fields.provider_id)
                refresh_directory_groups(connection, rule_ids=[row.pk for row in policy.rules.all()], actor_id=actor_id)
            audit = "identity_group_activated" if policy.enabled else "identity_group_deactivated"
        if removed:
            IdentityGroup.objects.filter(pk__in=removed).delete()
        IdentityAuditEvent.objects.create(
            action=audit, outcome="success", actor_id=actor_id, workspace_id=workspace_id,
            resource_type="identity_group_policy", resource_id=rule_id, revision=_catalog(workspace_id)[0]["revision"],
        )
    if action in {"create", "edit"}:
        return Status(201 if action == "create" else 200, {"id": rule_id})
    return Status(204, None)


@router.get(RULES, auth=session_auth, operation_id="listIdentityRules", response={200: RuleEditor} | RULE_ERRORS)
def workspace_identity_groups(request, workspace_id: str):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    if request.GET:
        return Status(400, {"error": "identity_groups_invalid"})
    return _catalog(workspace_id)[0]


@router.post(RULES + "/preview", auth=session_auth, operation_id="previewIdentityRule",
             response={200: PreviewResult} | RULE_ERRORS)
def preview_identity_groups(request, workspace_id: str, payload: AttributePreview | DirectoryPreview = Body(...)):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    if request.GET:
        return Status(400, {"error": "identity_groups_invalid"})
    return _preview(workspace_id, payload)


@router.post(RULES + "/rules", auth=session_auth, operation_id="createIdentityRule",
             response={201: RuleId} | RULE_ERRORS)
def create_identity_rule(request, workspace_id: str, payload: RuleUpdate):
    return _write(request, workspace_id, "create", payload.revision, fields=payload)


@router.put(ITEM, auth=session_auth, operation_id="updateIdentityRule", response={200: RuleId} | RULE_ERRORS)
def update_identity_rule(request, workspace_id: str, rule_id: str, payload: RuleUpdate):
    return _write(request, workspace_id, "edit", payload.revision, rule_id, payload)


@router.post(ITEM + "/activate", auth=session_auth, operation_id="activateIdentityRule",
             response={204: None} | RULE_ERRORS)
def activate_identity_rule(request, workspace_id: str, rule_id: str, payload: RuleRevision):
    return _write(request, workspace_id, "activate", payload.revision, rule_id)


@router.post(ITEM + "/deactivate", auth=session_auth, operation_id="deactivateIdentityRule",
             response={204: None} | RULE_ERRORS)
def deactivate_identity_rule(request, workspace_id: str, rule_id: str, payload: RuleRevision):
    return _write(request, workspace_id, "deactivate", payload.revision, rule_id)


@router.delete(ITEM, auth=session_auth, operation_id="deleteIdentityRule", response={204: None} | RULE_ERRORS)
def delete_identity_rule(request, workspace_id: str, rule_id: str, revision: str):
    if request.body or not valid_query_fields(request.GET, {"revision"}, required={"revision"}):
        return Status(400, {"error": "identity_groups_invalid"})
    return _write(request, workspace_id, "delete", revision, rule_id)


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
