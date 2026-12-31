"""Publish immutable group rules and retain only the evidence their last version earned."""
from typing import Annotated, Literal

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from pydantic.alias_generators import to_camel

from .identity import configured_sources, register_provider
from .identity_cel_basic import BasicRule
from .identity_cel_contract import CelBatch, CelInvalid, CelUnavailable
from .identity_contract import SsoRejected
from .identity_group_plan import AdvancedConditions, evaluate_batch
from .identity_groups import expire_matches, refresh_directory_groups, revoke_matches, revoke_rule_matches
from .models import (
    DirectoryConnection, DirectoryGroup, IdentityAuditEvent, IdentityGroup, IdentityGroupMatch, IdentityGroupRule,
    IdentityGroupRuleDefinition, IdentityGroupRuleExclusion, IdentityProviderRegistration, SourceAudience,
    Workspace, WorkspaceGroup, WorkspaceMembership,
)
from .workspace_access import WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, workspace_membership_for


class _Fields(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True, alias_generator=to_camel)


class _Targets(_Fields):
    group_ids: list[Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f]+$")]] = Field(
        min_length=1, max_length=512,
    )
    excluded_user_ids: list[Annotated[int, Field(gt=0, lt=2**63)]]


class _Basic(_Targets):
    mode: Literal["basic"]
    directory_group_id: None
    conditions: BasicRule


class _Advanced(_Targets):
    mode: Literal["advanced"]
    directory_group_id: None
    conditions: AdvancedConditions


class _Directory(_Targets):
    mode: Literal["directory"]
    directory_group_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    conditions: dict = Field(max_length=0)


_DRAFT = TypeAdapter(Annotated[_Basic | _Advanced | _Directory, Field(discriminator="mode")])


def _invalid():
    return SsoRejected("identity_groups_invalid", 400)


def _conflict():
    return SsoRejected("identity_groups_conflict", 409)


def _changed():
    return SsoRejected("identity_groups_changed", 409)


def _require_admin(actor, workspace_id, *, lock=False):
    lookup = locked_workspace_membership_for if lock else workspace_membership_for
    if not lookup(actor, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES):
        raise SsoRejected("workspace_not_found", 404)


def _definition(workspace_id, rule_id, *, lock=False, include_deleted=False):
    definitions = IdentityGroupRuleDefinition.objects.filter(workspace_id=workspace_id)
    if not include_deleted:
        definitions = definitions.filter(deleted_at=None)
    if lock:
        definitions = definitions.select_for_update()
    rule = definitions.filter(pk=rule_id).first()
    if rule is None:
        raise SsoRejected("identity_group_rule_not_found", 404)
    return rule


def _source(provider_id, workspace_id):
    for source, registration in configured_sources():
        if source.provider_id == provider_id and (source.workspace_ids is None or workspace_id in source.workspace_ids):
            if registration and registration.active_revision != source.revision:
                raise _changed()
            return source, registration.access_revision if registration else 0
    raise _invalid()


def _prepare(draft, source):
    """Validate CEL before taking provider, workspace or membership locks."""
    try:
        data = _DRAFT.validate_python(draft)
        if (len(set(data.group_ids)) != len(data.group_ids)
                or len(set(data.excluded_user_ids)) != len(data.excluded_user_ids)):
            raise _invalid()
        if isinstance(data, _Basic):
            if not data.conditions.attributes <= source.allowed_attributes:
                raise _invalid()
            rule = data.conditions.model_dump_json().encode()
        elif isinstance(data, _Advanced):
            rule = data.conditions.expression
        else:
            return data
        evaluate_batch(CelBatch((rule,), (), source.allowed_attributes, source.revision))
        return data
    except (ValidationError, CelInvalid):
        raise _invalid() from None
    except CelUnavailable:
        raise SsoRejected("identity_group_evaluator_unavailable", 503) from None


