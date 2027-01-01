"""Workspace administration of sign-in rules and restricted library audiences."""
from datetime import timedelta
from uuid import UUID

from django.core import signing
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from ninja import Body, Router, Status
from pydantic import Field

from app_core.identity_contract import SsoRejected
from app_core.identity_group_lifecycle import (
    InvalidRuleState, apply_change, prepare_change, preview_change, rule_snapshot,
)
from app_core.identity_group_receipts import RequestIdReused, RuleRequest, impact_subject
from app_core.identity_groups import retained_only_groups
from app_core.models import IdentityAuditEvent, Source, SourceAudience, WorkspaceGroup
from app_core.workspace_access import WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, workspace_membership_for

from .identity_group_catalog import (
    candidate_draft, details, editor_revision, group_rules, index, member_rules, options, revision as _revision,
    search_rules,
)
from .identity_group_observation import observe
from .identity_group_read_schema import (
    GroupRules, MemberRules, RuleDetails, RuleIndex, RuleOptions, RuleSearch, RuleSearchResult,
)
from .identity_group_schema import (
    AppliedRule, ChangeExclusiveSet, DeleteRule, GroupOption, HistoricalRuleResult, PreviewRequest,
    RuleAction, RuleChangeError, RuleFieldError, RulePreview, SaveRule, SavedRule,
)
from .response_schema import COMMON_ERROR_RESPONSES
from .schema import ErrorResponse, StrictSchema
from .security import session_auth


router = Router(tags=["workspace-members"], by_alias=True)
RULES = "/workspaces/{workspace_id}/identity-groups"
RULE = RULES + "/rules/{rule_id}"
AUDIENCE = "/workspaces/{workspace_id}/sources/{source_id}/audience"
CONFIRMATION_SALT = "workspace.identity-groups.confirmation.v3"
CONFIRMATION_LIFETIME = timedelta(minutes=5)
READ_ERRORS = {401: ErrorResponse, 403: ErrorResponse, 404: ErrorResponse, 500: ErrorResponse}
RULE_ERRORS = READ_ERRORS | {400: RuleFieldError | ErrorResponse, 409: RuleChangeError, 503: ErrorResponse}
SAVE_RESULT = SavedRule | HistoricalRuleResult
ACTION_RESULT = AppliedRule | HistoricalRuleResult


class AudienceUpdate(StrictSchema):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    group_ids: list[str] = Field(json_schema_extra={"uniqueItems": True})


class AudienceEditor(AudienceUpdate):
    groups: list[GroupOption]


def _admin(request, workspace_id, *, lock=False):
    lookup = locked_workspace_membership_for if lock else workspace_membership_for
    return lookup(request.user, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES)


@router.get(RULES, auth=session_auth, operation_id="identityRuleIndex", response={200: RuleIndex} | READ_ERRORS)
def workspace_identity_groups(request, response: HttpResponse, workspace_id: str):
    response["Cache-Control"] = "no-store"
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    return index(workspace_id)


@router.get(RULES + "/options", auth=session_auth, operation_id="identityRuleOptions",
            response={200: RuleOptions} | READ_ERRORS)
def identity_rule_options(request, response: HttpResponse, workspace_id: str):
    response["Cache-Control"] = "no-store"
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    return options(workspace_id)


@router.post(RULES + "/rules/search", auth=session_auth, operation_id="searchIdentityRules",
             response={200: RuleSearchResult, 400: ErrorResponse, 409: RuleChangeError} | READ_ERRORS)
def search_identity_rules(request, response: HttpResponse, workspace_id: str, payload: RuleSearch):
    response["Cache-Control"] = "no-store"
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    result = search_rules(workspace_id, payload)
    if result is None:
        return Status(409, {"error": "identity_groups_changed", "reason": "revisionChanged"})
    return result


@router.get(RULE, auth=session_auth, operation_id="identityRuleDetails", response={200: RuleDetails} | READ_ERRORS)
def identity_group_rule(request, response: HttpResponse, workspace_id: str, rule_id: str):
    response["Cache-Control"] = "no-store"
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    return details(workspace_id, rule_id) or Status(404, {"error": "identity_group_rule_not_found"})


@router.get(RULES + "/groups/{group_id}/rules", auth=session_auth, operation_id="identityGroupRules",
            response={200: GroupRules} | READ_ERRORS)
def group_identity_rules(request, response: HttpResponse, workspace_id: str, group_id: str):
    response["Cache-Control"] = "no-store"
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    return group_rules(workspace_id, group_id) or Status(404, {"error": "identity_group_rule_not_found"})


