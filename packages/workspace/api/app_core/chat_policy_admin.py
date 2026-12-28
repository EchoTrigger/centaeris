"""Validate drafts against the group audience and its active overlaps."""
from collections import defaultdict
from copy import copy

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


def _compatible_locks(rows, previous, draft, model, issues):
    # Simulate only the same cleanup on overlapping custom locks. The normal
    # resolver still decides compatibility. Only the submitted draft is saved.
    locks = defaultdict(set)
    for issue in issues:
        locks[issue["code"]].update(issue["groupIds"])
    modes, sources = locks["lock_conflict"], locks["source_lock_conflict"]
    if not modes and not sources:
        return True
    if draft.group.kind != "custom" or any(rows[pk].group.kind != "custom" for pk in modes | sources):
        return False
    bound = set()
    original = remaining = None
    if modes:
        bound = {rows[pk].thinking_mode for pk in modes} | {previous.thinking_mode}
        bound.discard(None)
        if (not model or draft.allow_model_switch is not False or len(bound) != 1
                or not bound.isdisjoint(model["thinkingModes"])):
            return False
    if sources:
        if draft.allow_source_switch is not False or previous.source_ids is None:
            return False
        bindings = [previous.source_ids] + [rows[pk].source_ids for pk in sources if rows[pk].source_ids is not None]
        original = max(bindings, key=len)
        ready = set(Source.objects.filter(
            workspace_id=draft.group.workspace_id, status="ready", pk__in=original,
        ).values_list("pk", flat=True))
        remaining = [pk for pk in original if pk in ready]
        if any(ids not in (original, remaining) for ids in bindings):
            return False
    comparison = rows.copy()
    for pk, row in rows.items():
        if row.group.kind != "custom":
            continue
        mode = row.allow_model_switch is False and row.thinking_mode in bound
        source = original is not None and row.allow_source_switch is False and row.source_ids == original
        if mode or source:
            comparison[pk] = copy(row)
            if mode:
                comparison[pk].thinking_mode = None
            if source:
                comparison[pk].source_ids = remaining
    checked = inspect_policy(comparison, draft.group, None)
    return all(issue["code"] in {"source_unavailable", "thinking_mode_unsupported"} for issue in checked["issues"])


def clears_stale_target(previous, draft, rows, result):
    """Only a broken binding may change while another group still needs repair."""
    if not previous:
        return False
    changed = {key for key, value in serialize_policy(previous).items() if result["policy"][key] != value}
    codes = {issue["code"] for issue in result["issues"]}
    unavailable_only = codes <= {"model_unavailable", "thinking_mode_unsupported", "source_unavailable"}
    if not changed:
        return False
    target = previous.model_config_id
    if not target and (previous.thinking_mode or previous.allow_model_switch is False):
        target = next((row.model_config_id for row in rows.values() if row.group.kind == "all_members"), None)
    model = next((item for item in result["models"] if item["id"] == target), None)
    if changed <= {"sourceIds", "allowSourceSwitch"}:
        readable = {source["id"] for source in result["sources"]}
        if draft.source_ids is None:
            return ("source_unavailable" in codes and unavailable_only
                    and not result["effective"]["allowSourceSwitch"]
                    and ("allowSourceSwitch" not in changed or previous.allow_source_switch is False)
                    and (previous.source_ids is None or any(pk not in readable for pk in previous.source_ids)))
        if (changed != {"sourceIds"} or draft.allow_source_switch is not False or not previous.source_ids
                or draft.source_ids != [pk for pk in previous.source_ids if pk in readable]):
            return False
    elif changed <= {"modelConfigRef", "thinkingMode", "allowModelSwitch"} and target and not draft.thinking_mode:
        if model is None:
            return ("model_unavailable" in codes and unavailable_only
                    and not draft.model_config_id and draft.allow_model_switch is not False
                    and ("allowModelSwitch" not in changed or previous.allow_model_switch is False)
                    and all(draft.group_id not in issue["groupIds"] for issue in result["issues"]))
        if changed != {"thinkingMode"} or previous.thinking_mode in model["thinkingModes"]:
            return False
    else:
        return False
    if not codes <= {"thinking_mode_unsupported", "source_unavailable", "lock_conflict", "source_lock_conflict"}:
        return False
    return _compatible_locks(rows, previous, draft, model, result["issues"])


def save_policy(row, actor):
    row.revision += 1
    row.save()
    WorkspaceChatPolicyEvent.objects.create(
        workspace_id=row.group.workspace_id, group_id=row.group_id, actor_id=str(actor.pk),
        revision=row.revision, policy=serialize_policy(row),
    )