def _lock(actor, workspace_id, provider_ids, current, expected, *, include_deleted=False):
    list(IdentityProviderRegistration.objects.select_for_update().filter(pk__in=provider_ids).order_by("pk"))
    _require_admin(actor, workspace_id, lock=True)
    if not current:
        return None
    rule = _definition(workspace_id, current.pk, lock=True, include_deleted=include_deleted)
    if (rule.updated_at != current.updated_at or (expected is not None and rule.updated_at != expected)
            or rule.provider_id != current.provider_id or rule.state != current.state
            or rule.version != current.version or rule.draft != current.draft):
        raise _changed()
    return rule


def _audit(rule, actor, action):
    IdentityAuditEvent.objects.create(
        action=action, outcome="success", actor_id=actor.pk, provider_id=rule.provider_id,
        workspace_id=rule.workspace_id, resource_type="identity_group_rule_definition", resource_id=str(rule.pk),
        revision=str(rule.version),
    )


def _signature(mode, conditions, directory_group_id):
    if mode == "directory":
        return mode, str(directory_group_id)
    if mode == "advanced":
        return mode, conditions["expression"], conditions["policyVersion"]
    return mode, BasicRule.model_validate(conditions).matching_key()


def _validate_targets(rule, data):
    targets = set(data.group_ids)
    groups = WorkspaceGroup.objects.filter(workspace_id=rule.workspace_id, kind="custom", pk__in=targets)
    if groups.count() != len(targets):
        raise _invalid()
    if groups.filter(members__isnull=False).exists():
        raise _conflict()
    if isinstance(data, _Directory) and not DirectoryGroup.objects.filter(
        connection_id=rule.provider_id, connection__managed=True, pk=data.directory_group_id, deleted_at=None,
    ).exists():
        raise _invalid()
    # A previously excluded user can leave and rejoin without losing the exclusion.
    excluded = set(data.excluded_user_ids)
    if rule.version and excluded:
        excluded.difference_update(rule.exclusions.values_list("user_id", flat=True))
    if excluded and WorkspaceMembership.all_objects.filter(
        workspace_id=rule.workspace_id, user_id__in=excluded,
    ).count() != len(excluded):
        raise _invalid()

    others = IdentityGroupRule.objects.filter(target__group__workspace_id=rule.workspace_id).exclude(definition=rule)
    if others.count() + len(targets) > 512:
        raise _conflict()
    same_source = others.filter(provider_id=rule.provider_id)
    if same_source.filter(target_id__in=targets).exists():
        raise _conflict()
    exclusive_sets = list(IdentityGroup.objects.filter(pk__in=targets).exclude(
        exclusive_set="",
    ).values_list("exclusive_set", flat=True))
    if len(set(exclusive_sets)) != len(exclusive_sets):
        raise _conflict()
    signature = _signature(data.mode, rule.draft["conditions"], data.directory_group_id)
    for other in same_source.filter(target__exclusive_set__in=exclusive_sets):
        if _signature(other.mode, other.conditions, other.directory_group_id) == signature:
            raise _conflict()


def save_rule(actor, workspace_id, *, provider_id, name, draft, rule_id=None, expected=None):
    _require_admin(actor, workspace_id)
    current = _definition(workspace_id, rule_id) if rule_id is not None else None
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100 or "\x00" in name:
        raise _invalid()
    if current and (current.state == "active" or (current.version and current.provider_id != provider_id)):
        raise _conflict()
    source = _source(provider_id, workspace_id)
    data = _prepare(draft, source[0])
    with transaction.atomic():
        register_provider(source[0])
        providers = {provider_id, current.provider_id} if current else {provider_id}
        rule = _lock(actor, workspace_id, providers, current, expected)
        if _source(provider_id, workspace_id) != source:
            raise _changed()
        if not rule:
            rule = IdentityGroupRuleDefinition(workspace_id=workspace_id)
        rule.provider_id = provider_id
        rule.name = name.strip()
        rule.draft = data.model_dump(by_alias=True)
        if IdentityGroupRuleDefinition.objects.filter(
            workspace_id=workspace_id, name=rule.name, deleted_at=None,
        ).exclude(pk=rule.pk).exists():
            raise _conflict()
        _validate_targets(rule, data)
        if current and (current.name, current.provider_id, current.draft) == (rule.name, provider_id, rule.draft):
            return current
        rule.save()
        _audit(rule, actor, "identity_group_rule_saved")
        return rule


