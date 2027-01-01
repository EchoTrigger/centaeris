"""Workspace administration of sign-in rules and restricted library audiences."""
from uuid import UUID

from django.core import signing
from django.db import transaction
from ninja import Body, Router, Status
from pydantic import Field

from app_core.identity_contract import SsoRejected
from app_core.identity_group_lifecycle import apply_change, prepare_change, preview_change
from app_core.identity_group_receipts import RuleRequest
from app_core.identity_groups import active_group_matches, retained_only_groups
from app_core.models import IdentityAuditEvent, Source, SourceAudience, WorkspaceGroup, WorkspaceMembership
from app_core.workspace_access import WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, workspace_membership_for

from .identity_group_catalog import candidate_draft, catalog, editor_revision, revision as _revision
from .identity_group_observation import observe
from .identity_group_schema import (
    ChangeExclusiveSet, ContributingRules, DeleteRule, GroupOption, HistoricalRuleResult, PreviewRequest,
    RuleAction, RuleDetails, RuleEditor, RuleFieldError, RulePreview, RuleResult, SaveRule,
)
from .response_schema import COMMON_ERROR_RESPONSES
from .schema import ErrorResponse, StrictSchema
from .security import session_auth


router = Router(tags=["workspace-members"], by_alias=True)
RULES = "/workspaces/{workspace_id}/identity-groups"
RULE = RULES + "/rules/{rule_id}"
AUDIENCE = "/workspaces/{workspace_id}/sources/{source_id}/audience"
CONFIRMATION_SALT = "workspace.identity-groups.confirmation.v2"
WRITE_RESULT = RuleResult | HistoricalRuleResult
RULE_ERRORS = COMMON_ERROR_RESPONSES | {400: RuleFieldError | ErrorResponse}


class AudienceUpdate(StrictSchema):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    group_ids: list[str] = Field(json_schema_extra={"uniqueItems": True})


class AudienceEditor(AudienceUpdate):
    groups: list[GroupOption]


def _admin(request, workspace_id, *, lock=False):
    lookup = locked_workspace_membership_for if lock else workspace_membership_for
    return lookup(request.user, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES)


@router.get(RULES, auth=session_auth, response={200: RuleEditor} | COMMON_ERROR_RESPONSES)
def workspace_identity_groups(request, workspace_id: str):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    return catalog(workspace_id)[0]


@router.get(RULE, auth=session_auth, response={200: RuleDetails} | COMMON_ERROR_RESPONSES)
def identity_group_rule(request, workspace_id: str, rule_id: str):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    editor, published = catalog(workspace_id)
    for item in editor["rules"]:
        if item["ruleId"] == rule_id:
            return {"revision": editor["revision"], "item": item, "published": published.get(rule_id)}
    return Status(404, {"error": "identity_group_rule_not_found"})


@router.get(RULES + "/groups/{group_id}/members/{membership_id}/rules", auth=session_auth,
            response={200: ContributingRules} | COMMON_ERROR_RESPONSES)
def contributing_identity_group_rules(request, workspace_id: str, group_id: str, membership_id: str):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    if (not WorkspaceMembership.objects.filter(workspace_id=workspace_id, pk=membership_id).exists()
            or not WorkspaceGroup.objects.filter(workspace_id=workspace_id, kind="custom", pk=group_id).exists()):
        return Status(404, {"error": "identity_group_rule_not_found"})
    ids = active_group_matches(workspace_id).filter(
        verification__membership_id=membership_id, rule__target_id=group_id, rule__definition__deleted_at=None,
    ).values_list("rule__definition_id", flat=True)
    return {"ruleIds": sorted(set(map(str, ids)))}


def _failure(error):
    body = {"error": error.code}
    if error.code == "identity_group_expression_invalid":
        body["field"] = "rule.condition.expression"
    return Status(error.status, body)


def _validate_revision(workspace_id, revision):
    if revision != editor_revision(workspace_id):
        raise SsoRejected("identity_groups_changed", 409)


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
        change.exclusive_set, preview.fingerprint, preview.impact,
    ])


def _check_confirmation(change, payload, preview):
    try:
        token = signing.loads(payload.confirmation, salt=CONFIRMATION_SALT, max_age=300, fallback_keys=[])
    except signing.BadSignature:
        raise SsoRejected("identity_groups_changed", 409) from None
    if token != _binding(change, payload.revision, preview):
        raise SsoRejected("identity_groups_changed", 409)


@router.post(RULES + "/preview", auth=session_auth, response={200: RulePreview} | RULE_ERRORS)
def preview_identity_groups(request, workspace_id: str, payload: Body[PreviewRequest]):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    try:
        change = _prepare(request.user, workspace_id, payload.intent, payload,
                          getattr(payload, "rule_id", None), getattr(payload, "group_id", None))
        preview = preview_change(change, validate=lambda: _validate_revision(workspace_id, payload.revision))
        test = observe(change, payload) if payload.intent == "test" and not preview.conflicts else None
        token = None
        if payload.intent not in ("save", "test") and not preview.conflicts:
            token = signing.dumps(_binding(change, payload.revision, preview), salt=CONFIRMATION_SALT)
        return {
            "affectedGroupIds": preview.affected_group_ids, "conflicts": preview.conflicts,
            "impact": preview.impact, "test": test, "confirmation": token,
        }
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


@router.post(RULES + "/rules", auth=session_auth, response={201: WRITE_RESULT} | RULE_ERRORS)
def create_identity_group_rule(request, workspace_id: str, payload: SaveRule):
    return _write(request, workspace_id, payload, "save")


@router.put(RULE, auth=session_auth, response={200: WRITE_RESULT} | RULE_ERRORS)
def update_identity_group_rule(request, workspace_id: str, rule_id: str, payload: SaveRule):
    return _write(request, workspace_id, payload, "save", rule_id=rule_id)


@router.post(RULE + "/activate", auth=session_auth, response={200: WRITE_RESULT} | RULE_ERRORS)
def activate_identity_group_rule(request, workspace_id: str, rule_id: str, payload: RuleAction):
    return _write(request, workspace_id, payload, "activate", rule_id=rule_id)


@router.post(RULE + "/deactivate", auth=session_auth, response={200: WRITE_RESULT} | RULE_ERRORS)
def deactivate_identity_group_rule(request, workspace_id: str, rule_id: str, payload: RuleAction):
    return _write(request, workspace_id, payload, "deactivate", rule_id=rule_id)


@router.post(RULE + "/revoke", auth=session_auth, response={200: WRITE_RESULT} | RULE_ERRORS)
def revoke_identity_group_rule(request, workspace_id: str, rule_id: str, payload: RuleAction):
    return _write(request, workspace_id, payload, "revoke", rule_id=rule_id)


@router.post(RULE + "/delete", auth=session_auth, response={200: WRITE_RESULT} | RULE_ERRORS)
def delete_identity_group_rule(request, workspace_id: str, rule_id: str, payload: DeleteRule):
    return _write(request, workspace_id, payload, "delete", rule_id=rule_id)


@router.put(RULES + "/groups/{group_id}/exclusive-set", auth=session_auth, response={200: WRITE_RESULT} | RULE_ERRORS)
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