@router.get(RULES + "/groups/{group_id}/members/{membership_id}/rules", auth=session_auth,
            operation_id="identityMemberRules", response={200: MemberRules} | READ_ERRORS)
def contributing_identity_group_rules(
    request, response: HttpResponse, workspace_id: str, group_id: str, membership_id: str,
):
    response["Cache-Control"] = "no-store"
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    result = member_rules(workspace_id, group_id, membership_id)
    return result or Status(404, {"error": "identity_group_rule_not_found"})


class _Changed(SsoRejected):
    def __init__(self, reason):
        super().__init__("identity_groups_changed", 409)
        self.reason = reason


def _failure(error):
    body = {"error": error.code}
    if error.code == "identity_group_expression_invalid":
        body["field"] = "rule.condition.expression"
    if error.status == 409:
        if isinstance(error, RequestIdReused):
            body["reason"] = "requestIdReused"
        elif isinstance(error, _Changed):
            body["reason"] = error.reason
        else:
            body["reason"] = "invalidState" if error.code == "identity_groups_conflict" else "impactChanged"
    return Status(error.status, body)


def _validate_revision(workspace_id, revision):
    if revision != editor_revision(workspace_id):
        raise _Changed("revisionChanged")


def _prepare(actor, workspace_id, intent, payload, rule_id, group_id):
    _validate_revision(workspace_id, payload.revision)
    if rule_id is not None:
        try:
            if str(UUID(rule_id)) != rule_id:
                raise ValueError
        except ValueError:
            raise SsoRejected("identity_group_rule_not_found", 404) from None
    if intent in ("save", "test"):
        rule = payload.rule
        return prepare_change(
            actor, workspace_id, intent, rule_id=rule_id, provider_id=rule.provider_id, name=rule.name,
            draft=candidate_draft(workspace_id, rule),
        )
    return prepare_change(
        actor, workspace_id, intent, rule_id=rule_id, group_id=group_id,
        exclusive_set=getattr(payload, "exclusive_set", ""),
        remove_assignments=getattr(payload, "remove_assignments", False),
    )


def _binding(change, revision, preview):
    return _revision([
        change.actor.pk, change.workspace_id, revision, change.intent,
        str(change.rule.pk) if change.rule else None, change.remove_assignments, change.group_id,
        change.exclusive_set, preview.fingerprint, preview.impact, preview.retention,
    ])


def _check_confirmation(change, payload, preview):
    try:
        token = signing.loads(
            payload.confirmation, salt=CONFIRMATION_SALT, max_age=CONFIRMATION_LIFETIME, fallback_keys=[],
        )
    except signing.SignatureExpired:
        raise _Changed("confirmationExpired") from None
    except signing.BadSignature:
        raise _Changed("impactChanged") from None
    if token != _binding(change, payload.revision, preview):
        raise _Changed("impactChanged")


@router.post(RULES + "/preview", auth=session_auth, operation_id="identityRulePreview",
             response={200: RulePreview} | RULE_ERRORS)
def preview_identity_groups(request, response: HttpResponse, workspace_id: str, payload: Body[PreviewRequest]):
    response["Cache-Control"] = "no-store"
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    base = {"intent": payload.intent, "revision": payload.revision}
    rule_id = getattr(payload, "rule_id", None)
    group_id = getattr(payload, "group_id", None)
    try:
        change = _prepare(request.user, workspace_id, payload.intent, payload, rule_id, group_id)
        with rule_snapshot() as at:
            _validate_revision(workspace_id, payload.revision)
            preview = preview_change(change)
            if preview.conflicts:
                return {**base, "kind": "conflict", "issues": preview.conflicts}
            if payload.intent == "save":
                return {**base, "kind": "validation", "affectedGroupIds": preview.affected_group_ids}
            if payload.intent == "test":
                return {**base, "kind": "test", "result": observe(change, payload.observation, at)}
        expires_at = timezone.now().replace(microsecond=0) + CONFIRMATION_LIFETIME
        return {
            **base, "kind": "impact", "subject": impact_subject(rule_id, group_id), "impact": preview.impact,
            "confirmation": signing.dumps(_binding(change, payload.revision, preview), salt=CONFIRMATION_SALT),
            "expiresAt": expires_at.isoformat(), "retention": preview.retention,
        }
    except InvalidRuleState as error:
        return {**base, "kind": "conflict", "issues": [
            {"scope": "rule", "ruleId": rule_id, "reason": error.reason},
        ]}
    except SsoRejected as error:
        return _failure(error)