def _check_release(rule, group_ids):
    live = IdentityGroupRule.objects.filter(
        definition__deleted_at=None, target_id__in=group_ids,
    ).exclude(definition=rule).values("target_id")
    if SourceAudience.objects.filter(group_id__in=group_ids).exclude(group_id__in=live).exists():
        raise _conflict()


def release_targets(group_ids):
    # A manual edge predating management must never become active by dropping the marker.
    IdentityGroup.objects.filter(
        pk__in=group_ids, rules__isnull=True, audiences__isnull=True, group__members__isnull=True,
    ).delete()


def _expire(rule, actor_id):
    expire_matches(IdentityGroupMatch.objects.filter(rule__definition=rule), actor_id)


def _remove_empty_targets(rule):
    empty = rule.rules.filter(matches__isnull=True)
    group_ids = list(empty.values_list("target_id", flat=True))
    empty.delete()
    release_targets(group_ids)
    return len(group_ids)


def _publish(rule, data, actor):
    old = {row.target_id: row for row in rule.rules.all()}
    signature = _signature(data.mode, rule.draft["conditions"], data.directory_group_id)
    keep = {gid for gid, row in old.items() if gid in data.group_ids
            and _signature(row.mode, row.conditions, row.directory_group_id) == signature}
    removed = old.keys() - set(data.group_ids)
    # Equivalent basic forms may differ in order or in a one-term all/any operator.
    # All executions of a definition must present one identical program to the evaluator.
    conditions = old[min(keep)].conditions if keep else rule.draft["conditions"]
    _check_release(rule, removed)
    _expire(rule, actor.pk)
    replaced = [old[gid].pk for gid in old.keys() - keep]
    revoke_rule_matches(replaced, actor.pk)
    rule.rules.filter(pk__in=replaced).delete()
    release_targets(removed)

    excluded = set(data.excluded_user_ids)
    stale = (Q(verification__membership__user_id__in=excluded)
             | ~Q(source_revision=F("rule__provider__active_revision"))
             | ~Q(access_revision=F("rule__provider__access_revision")))
    if data.mode != "directory":
        # Later observations have no retained raw values with which to re-evaluate this grant.
        stale |= Q(verification__started_at__gt=F("evidence_started_at"))
    revoke_matches(IdentityGroupMatch.objects.filter(rule__definition=rule).filter(stale), actor.pk)
    prior = set(rule.exclusions.values_list("user_id", flat=True))
    rule.exclusions.filter(user_id__in=prior - excluded).delete()
    IdentityGroupRuleExclusion.objects.bulk_create([
        IdentityGroupRuleExclusion(definition=rule, user_id=user_id) for user_id in excluded - prior
    ])
    rule.version += 1
    rule.state = "active"
    rule.published_name = rule.name
    rule.published_at = timezone.now()
    rule.save()
    additions = set(data.group_ids) - keep
    managed = set(IdentityGroup.objects.filter(pk__in=additions).values_list("pk", flat=True))
    IdentityGroup.objects.bulk_create([IdentityGroup(group_id=gid) for gid in additions - managed])
    IdentityGroupRule.objects.bulk_create([
        IdentityGroupRule(
            definition=rule, target_id=gid, provider_id=rule.provider_id, version=rule.version, mode=data.mode,
            published_at=rule.published_at, conditions=conditions, directory_group_id=data.directory_group_id,
        ) for gid in additions
    ])
    if data.mode == "directory":
        refresh_directory_groups(DirectoryConnection.objects.get(pk=rule.provider_id), actor_id=actor.pk,
                                 rule_ids=set(rule.rules.values_list("pk", flat=True)))
    _audit(rule, actor, "identity_group_rule_activated")


