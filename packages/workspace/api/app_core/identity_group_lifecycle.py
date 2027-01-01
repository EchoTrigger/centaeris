"""Publish immutable group rules and retain only the evidence their last version earned."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from time import monotonic
from typing import Annotated, Literal
from uuid import uuid4

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from pydantic.alias_generators import to_camel

from .identity import configured_sources, register_provider
from .identity_cel_basic import BasicRule
from .identity_cel_contract import CelBatch, CelInvalid, CelUnavailable
from .identity_contract import AttributePath, IdentitySource, SsoRejected
from .identity_group_impact import ChangePreview, _database_time, impact_scope, project_impact, stale_evidence
from .identity_group_plan import AdvancedConditions, evaluate_batch, referenced_fields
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
        min_length=1, max_length=100,
    )
    excluded_user_ids: list[Annotated[int, Field(gt=0, lt=2**63)]] = Field(max_length=100)
    initial_exclusive_sets: dict[str, Annotated[str, Field(
        min_length=1, max_length=64, pattern=r"^[^\x00-\x1f]+$",
    )]] = Field(default_factory=dict)


class _Basic(_Targets):
    mode: Literal["basic"]
    directory_group_id: None
    conditions: BasicRule


class _Advanced(_Targets):
    mode: Literal["advanced"]
    directory_group_id: None
    conditions: AdvancedConditions
    referenced_attributes: list[AttributePath] = Field(default_factory=list, max_length=32)


class _Directory(_Targets):
    mode: Literal["directory"]
    directory_group_id: str = Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    conditions: dict = Field(max_length=0)


_DRAFT = TypeAdapter(Annotated[_Basic | _Advanced | _Directory, Field(discriminator="mode")])


def _invalid():
    return SsoRejected("identity_groups_invalid", 400)


class InvalidRuleState(SsoRejected):
    def __init__(self, reason="invalid_state"):
        super().__init__("identity_groups_conflict", 409)
        self.reason = reason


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
    # A disabled provider in this workspace is a correctable configuration conflict.
    # Do not expose unavailable sources from other workspaces or run their CEL.
    for source, registration in configured_sources(include_disabled=True):
        if (source.provider_id == provider_id and registration and not registration.enabled
                and (source.workspace_ids is None or workspace_id in source.workspace_ids)):
            return None, registration.access_revision
    raise _invalid()


def _prepare(draft, source):
    """Validate CEL before taking provider, workspace or membership locks."""
    try:
        data = _DRAFT.validate_python(draft)
        if (len(set(data.group_ids)) != len(data.group_ids)
                or len(set(data.excluded_user_ids)) != len(data.excluded_user_ids)
                or not data.initial_exclusive_sets.keys() <= set(data.group_ids)
                or any(value != value.strip() for value in data.initial_exclusive_sets.values())):
            raise _invalid()
        if source is None or isinstance(data, _Basic) and not data.conditions.attributes <= source.allowed_attributes:
            return data  # Surface missing attributes alongside other configuration conflicts.
        if isinstance(data, _Basic):
            rule = data.conditions.model_dump_json().encode()
        elif isinstance(data, _Advanced):
            rule = data.conditions.expression
        else:
            return data
        batch = CelBatch((rule,), (), source.allowed_attributes, source.revision)
        if isinstance(data, _Advanced):
            deadline = monotonic() + 3
            # Recompute on every save and activation. This projection lets the
            # catalog detect removed fields without loading CEL during revocation.
            data.referenced_attributes = sorted(referenced_fields(batch, deadline=deadline))
            evaluate_batch(batch, deadline=deadline)
        else:
            evaluate_batch(batch)
        return data
    except CelInvalid:
        raise SsoRejected("identity_group_expression_invalid", 400) from None
    except ValidationError:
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


def _audit(rule, actor, action, request_id):
    IdentityAuditEvent.objects.create(
        action=action, outcome="success", actor_id=actor.pk, provider_id=rule.provider_id,
        workspace_id=rule.workspace_id, resource_type="identity_group_rule_definition", resource_id=str(rule.pk),
        revision=str(rule.version), request_id=request_id,
    )


def rule_signature(mode, conditions, directory_group_id):
    if mode == "directory":
        return mode, str(directory_group_id)
    if mode == "advanced":
        return mode, conditions["expression"], conditions["policyVersion"]
    return mode, BasicRule.model_validate(conditions).matching_key()


@dataclass(frozen=True, repr=False)
class PreparedChange:
    actor: object
    workspace_id: str
    intent: str
    rule: IdentityGroupRuleDefinition | None = None
    group_id: str | None = None
    exclusive_set: str = ""
    remove_assignments: bool = False
    provider_id: str | None = None
    name: str | None = None
    source: IdentitySource | None = None
    access_revision: int | None = None
    data: _Basic | _Advanced | _Directory | None = None


def prepare_change(actor, workspace_id, intent, *, rule_id=None, group_id=None, exclusive_set="",
                   remove_assignments=False, provider_id=None, name=None, draft=None):
    """Perform expensive CEL validation before entering the publication transaction."""
    _require_admin(actor, workspace_id)
    if intent == "changeExclusiveSet":
        if (not group_id or not isinstance(exclusive_set, str) or len(exclusive_set) > 64
                or any(ord(c) < 32 for c in exclusive_set)):
            raise _invalid()
        return PreparedChange(actor, workspace_id, intent, group_id=group_id, exclusive_set=exclusive_set.strip())
    current = None
    if rule_id is not None:
        current = _definition(workspace_id, rule_id, include_deleted=intent == "revoke")
    if intent in ("save", "test"):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100 or "\x00" in name:
            raise _invalid()
        if current and intent == "save" and current.state == "active":
            raise InvalidRuleState()
        if current and current.version and current.provider_id != provider_id:
            raise InvalidRuleState("provider_locked")
        name = name.strip()
    else:
        if (not current or intent not in ("activate", "deactivate", "revoke", "delete")
                or type(remove_assignments) is not bool or (remove_assignments and intent != "delete")):
            raise _invalid()
        if current.state != ("active" if intent == "deactivate" else "inactive"):
            raise InvalidRuleState()
        if intent == "revoke" and not current.version:
            raise InvalidRuleState()
        provider_id, draft, name = current.provider_id, current.draft, current.name
    change = PreparedChange(actor, workspace_id, intent, current, provider_id=provider_id, name=name,
                            remove_assignments=remove_assignments)
    if intent in ("save", "test", "activate"):
        source, revision = _source(provider_id, workspace_id)
        return replace(change, source=source, access_revision=revision, data=_prepare(draft, source))
    return change


def _validate_scope(change):
    data = change.data
    groups = WorkspaceGroup.objects.filter(workspace_id=change.workspace_id, kind="custom", pk__in=data.group_ids)
    if groups.count() != len(data.group_ids):
        raise _invalid()
    if isinstance(data, _Directory) and not DirectoryGroup.objects.filter(
        connection_id=change.provider_id, connection__managed=True, pk=data.directory_group_id, deleted_at=None,
    ).exists():
        raise _invalid()
    # A previously excluded user can leave and rejoin without losing the exclusion.
    excluded = set(data.excluded_user_ids)
    if excluded and change.rule and change.rule.version:
        excluded.difference_update(change.rule.exclusions.values_list("user_id", flat=True))
    if excluded and WorkspaceMembership.all_objects.filter(
        workspace_id=change.workspace_id, user_id__in=excluded,
    ).count() != len(excluded):
        raise _invalid()
    return groups


def _target_conflicts(change, current, proposed):
    groups = _validate_scope(change)
    data, rule = change.data, change.rule
    targets = data.group_ids
    conflicts = {(gid, "manual_members") for gid in groups.filter(
        members__isnull=False,
    ).values_list("pk", flat=True)}
    issues = []
    if change.source is None or (
        isinstance(data, _Basic) and not data.conditions.attributes <= change.source.allowed_attributes
    ):
        field = "rule.providerId" if change.source is None else "rule.condition"
        issues.append({"scope": "field", "field": field, "reason": "attribute_unavailable"})
    names = IdentityGroupRuleDefinition.objects.filter(
        workspace_id=change.workspace_id, name=change.name, deleted_at=None,
    )
    others = IdentityGroupRule.objects.filter(definition__workspace_id=change.workspace_id)
    if rule:
        names = names.exclude(pk=rule.pk)
        others = others.exclude(definition=rule)
    if names.exists():
        issues.append({"scope": "field", "field": "rule.name", "reason": "duplicate_name"})
    used = others.count()
    if used + len(targets) > 512:
        issues.append({
            "scope": "workspace", "reason": "target_limit", "limit": 512,
            "current": used, "requested": len(targets),
        })
    same_source = others.filter(provider_id=change.provider_id)
    conflicts.update((gid, "duplicate_rule") for gid in same_source.filter(
        target_id__in=targets,
    ).values_list("target_id", flat=True))
    exclusive = {}
    for gid in targets:
        if gid in current and gid in data.initial_exclusive_sets and current[gid] != proposed[gid]:
            conflicts.add((gid, "exclusive_set"))
        if key := proposed.get(gid):
            other = exclusive.setdefault(key, gid)
            if other != gid:
                conflicts.update(((gid, "exclusive_set"), (other, "exclusive_set")))
    signature = rule_signature(data.mode, data.model_dump(by_alias=True)["conditions"], data.directory_group_id)
    for other in same_source.filter(target__exclusive_set__in=exclusive).exclude(target_id__in=targets):
        if rule_signature(other.mode, other.conditions, other.directory_group_id) == signature:
            gid = exclusive[current[other.target_id]]
            conflicts.update(((other.target_id, "exclusive_set"), (gid, "exclusive_set")))
    return conflicts, issues


def _exclusive_conflicts(workspace_id, group_id, exclusive_set):
    if not exclusive_set:
        return set()
    members = IdentityGroupRule.objects.filter(target_id=group_id)
    signatures = {(row.provider_id, rule_signature(row.mode, row.conditions, row.directory_group_id)) for row in members}
    others = IdentityGroupRule.objects.filter(
        target__group__workspace_id=workspace_id,
        target__exclusive_set=exclusive_set,
    ).exclude(target_id=group_id)
    conflicts = set()
    for row in others:
        if (row.provider_id, rule_signature(row.mode, row.conditions, row.directory_group_id)) in signatures:
            conflicts.update(((row.target_id, "exclusive_set"), (group_id, "exclusive_set")))
    return conflicts


def _release_conflicts(rule, group_ids):
    live = IdentityGroupRule.objects.filter(
        definition__deleted_at=None, target_id__in=group_ids,
    ).exclude(definition=rule).values("target_id")
    blocked = SourceAudience.objects.filter(group_id__in=group_ids).exclude(group_id__in=live)
    return {(gid, "restricted_source") for gid in blocked.values_list("group_id", flat=True)}


def _plan(change, *, locked_providers=None):
    rule, data = change.rule, change.data
    scope = impact_scope(change)
    if locked_providers is not None and not scope.providers <= locked_providers:
        # A neighboring publication changed the lock set while we waited for the workspace.
        raise _changed()
    old = {row.target_id: row for row in rule.rules.all()} if rule else {}
    targets, conflicts, keep = scope.targets, set(), set()
    issues = []
    if change.intent == "changeExclusiveSet":
        if change.group_id not in scope.current:
            raise _invalid()
        conflicts = _exclusive_conflicts(change.workspace_id, change.group_id, change.exclusive_set)
    if data:
        conflicts, issues = _target_conflicts(change, scope.current, scope.proposed)
    if change.intent == "activate":
        signature = rule_signature(data.mode, rule.draft["conditions"], data.directory_group_id)
        keep = {gid for gid, row in old.items() if gid in data.group_ids
                and rule_signature(row.mode, row.conditions, row.directory_group_id) == signature}
        conflicts.update(_release_conflicts(rule, old.keys() - set(data.group_ids)))
    elif change.intent == "delete":
        conflicts.update(_release_conflicts(rule, targets))
    if issues or conflicts or change.intent in ("save", "test"):
        issues.extend({"scope": "target", "groupId": gid, "reason": reason} for gid, reason in sorted(conflicts))
        return ChangePreview(sorted(targets), issues), old, keep
    own = {row.pk for row in old.values()}
    return project_impact(change, scope, keep, own, lock=locked_providers is not None), old, keep


@contextmanager
def rule_snapshot():
    # Start the snapshot after CEL validation. A caller with an existing
    # transaction owns its isolation level (e.g. a locked management action).
    outermost = connection.get_autocommit()
    with transaction.atomic():
        if outermost and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield _database_time()


def preview_change(change):
    if not connection.get_autocommit():
        return _plan(change)[0]
    with rule_snapshot():
        return _plan(change)[0]


def release_targets(group_ids):
    # A manual edge predating management must never become active by dropping the marker.
    IdentityGroup.objects.filter(
        pk__in=group_ids, rules__isnull=True, audiences__isnull=True, group__members__isnull=True,
    ).delete()


def _expire(rule, actor_id, request_id=None):
    expire_matches(IdentityGroupMatch.objects.filter(rule__definition=rule), actor_id, request_id=request_id)


def _remove_empty_targets(rule):
    empty = rule.rules.filter(matches__isnull=True)
    group_ids = list(empty.values_list("target_id", flat=True))
    empty.delete()
    release_targets(group_ids)
    return len(group_ids)


def _publish(rule, data, actor, old, keep, request_id):
    removed = old.keys() - set(data.group_ids)
    # Equivalent basic forms may differ in order or in a one-term all/any operator.
    # All executions of a definition must present one identical program to the evaluator.
    conditions = old[min(keep)].conditions if keep else rule.draft["conditions"]
    _expire(rule, actor.pk, request_id)
    replaced = [old[gid].pk for gid in old.keys() - keep]
    revoke_rule_matches(replaced, actor.pk, request_id=request_id)
    rule.rules.filter(pk__in=replaced).delete()
    release_targets(removed)

    excluded = set(data.excluded_user_ids)
    stale = IdentityGroupMatch.objects.filter(stale_evidence(data), rule__definition=rule)
    revoke_matches(stale, actor.pk, request_id=request_id)
    prior = set(rule.exclusions.values_list("user_id", flat=True))
    rule.exclusions.filter(user_id__in=prior - excluded).delete()
    IdentityGroupRuleExclusion.objects.bulk_create([
        IdentityGroupRuleExclusion(definition=rule, user_id=user_id) for user_id in excluded - prior
    ])
    rule.draft.pop("initialExclusiveSets", None)
    if isinstance(data, _Advanced):
        rule.draft["referencedAttributes"] = data.referenced_attributes
    rule.version += 1
    rule.state = "active"
    rule.published_name = rule.name
    rule.published_at = timezone.now()
    rule.save()
    additions = set(data.group_ids) - keep
    managed = set(IdentityGroup.objects.filter(pk__in=additions).values_list("pk", flat=True))
    IdentityGroup.objects.bulk_create([
        IdentityGroup(group_id=gid, exclusive_set=data.initial_exclusive_sets.get(gid, ""))
        for gid in additions - managed
    ])
    IdentityGroupRule.objects.bulk_create([
        IdentityGroupRule(
            definition=rule, target_id=gid, provider_id=rule.provider_id, version=rule.version, mode=data.mode,
            published_at=rule.published_at, conditions=conditions, directory_group_id=data.directory_group_id,
        ) for gid in additions
    ])
    if data.mode == "directory":
        refresh_directory_groups(DirectoryConnection.objects.get(pk=rule.provider_id), actor_id=actor.pk,
                                 request_id=request_id, rule_ids=set(rule.rules.values_list("pk", flat=True)),
                                 target_ids=data.group_ids)
    _audit(rule, actor, "identity_group_rule_activated", request_id)


def _revoke(rule, actor, request_id):
    _expire(rule, actor.pk, request_id)
    revoke_rule_matches(list(rule.rules.values_list("pk", flat=True)), actor.pk, request_id=request_id)
    rule.revoked_at = timezone.now()


def _save(change, request_id):
    rule = change.rule or IdentityGroupRuleDefinition(workspace_id=change.workspace_id)
    draft = change.data.model_dump(by_alias=True, exclude_defaults=True)
    if (rule.name, rule.provider_id, rule.draft) == (change.name, change.provider_id, draft):
        return rule
    register_provider(change.source)
    rule.provider_id, rule.name, rule.draft = change.provider_id, change.name, draft
    rule.save()
    _audit(rule, change.actor, "identity_group_rule_saved", request_id)
    return rule


def _commit(change, old, keep, request_id):
    actor, rule = change.actor, change.rule
    if change.intent == "save":
        return _save(change, request_id)
    if change.intent == "activate":
        _publish(rule, change.data, actor, old, keep, request_id)
    elif change.intent == "deactivate":
        rule.state = "inactive"
        rule.save()
        _audit(rule, actor, "identity_group_rule_deactivated", request_id)
    elif change.intent == "revoke":
        if rule.revoked_at and (not rule.published_at or rule.revoked_at >= rule.published_at):
            return rule
        _revoke(rule, actor, request_id)
        if rule.deleted_at:
            _remove_empty_targets(rule)
        rule.save()
        _audit(rule, actor, "identity_group_rule_revoked", request_id)
    elif change.intent == "delete":
        if change.remove_assignments:
            _revoke(rule, actor, request_id)
        else:
            _expire(rule, actor.pk, request_id)
        rule.deleted_at = timezone.now()
        rule.save()
        _remove_empty_targets(rule)
        action = "identity_group_rule_purged" if change.remove_assignments else "identity_group_rule_deleted"
        _audit(rule, actor, action, request_id)
    elif change.intent == "changeExclusiveSet":
        group = IdentityGroup.objects.get(pk=change.group_id)
        if group.exclusive_set != change.exclusive_set:
            group.exclusive_set = change.exclusive_set
            group.save(update_fields=["exclusive_set"])
            IdentityAuditEvent.objects.create(
                action="identity_group_exclusive_changed", outcome="success", actor_id=actor.pk, request_id=request_id,
                workspace_id=change.workspace_id, resource_type="identity_group", resource_id=change.group_id,
            )
    else:
        raise _invalid()
    return rule


@transaction.atomic
def _apply(change, *, check=None, request_id=None, expected=None):
    providers = impact_scope(change).providers
    rule = _lock(change.actor, change.workspace_id, providers, change.rule, expected,
                 include_deleted=change.intent == "revoke")
    if change.data and _source(change.provider_id, change.workspace_id) != (change.source, change.access_revision):
        raise _changed()
    change = replace(change, rule=rule)
    preview, old, keep = _plan(change, locked_providers=providers)
    if check:
        check(preview)
    if preview.conflicts:
        raise _conflict()
    started = timezone.now()
    result = _commit(change, old, keep, request_id or uuid4())
    if preview.expected is not None:
        preview.expected.verify(change, started)
    return result, preview


def apply_change(change, *, check, request_id=None):
    """Recheck the caller's confirmation under the same locks used to apply its impact."""
    rule, preview = _apply(change, check=check, request_id=request_id)
    return str(rule.pk) if rule else None, preview


def save_rule(actor, workspace_id, *, provider_id, name, draft, rule_id=None, expected=None):
    change = prepare_change(actor, workspace_id, "save", rule_id=rule_id,
                            provider_id=provider_id, name=name, draft=draft)
    return _apply(change, expected=expected)[0]


def activate_rule(actor, workspace_id, rule_id, *, expected=None):
    return _apply(prepare_change(actor, workspace_id, "activate", rule_id=rule_id), expected=expected)[0]


def deactivate_rule(actor, workspace_id, rule_id, *, expected=None):
    return _apply(prepare_change(actor, workspace_id, "deactivate", rule_id=rule_id), expected=expected)[0]


def revoke_assignments(actor, workspace_id, rule_id, *, expected=None):
    return _apply(prepare_change(actor, workspace_id, "revoke", rule_id=rule_id), expected=expected)[0]


def delete_rule(actor, workspace_id, rule_id, *, remove_assignments=False, expected=None):
    change = prepare_change(actor, workspace_id, "delete", rule_id=rule_id, remove_assignments=remove_assignments)
    return _apply(change, expected=expected)[0]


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
