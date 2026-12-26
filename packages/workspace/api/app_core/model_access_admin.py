"""Mutations run under the same workspace lock as group and model administration."""

from django.db.models import Q

from .models import ModelAccessEvent, WorkspaceGroup, WorkspaceMaterialRanking, WorkspaceModelAccess


class AccessError(Exception):
    def __init__(self, code="model_access_invalid", status=400):
        super().__init__(code)
        self.code = code
        self.status = status


def group_choices(workspace_id):
    return list(WorkspaceGroup.objects.filter(workspace_id=workspace_id, kind="custom")
                .order_by("name", "id").values("id", "name"))


def validate_audience(workspace_id, audience):
    ids = audience.group_ids
    if (audience.all_members and ids) or len(ids) != len(set(ids)):
        raise AccessError()
    if ids and WorkspaceGroup.objects.filter(
        workspace_id=workspace_id, kind="custom", pk__in=ids,
    ).count() != len(ids):
        raise AccessError()


def _audience(everyone, groups, workspace_id):
    return {"allMembers": everyone, "groupIds": sorted(
        group.pk for group in groups.all()
        if group.workspace_id == workspace_id and group.kind == "custom"
    )}


def ranking_audience(row):
    if row is None:
        return {"allMembers": True, "groupIds": []}
    return _audience(row.all_members, row.groups, row.workspace_id)


def serialize_access(access):
    return {
        "revision": access.revision,
        "requiresReview": access.requires_review,
        "chat": _audience(access.chat_all_members, access.chat_groups, access.workspace_id),
        "title": _audience(access.title_all_members, access.title_groups, access.workspace_id),
    }


def access_index(workspace_id, models):
    families = {model.familyId for model in models}
    rows = WorkspaceModelAccess.objects.filter(
        workspace_id=workspace_id, family_id__in=families,
    ).prefetch_related("chat_groups", "title_groups")
    result = {row.family_id: serialize_access(row) for row in rows}
    if families != result.keys():
        raise AccessError("model_access_missing", 409)
    return result


def locked_access(model):
    try:
        return WorkspaceModelAccess.objects.select_for_update().get(
            workspace_id=model.provider.workspace_id, family_id=model.familyId,
        )
    except WorkspaceModelAccess.DoesNotExist:
        raise AccessError("model_access_missing", 409) from None


def _record(row, actor, action):
    if isinstance(row, WorkspaceMaterialRanking):
        kind = "materialRanking"
        resource_id = row.workspace_id
        audience = {"ranking": ranking_audience(row), "requiresReview": row.requires_review}
    else:
        kind = "modelFamily"
        resource_id = row.family_id
        audience = serialize_access(row)
        audience.pop("revision")
    ModelAccessEvent.objects.create(
        workspace_id=row.workspace_id, resource_type=kind, resource_id=resource_id,
        revision=row.revision, actor_id=str(actor.pk), action=action, audience=audience,
    )


def save_model_access(model, actor, value, *, initial=False, changed_destination=False):
    access = locked_access(model)
    if value is not None:
        if not initial and value.revision != access.revision:
            raise AccessError("model_access_changed", 409)
        validate_audience(access.workspace_id, value.chat)
        validate_audience(access.workspace_id, value.title)
    if changed_destination:
        # The change of destination can never double as its own approval.
        access.requires_review = True
        action = "reviewRequired"
    elif initial or value is not None:
        action = "created" if initial else "reviewed" if access.requires_review else "updated"
        if value is not None:
            access.chat_all_members = value.chat.all_members
            access.title_all_members = value.title.all_members
            access.chat_groups.set(value.chat.group_ids)
            access.title_groups.set(value.title.group_ids)
        access.requires_review = False
    else:
        return serialize_access(access)
    if not initial:
        access.revision += 1
    access.save()
    _record(access, actor, action)
    return serialize_access(access)


def save_ranking_access(row, actor, value, *, route, initial):
    changed = bool(route and row.providerId and (
        row.providerId != route.provider_id or row.endpoint != route.endpoint
    ))
    action = "created" if initial else "updated"
    if value is not None:
        validate_audience(row.workspace_id, value)
    if changed:
        row.requires_review = True
        action = "reviewRequired"
    elif value is not None:
        row.all_members = value.all_members
        if row.requires_review and route:
            row.requires_review = False
            action = "reviewed"
    if route:
        row.providerId = route.provider_id
        row.model = route.model
        row.endpoint = route.endpoint
    row.save()
    if value is not None and not changed:
        row.groups.set(value.group_ids)
    _record(row, actor, action)


def remove_group_access(group, actor):
    # The last selected custom group disappearing leaves an empty audience.
    affected = WorkspaceModelAccess.objects.filter(workspace_id=group.workspace_id).filter(
        Q(chat_groups=group) | Q(title_groups=group)
    ).values("pk")
    for access in WorkspaceModelAccess.objects.select_for_update().filter(pk__in=affected):
        access.chat_groups.remove(group)
        access.title_groups.remove(group)
        access.revision += 1
        access.save(update_fields=["revision"])
        _record(access, actor, "groupRemoved")
    for row in WorkspaceMaterialRanking.objects.select_for_update().filter(
        workspace_id=group.workspace_id, groups=group,
    ):
        row.groups.remove(group)
        row.revision += 1
        row.save(update_fields=["revision", "updatedAt"])
        _record(row, actor, "groupRemoved")
