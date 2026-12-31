"""Mutations run under the same workspace lock as group and model administration."""

from django.db.models import Q

from .identity_groups import retained_only_groups
from .models import ModelAccessEvent, WorkspaceGroup, WorkspaceModelAccess


class AccessError(Exception):
    def __init__(self, code="model_access_invalid", status=400):
        super().__init__(code)
        self.code = code
        self.status = status


def group_choices(workspace_id):
    return list(WorkspaceGroup.objects.filter(workspace_id=workspace_id, kind="custom")
                .order_by("name", "id").values("id", "name"))


def validate_audience(workspace_id, audience, current):
    ids = audience.group_ids
    if (audience.all_members and ids) or len(ids) != len(set(ids)):
        raise AccessError()
    if ids and retained_only_groups(workspace_id).filter(pk__in=ids).exclude(
        pk__in=current.values("pk"),
    ).exists():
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


def serialize_access(access):
    return {
        "revision": access.revision,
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
    audience = serialize_access(row)
    audience.pop("revision")
    ModelAccessEvent.objects.create(
        workspace_id=row.workspace_id, resource_type="modelFamily", resource_id=row.family_id,
        revision=row.revision, actor_id=str(actor.pk), action=action, audience=audience,
    )


def save_model_access(model, actor, value, *, initial=False):
    access = locked_access(model)
    if value is not None:
        if not initial and value.revision != access.revision:
            raise AccessError("model_access_changed", 409)
        validate_audience(access.workspace_id, value.chat, access.chat_groups)
        validate_audience(access.workspace_id, value.title, access.title_groups)
        access.chat_all_members = value.chat.all_members
        access.title_all_members = value.title.all_members
        access.chat_groups.set(value.chat.group_ids)
        access.title_groups.set(value.title.group_ids)
    elif not initial:
        return serialize_access(access)
    if not initial:
        access.revision += 1
    access.save()
    _record(access, actor, "created" if initial else "updated")
    return serialize_access(access)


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