def activate_rule(actor, workspace_id, rule_id, *, expected=None):
    _require_admin(actor, workspace_id)
    current = _definition(workspace_id, rule_id)
    if current.state != "inactive":
        raise _conflict()
    source = _source(current.provider_id, workspace_id)
    data = _prepare(current.draft, source[0])
    with transaction.atomic():
        rule = _lock(actor, workspace_id, [current.provider_id], current, expected)
        if _source(current.provider_id, workspace_id) != source:
            raise _changed()
        _validate_targets(rule, data)
        _publish(rule, data, actor)
        return rule


def _for_change(actor, workspace_id, rule_id, expected, *, state="inactive", include_deleted=False):
    _require_admin(actor, workspace_id)
    current = _definition(workspace_id, rule_id, include_deleted=include_deleted)
    rule = _lock(actor, workspace_id, [current.provider_id], current, expected, include_deleted=include_deleted)
    if rule.state != state:
        raise _conflict()
    return rule


@transaction.atomic
def deactivate_rule(actor, workspace_id, rule_id, *, expected=None):
    rule = _for_change(actor, workspace_id, rule_id, expected, state="active")
    rule.state = "inactive"
    rule.save()
    _audit(rule, actor, "identity_group_rule_deactivated")
    return rule


def _revoke(rule, actor):
    revoke_rule_matches(list(rule.rules.values_list("pk", flat=True)), actor.pk)
    rule.revoked_at = timezone.now()


@transaction.atomic
def revoke_assignments(actor, workspace_id, rule_id, *, expected=None):
    rule = _for_change(actor, workspace_id, rule_id, expected, include_deleted=True)
    if not rule.version:
        raise _conflict()
    if rule.revoked_at and (not rule.published_at or rule.revoked_at >= rule.published_at):
        return rule
    _revoke(rule, actor)
    if rule.deleted_at:
        _remove_empty_targets(rule)
    rule.save()
    _audit(rule, actor, "identity_group_rule_revoked")
    return rule


@transaction.atomic
def delete_rule(actor, workspace_id, rule_id, *, remove_assignments=False, expected=None):
    rule = _for_change(actor, workspace_id, rule_id, expected)
    if type(remove_assignments) is not bool:
        raise _invalid()
    _check_release(rule, list(rule.rules.values_list("target_id", flat=True)))
    if remove_assignments:
        _revoke(rule, actor)
    else:
        _expire(rule, actor.pk)
    rule.deleted_at = timezone.now()
    rule.save()
    _remove_empty_targets(rule)
    _audit(rule, actor, "identity_group_rule_purged" if remove_assignments else "identity_group_rule_deleted")
    return rule


def cleanup_retained_rules():
    """Release unreferenced targets without requiring an administrator or CEL worker."""
    now = timezone.now()
    pending = IdentityGroupRule.objects.filter(definition__deleted_at__isnull=False).filter(
        Q(matches__isnull=True) | Q(matches__valid_until__lte=now) | Q(matches__verification__expires_at__lte=now),
    ).values_list("definition_id", "provider_id", "definition__workspace_id").distinct()
    released = 0
    for rule_id, provider_id, workspace_id in pending.iterator():
        with transaction.atomic():
            IdentityProviderRegistration.objects.select_for_update().get(pk=provider_id)
            if not Workspace.objects.select_for_update().filter(pk=workspace_id).exists():
                continue
            rule = IdentityGroupRuleDefinition.objects.select_for_update().filter(
                pk=rule_id, deleted_at__isnull=False,
            ).first()
            if rule:
                _expire(rule, None)
                released += _remove_empty_targets(rule)
    return released