def _apply(operation, change, payload):
    def check(preview):
        # A concurrent retry may have committed since preflight. Return its receipt
        # only after the losing transaction has released its locks.
        if operation.replay(locked=True) is not None:
            raise SsoRejected("identity_groups_changed", 409)
        _validate_revision(change.workspace_id, payload.revision)
        if change.intent != "save":
            _check_confirmation(change, payload, preview)

    with transaction.atomic():
        rule_id, preview = apply_change(change, check=check, request_id=UUID(payload.request_id))
        revision = editor_revision(change.workspace_id)
        if change.intent != "save":
            # The confirmation may have expired while the mutation was in progress.
            _check_confirmation(change, payload, preview)
        return operation.record({"revision": revision, "ruleId": rule_id, "impact": preview.impact})


def _write(request, workspace_id, payload, intent, *, rule_id=None, group_id=None):
    creating = intent == "save" and rule_id is None
    action = ("create" if creating else "update") if intent == "save" else intent
    operation = RuleRequest(request.user, workspace_id, action, rule_id or group_id,
                            payload.model_dump(mode="json", by_alias=True))
    try:
        result = operation.replay()
        if result is None:
            try:
                change = _prepare(request.user, workspace_id, intent, payload, rule_id, group_id)
                result = _apply(operation, change, payload)
            except SsoRejected:
                result = operation.replay()
                if result is None:
                    raise
        return Status(201 if creating else 200, result)
    except SsoRejected as error:
        return _failure(error)


@router.post(RULES + "/rules", auth=session_auth, operation_id="createIdentityRule",
             response={201: SAVE_RESULT} | RULE_ERRORS)
def create_identity_group_rule(request, workspace_id: str, payload: SaveRule):
    return _write(request, workspace_id, payload, "save")


@router.put(RULE, auth=session_auth, operation_id="updateIdentityRule",
            response={200: SAVE_RESULT} | RULE_ERRORS)
def update_identity_group_rule(request, workspace_id: str, rule_id: str, payload: SaveRule):
    return _write(request, workspace_id, payload, "save", rule_id=rule_id)


@router.post(RULE + "/activate", auth=session_auth, operation_id="activateIdentityRule",
             response={200: ACTION_RESULT} | RULE_ERRORS)
def activate_identity_group_rule(request, workspace_id: str, rule_id: str, payload: RuleAction):
    return _write(request, workspace_id, payload, "activate", rule_id=rule_id)


@router.post(RULE + "/deactivate", auth=session_auth, operation_id="deactivateIdentityRule",
             response={200: ACTION_RESULT} | RULE_ERRORS)
def deactivate_identity_group_rule(request, workspace_id: str, rule_id: str, payload: RuleAction):
    return _write(request, workspace_id, payload, "deactivate", rule_id=rule_id)


@router.post(RULE + "/revoke", auth=session_auth, operation_id="revokeIdentityRule",
             response={200: ACTION_RESULT} | RULE_ERRORS)
def revoke_identity_group_rule(request, workspace_id: str, rule_id: str, payload: RuleAction):
    return _write(request, workspace_id, payload, "revoke", rule_id=rule_id)


@router.post(RULE + "/delete", auth=session_auth, operation_id="deleteIdentityRule",
             response={200: ACTION_RESULT} | RULE_ERRORS)
def delete_identity_group_rule(request, workspace_id: str, rule_id: str, payload: DeleteRule):
    return _write(request, workspace_id, payload, "delete", rule_id=rule_id)


@router.put(RULES + "/groups/{group_id}/exclusive-set", auth=session_auth, operation_id="changeIdentityExclusiveSet",
            response={200: ACTION_RESULT} | RULE_ERRORS)
def change_identity_group_exclusive_set(request, workspace_id: str, group_id: str, payload: ChangeExclusiveSet):
    return _write(request, workspace_id, payload, "changeExclusiveSet", group_id=group_id)


def _audience(source):
    selected = list(source.audience.order_by("group_id").values_list("group_id", flat=True))
    unavailable = retained_only_groups(source.workspace_id).exclude(pk__in=selected)
    groups = list(WorkspaceGroup.objects.filter(
        workspace_id=source.workspace_id, kind="custom", identity_group__isnull=False,
    ).exclude(pk__in=unavailable).order_by("pk").values("id", "name"))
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
