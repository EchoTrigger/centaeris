"""Validate drafts against the group audience and its active overlaps."""
from collections import defaultdict

from django.db.models import Q

from .chat_policy import member_choices, resolve_policy
from .effective_groups import active_members, group_assignments
from .models import ModelConfig, Source, SourceGrant, WorkspaceChatPolicyEvent, WorkspaceModelAccess


def _group_choices(group):
    workspace_id = group.workspace_id
    audience = Q(chat_all_members=True)
    readers = Q(workspaceGroup__kind="all_members")
    if group.kind == "custom":
        audience |= Q(chat_groups=group)
        readers |= Q(workspaceGroup=group)
    families = WorkspaceModelAccess.objects.filter(audience, workspace_id=workspace_id).values("family_id")
    models = ModelConfig.objects.filter(
        provider__workspace_id=workspace_id, provider__enabled=True, provider__archivedAt__isnull=True,
        familyId__in=families, enabled=True, isCurrent=True,
    )
    grants = SourceGrant.objects.filter(
        readers, workspace_id=workspace_id, workspaceGroup__workspace_id=workspace_id,
    )
    sources = Source.objects.filter(workspace_id=workspace_id, status="ready", pk__in=grants.values("source_id"))
    return models, sources


def _affected_sets(group, custom):
    # Read only active overlaps, without fetching names, addresses or profiles.
    if len(custom) < 2:
        return {(pk,) for pk in custom} if group.kind == "all_members" else set()
    members = active_members(group.workspace_id)
    by_member = defaultdict(set)
    for member_id, group_id in group_assignments(group.workspace_id, members, custom):
        by_member[member_id].add(group_id)
    overlaps = {
        tuple(sorted(ids)) for ids in by_member.values()
        if len(ids) > 1 and (group.kind == "all_members" or group.pk in ids)
    }
    if group.kind == "all_members":
        overlaps.update((pk,) for pk in custom)
    return overlaps


def serialize_policy(row):
    return {
        "revision": row.revision,
        "priority": row.priority,
        "modelConfigRef": row.model_config_id,
        "allowModelSwitch": row.allow_model_switch,
        "allowSourceSwitch": row.allow_source_switch,
        "thinkingMode": row.thinking_mode,
        "sourceIds": row.source_ids,
    }


def inspect_policy(rows, group, member):
    baseline = [row for row in rows.values() if row.group.kind == "all_members"]
    custom = {pk: row for pk, row in rows.items() if row.group.kind == "custom"}
    audience = baseline + ([custom[group.pk]] if group.kind == "custom" else [])
    options, readable = _group_choices(group)
    models = options.in_bulk()
    inherited = baseline[0].model_config_id if baseline and group.kind == "custom" else None
    if inherited not in models:
        inherited = None
    sources = readable.in_bulk()
    selection = resolve_policy(audience, models, sources)
    issues = set(selection.issues)

    # All policies have to be valid for their own group, even when the current
    # members have additional grants. Check combinations for conflicting values.
    overlaps = _affected_sets(group, custom)
    if overlaps:
        targets = ModelConfig.objects.filter(
            provider__workspace_id=group.workspace_id, isCurrent=True, enabled=True,
            provider__enabled=True, provider__archivedAt__isnull=True,
        ).in_bulk({row.model_config_id for row in rows.values() if row.model_config_id})
        refs = {pk for row in rows.values() for pk in row.source_ids or ()}
        for ids in overlaps:
            combined = resolve_policy(baseline + [custom[pk] for pk in ids], targets, refs)
            issues.update(combined.issues)

    if member:
        members = active_members(group.workspace_id).filter(pk=member.pk)
        assignments = group_assignments(group.workspace_id, members, custom)
        audience = baseline + [custom[pk] for _, pk in sorted(assignments)]
        options, readable = member_choices(group.workspace_id, member.user_id)
        sources = readable.in_bulk({pk for row in audience for pk in row.source_ids or ()})
        member_models = options.in_bulk()
        if inherited not in member_models:
            inherited = None
        selection = resolve_policy(audience, member_models, sources)
        issues.update(selection.issues)
        models = {selection.model.pk: selection.model} if selection.model else {}
        sources = {pk: sources[pk] for pk in selection.source_ids}

    return {
        "policy": serialize_policy(rows[group.pk]),
        "inheritedModelConfigRef": inherited,
        "effective": selection.serialize(),
        "models": [
            {"id": model.pk, "displayName": model.displayName or model.modelName,
             "thinkingMode": model.thinkingMode or None, "thinkingModes": model.thinkingModes}
            for model in sorted(models.values(), key=lambda m: (m.displayName, m.pk))
        ],
        "sources": [{"id": source.pk, "name": source.name}
                    for source in sorted(sources.values(), key=lambda s: (s.name, s.pk))],
        "issues": [item.serialize() for item in sorted(issues)],
    }


def clears_stale_target(previous, draft, rows, result):
    """Allow only removal of an unavailable binding while other groups still need repair."""
    if not previous or draft.model_config_id or draft.thinking_mode or draft.allow_model_switch is False:
        return False
    if (draft.priority != previous.priority or draft.source_ids != previous.source_ids
            or draft.allow_source_switch != previous.allow_source_switch):
        return False
    if previous.allow_model_switch is not False and draft.allow_model_switch != previous.allow_model_switch:
        return False
    target = previous.model_config_id
    if not target and (previous.thinking_mode or previous.allow_model_switch is False):
        target = next((row.model_config_id for row in rows.values() if row.group.kind == "all_members"), None)
    if not target or any(model["id"] == target for model in result["models"]):
        return False
    return all(
        issue["code"] == "model_unavailable" and draft.group_id not in issue["groupIds"]
        for issue in result["issues"]
    )


def save_policy(row, actor):
    row.revision += 1
    row.save()
    WorkspaceChatPolicyEvent.objects.create(
        workspace_id=row.group.workspace_id, group_id=row.group_id, actor_id=str(actor.pk),
        revision=row.revision, policy=serialize_policy(row),
    )
