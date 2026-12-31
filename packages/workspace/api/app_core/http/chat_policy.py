"""Workspace administrators edit defaults. Members receive only their own selection."""
from typing import Annotated

from django.db import transaction
from django.http import HttpResponse
from ninja import Router, Status
from pydantic import Field, field_validator

from app_core.chat_policy import ChatSelection, member_policy, policy_rows
from app_core.chat_policy_admin import clears_stale_target, inspect_policy, save_policy, serialize_policy
from app_core.effective_groups import active_members, group_assignments
from app_core.identity_groups import retained_only_groups
from app_core.models import WorkspaceChatPolicy, WorkspaceGroup, validate_thinking_mode
from app_core.workspace_access import (
    WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, shared_submission_membership_for,
)
from .response_schema import COMMON_ERROR_RESPONSES
from .schema import ErrorResponse, SourceId, StrictSchema
from .security import session_auth


router = Router(tags=["chat-policy"], by_alias=True)
GROUP_PATH = "/workspaces/{workspace_id}/groups/{group_id}/chat-policy"
Reference = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")]


SourceSelection = Annotated[list[SourceId], Field(max_length=16, json_schema_extra={"uniqueItems": True})]


class ChatPreferences(StrictSchema):
    revision: int = Field(ge=0, le=9007199254740991)
    model_config_ref: Reference | None
    thinking_mode: str | None
    source_ids: SourceSelection | None

    @field_validator("source_ids")
    @classmethod
    def check_sources(cls, value):
        if value is None:
            return None
        if len(set(value)) != len(value):
            raise ValueError("invalid_source_ids")
        return sorted(value)

    @field_validator("thinking_mode")
    @classmethod
    def check_mode(cls, value):
        if value is not None:
            validate_thinking_mode(value)
        return value


class ChatPolicy(ChatPreferences):
    priority: int = Field(ge=0, le=100)
    allow_model_switch: bool | None
    allow_source_switch: bool | None


class SavedChatPolicy(ChatPolicy):
    # Let administrators read and edit earlier selections without changing their order.
    priority: int = Field(ge=0, le=2147483647)


class ChatPolicyPreview(ChatPolicy):
    membership_id: Reference | None = None


class PolicyModel(StrictSchema):
    id: str
    display_name: str
    thinking_mode: str | None
    thinking_modes: list[str]


class PolicySource(StrictSchema):
    id: str
    name: str


class ChatPolicyIssue(StrictSchema):
    code: str
    group_ids: list[str]


class EffectiveChatPolicy(StrictSchema):
    model_config_ref: str | None
    allow_model_switch: bool
    allow_source_switch: bool
    thinking_mode: str | None
    source_ids: list[SourceId]


class ChatPolicyEnvelope(StrictSchema):
    policy: SavedChatPolicy
    inherited_model_config_ref: str | None
    effective: EffectiveChatPolicy
    models: list[PolicyModel]
    sources: list[PolicySource]
    issues: list[ChatPolicyIssue]


class PolicyConflict(ErrorResponse):
    issues: list[ChatPolicyIssue]


class PolicyRequestError(ErrorResponse):
    fields: list[str] = Field(default_factory=list)


ADMIN_RESPONSES = COMMON_ERROR_RESPONSES | {200: ChatPolicyEnvelope, 400: PolicyRequestError, 409: PolicyConflict}


@transaction.atomic
def _admin_policy(request, workspace_id, group_id, payload=None, *, preview=False):
    if request.GET:
        return Status(400, {"error": "request_invalid"})
    if payload is not None and not preview:
        actor = locked_workspace_membership_for(request.user, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES)
    else:
        actor = shared_submission_membership_for(request.user, workspace_id)
    if actor is None or actor.role not in WORKSPACE_ADMIN_ROLES:
        return Status(404, {"error": "workspace_not_found"})
    group = WorkspaceGroup.objects.filter(workspace_id=workspace_id, pk=group_id).first()
    if group is None:
        return Status(404, {"error": "workspace_group_not_found"})
    member = None
    if preview and payload.membership_id is not None:
        members = active_members(workspace_id).filter(pk=payload.membership_id)
        member = members.first()
        if member is None or (group.kind == "custom" and not group_assignments(workspace_id, members, [group.pk]).exists()):
            return Status(404, {"error": "workspace_member_not_found"})

    rows = policy_rows(workspace_id)
    previous = rows.get(group.pk)
    row = previous or WorkspaceChatPolicy(group=group, revision=0)
    if payload is not None:
        if payload.revision != row.revision:
            return Status(409, {"error": "chat_policy_changed", "issues": []})
        if (retained_only_groups(workspace_id).filter(pk=group_id).exists()
                and (not previous or (payload.model_config_ref and payload.model_config_ref != previous.model_config_id)
                     or set(payload.source_ids or ()) - set(previous.source_ids or ()))):
            return Status(409, {"error": "chat_policy_invalid", "issues": []})
        row = WorkspaceChatPolicy(
            group=group, revision=payload.revision, priority=payload.priority, model_config_id=payload.model_config_ref,
            allow_model_switch=payload.allow_model_switch, allow_source_switch=payload.allow_source_switch,
            thinking_mode=payload.thinking_mode, source_ids=payload.source_ids,
        )
    rows[group.pk] = row
    result = inspect_policy(rows, group, member)
    if payload is not None and not preview:
        if result["issues"] and not clears_stale_target(previous, row, rows, result):
            return Status(409, {"error": "chat_policy_invalid", "issues": result["issues"]})
        save_policy(row, request.user)
        result["policy"] = serialize_policy(row)
    return result


@router.get(GROUP_PATH, auth=session_auth, response=ADMIN_RESPONSES)
def read_chat_policy(request, response: HttpResponse, workspace_id: str, group_id: str):
    response["Cache-Control"] = "private, no-store"
    return _admin_policy(request, workspace_id, group_id)


@router.put(GROUP_PATH, auth=session_auth, response=ADMIN_RESPONSES)
def update_chat_policy(request, workspace_id: str, group_id: str, payload: ChatPolicy):
    return _admin_policy(request, workspace_id, group_id, payload)


@router.post(GROUP_PATH + "/preview", auth=session_auth, response=ADMIN_RESPONSES)
def preview_chat_policy(request, workspace_id: str, group_id: str, payload: ChatPolicyPreview):
    return _admin_policy(request, workspace_id, group_id, payload, preview=True)


@router.get("/workspaces/{workspace_id}/chat-policy", auth=session_auth,
            response={200: EffectiveChatPolicy} | COMMON_ERROR_RESPONSES)
def read_effective_chat_policy(request, response: HttpResponse, workspace_id: str):
    response["Cache-Control"] = "private, no-store"
    if request.GET:
        return Status(400, {"error": "request_invalid"})
    with transaction.atomic():
        if shared_submission_membership_for(request.user, workspace_id) is None:
            return Status(404, {"error": "workspace_not_found"})
        selection = member_policy(workspace_id, request.user.pk) or ChatSelection()
        if selection.blocked:
            return Status(409, {"error": "chat_policy_unavailable"})
        return selection.serialize()
