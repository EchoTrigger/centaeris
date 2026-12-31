"""Workspace administrators set the features available to a group."""
from django.db import transaction
from django.http import HttpResponse
from ninja import Router, Status
from pydantic import Field, field_validator

from app_core.feature_access import initial_items
from app_core.identity_groups import retained_only_groups
from app_core.models import WorkspaceFeaturePolicy, WorkspaceGroup
from app_core.workspace_access import (
    WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, workspace_membership_for,
)

from .response_schema import COMMON_ERROR_RESPONSES, WorkspaceNavigationItems
from .schema import StrictSchema
from .security import session_auth


router = Router(tags=["workspace-features"], by_alias=True)
PATH = "/workspaces/{workspace_id}/groups/{group_id}/features"


class GroupFeatures(StrictSchema):
    items: WorkspaceNavigationItems
    revision: int = Field(ge=0)

    @field_validator("items")
    @classmethod
    def check_items(cls, value):
        if value is not None and ("agent" not in value or len(value) != len(set(value))):
            raise ValueError("feature_policy_invalid")
        return value


def _policy(request, workspace_id, group_id, payload=None):
    if request.GET:
        return Status(400, {"error": "request_invalid"})
    authorize = locked_workspace_membership_for if payload is not None else workspace_membership_for
    actor = authorize(request.user, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES)
    if actor is None:
        return Status(404, {"error": "workspace_not_found"})
    group = WorkspaceGroup.objects.filter(workspace_id=workspace_id, pk=group_id).first()
    if group is None:
        return Status(404, {"error": "workspace_group_not_found"})
    policy = WorkspaceFeaturePolicy.objects.filter(group=group).first()
    revision = policy.revision if policy else 0
    if payload is None:
        items = policy.items if policy else None
        if items is None and group.kind == "all_members":
            items = initial_items(actor.workspace)
        return {"items": items, "revision": revision}

    if (payload.items is not None and (policy is None or policy.items is None)
            and retained_only_groups(workspace_id).filter(pk=group_id).exists()):
        return Status(400, {"error": "feature_policy_invalid"})
    if payload.items is None and group.kind == "all_members":
        return Status(400, {"error": "feature_policy_invalid"})
    if payload.revision != revision:
        return Status(409, {"error": "feature_policy_changed"})
    # The workspace lock also serializes first writes. Keep the revision when
    # resetting a custom group to inheritance so stale forms cannot recreate it.
    policy = WorkspaceFeaturePolicy(group=group, items=payload.items, revision=revision + 1)
    policy.save()
    return {"items": policy.items, "revision": policy.revision}


@router.get(PATH, auth=session_auth, response={200: GroupFeatures} | COMMON_ERROR_RESPONSES)
def read_workspace_features(request, response: HttpResponse, workspace_id: str, group_id: str):
    response["Cache-Control"] = "private, no-store"
    return _policy(request, workspace_id, group_id)


@router.put(PATH, auth=session_auth, response={200: GroupFeatures} | COMMON_ERROR_RESPONSES)
@transaction.atomic
def update_workspace_features(request, workspace_id: str, group_id: str, payload: GroupFeatures):
    return _policy(request, workspace_id, group_id, payload)
