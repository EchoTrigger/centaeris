"""Remember personal selections within a membership, subject to the current policy."""
from django.db import transaction
from django.http import HttpResponse
from ninja import Router, Status
from pydantic import ConfigDict, model_validator

from app_core.chat_policy import ChatSelection, member_policy, member_sources
from app_core.model_access import selectable_models
from app_core.models import WorkspaceChatPreference
from app_core.workspace_access import shared_submission_membership_for
from .chat_policy import ChatPreferences, EffectiveChatPolicy, PolicyRequestError, Reference, SourceSelection
from .response_schema import COMMON_ERROR_RESPONSES
from .security import session_auth


router = Router(tags=["chat-preferences"], by_alias=True)
PATH = "/workspaces/{workspace_id}/chat-preferences"


class ChatPreferenceChange(ChatPreferences):
    model_config = ConfigDict(json_schema_extra={
        "minProperties": 2,
        "dependentRequired": {"modelConfigRef": ["thinkingMode"], "thinkingMode": ["modelConfigRef"]},
    })
    model_config_ref: Reference | None = None
    thinking_mode: str | None = None
    source_ids: SourceSelection | None = None

    @model_validator(mode="after")
    def require_changes(self):
        fields = self.model_fields_set
        if fields == {"revision"} or ("model_config_ref" in fields) != ("thinking_mode" in fields):
            raise ValueError("chat_preferences_invalid")
        return self


class ChatPreferencesResponse(ChatPreferences):
    effective: EffectiveChatPolicy
    unavailable_source_count: int
    model_unavailable: bool


RESPONSES = COMMON_ERROR_RESPONSES | {200: ChatPreferencesResponse, 400: PolicyRequestError}


def _save(membership, payload, policy, models, sources):
    changes = {"revision": payload.revision + 1}
    if "model_config_ref" in payload.model_fields_set:
        if not policy.allow_switch:
            return "chat_preferences_invalid"
        model = models.filter(pk=payload.model_config_ref).first() if payload.model_config_ref else None
        if payload.model_config_ref and not model:
            return "chat_preferences_invalid"
        if payload.thinking_mode and (not model or payload.thinking_mode not in model.thinkingModes):
            return "chat_preferences_invalid"
        changes.update(model_family_id=model.familyId if model else None, thinking_mode=payload.thinking_mode)
    if "source_ids" in payload.model_fields_set:
        if not policy.allow_source_switch:
            return "chat_preferences_invalid"
        if payload.source_ids and sources.filter(pk__in=payload.source_ids).count() != len(payload.source_ids):
            return "chat_preferences_invalid"
        changes["source_ids"] = payload.source_ids

    rows = WorkspaceChatPreference.objects
    if payload.revision:
        written = rows.filter(membership=membership, revision=payload.revision).update(**changes)
    else:
        _, written = rows.get_or_create(membership=membership, defaults=changes)
    if not written:
        return "chat_preferences_changed"


def _resolved(row, policy, models, sources):
    preferred = None
    if policy.allow_switch and row.model_family_id:
        preferred = models.filter(familyId=row.model_family_id).order_by("-revision").first()
    effort = row.thinking_mode if preferred and row.thinking_mode in preferred.thinkingModes else None
    if preferred:
        if preferred != policy.model:
            policy.model = preferred
            policy.mode = preferred.thinkingMode or None
        if effort:
            policy.mode = effort
    elif policy.allow_switch and row.model_family_id:
        # An unavailable personal selection requires a new choice, even if
        # the catalog now contains exactly one other authorized model.
        policy.model = None
        policy.mode = None
    elif not policy.model and not policy.blocked:
        # Diagnostic models are available only by explicit selection.
        options = list(models.filter(provider__isnull=False)[:2])
        if len(options) == 1:
            policy.model = options[0]
            policy.mode = policy.model.thinkingMode or None

    selected = None
    missing = policy.unavailable_source_count
    if policy.allow_source_switch and row.source_ids is not None:
        selected = list(sources.filter(pk__in=row.source_ids).order_by("pk").values_list("pk", flat=True))
        missing = len(row.source_ids) - len(selected)
        policy.source_ids = tuple(selected)
    return {
        "revision": row.revision,
        "modelConfigRef": preferred.pk if preferred else None,
        "thinkingMode": effort,
        "sourceIds": selected,
        "unavailableSourceCount": missing,
        "modelUnavailable": not policy.model and bool(row.model_family_id or policy.blocked),
        "effective": policy.serialize(),
    }


@transaction.atomic
def _preferences(request, response, workspace_id, payload=None):
    response["Cache-Control"] = "private, no-store"
    if request.GET:
        return Status(400, {"error": "request_invalid"})
    member = shared_submission_membership_for(request.user, workspace_id)
    if member is None:
        return Status(404, {"error": "workspace_not_found"})
    policy = member_policy(workspace_id, member.user_id) or ChatSelection()
    if policy.blocked and not policy.can_choose_alternative:
        return Status(409, {"error": "chat_policy_unavailable"})
    models = selectable_models(workspace_id, member.user_id)
    sources = member_sources(workspace_id, member.user_id)
    if payload is not None:
        conflict = _save(member, payload, policy, models, sources)
        if conflict:
            return Status(409, {"error": conflict})
    row = WorkspaceChatPreference.objects.filter(membership=member).first()
    return _resolved(row or WorkspaceChatPreference(revision=0), policy, models, sources)


@router.get(PATH, auth=session_auth, response=RESPONSES)
def read_chat_preferences(request, response: HttpResponse, workspace_id: str):
    return _preferences(request, response, workspace_id)


@router.patch(PATH, auth=session_auth, response=RESPONSES)
def update_chat_preferences(request, response: HttpResponse, workspace_id: str, payload: ChatPreferenceChange):
    return _preferences(request, response, workspace_id, payload)
