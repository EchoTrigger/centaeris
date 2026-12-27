"""Platform administration of an incoming SCIM connection."""
import secrets
from typing import Literal

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from ninja import Router, Status

from app_core.directory_identity import reconcile_directory_links
from app_core.identity import register_provider
from app_core.identity_contract import SsoRejected, check_namespace
from app_core.identity_groups import refresh_directory_groups
from app_core.login_sessions import digest
from app_core.models import (
    DirectoryConnection, DirectoryGroup, DirectoryUser, ExternalIdentity, IdentityApplication,
    IdentityAuditEvent, IdentityProviderRegistration, IdentitySubjectState,
)
from app_core.provider_management import check_current, require_admin, revision_token
from app_core.sso_config import administrative_sources, provider_for

from .identity_providers import EDIT_ERRORS, PATH, Revision
from .schema import StrictSchema
from .security import superuser_auth


router = Router(tags=["auth"], by_alias=True)
DIRECTORY = PATH + "/{providerId}/directory"


class DirectorySettings(StrictSchema):
    provider_revision: Revision
    revision: Revision
    activation_revision: Revision
    base_url: str
    managed: bool
    has_token: bool
    last_sync_at: str | None
    user_count: int
    group_count: int
    linked_count: int
    unmatched_count: int
    conflict_count: int


class DirectoryAction(StrictSchema):
    revision: Revision
    action: Literal["rotate", "revoke", "enable", "disable"]


class DirectoryResult(StrictSchema):
    directory: DirectorySettings
    token: str | None


def _source(request, provider_id):
    if request.GET:
        raise SsoRejected("identity_provider_request_invalid")
    source = next(administrative_sources(provider_id), None)
    if not source or source.protocol not in {"oidc", "saml"}:
        raise SsoRejected("directory_unavailable", 404)
    return source


def _settings(source, registration, directory):
    provider_id = source.provider_id
    if registration:
        check_namespace(registration, source)
    people = DirectoryUser.objects.filter(connection_id=provider_id, deleted_at__isnull=True)
    identities = ExternalIdentity.objects.filter(provider_id=provider_id)
    links = people.filter(
        identity__provider_id=provider_id, identity__provider_fingerprint=source.fingerprint,
        identity__user_id=F("linked_user_id"), subject_digest__isnull=False,
    )
    linked = links.count()
    unmatched = identities.exclude(pk__in=links.values("identity_id")).count()
    disabled = IdentitySubjectState.objects.filter(provider_id=provider_id, enabled=False)
    inactive_relink = ~Q(previous_identity_id="") & Q(identity__user__is_active=False)
    conflicts = links.filter(
        Q(active=False) | Q(subject_digest__in=disabled.values("subject_digest")) | inactive_relink
    ).count()
    conflicts += IdentityApplication.objects.filter(
        provider_id=provider_id, revision_id=source.revision, status__in=["pending", "approved"],
        expires_at__gt=timezone.now(),
    ).count()
    # Ordinary sync traffic must not prevent an administrator from stopping it.
    current = revision_token(source.revision, registration)
    control = directory.control_generation if directory else 0
    revision = digest("directory-control", f"{current}:{control}")
    generation = directory.generation if directory else 0
    snapshot = digest("directory-activation", f"{revision}:{generation}:{linked}:{unmatched}:{conflicts}")
    return {
        "providerRevision": current, "revision": revision, "activationRevision": snapshot,
        "baseUrl": settings.WEB_ORIGIN.rstrip("/") + "/api/scim/v2",
        "managed": bool(directory and directory.managed), "hasToken": bool(directory and directory.token_digest),
        "lastSyncAt": directory.last_sync_at.isoformat() if directory and directory.last_sync_at else None,
        "userCount": people.count(),
        "groupCount": DirectoryGroup.objects.filter(connection_id=provider_id, deleted_at__isnull=True).count(),
        "linkedCount": linked, "unmatchedCount": unmatched,
        "conflictCount": 0 if directory and directory.managed else conflicts,
    }


@router.get(DIRECTORY, auth=superuser_auth, response={200: DirectorySettings} | EDIT_ERRORS)
def directory_settings(request, providerId: str):
    try:
        source = _source(request, providerId)
        registration = IdentityProviderRegistration.objects.filter(pk=providerId).first()
        return _settings(source, registration, DirectoryConnection.objects.filter(pk=providerId).first())
    except SsoRejected as error:
        return Status(error.status, {"error": error.code})


@transaction.atomic
def _update(request, source, payload):
    register_provider(source)
    registration = IdentityProviderRegistration.objects.select_for_update().get(pk=source.provider_id)
    require_admin(request)
    check_current(source)
    directory, _ = DirectoryConnection.objects.select_for_update().get_or_create(provider=registration)
    state = _settings(source, registration, directory)
    action = payload.action
    expected = state["activationRevision" if action == "enable" else "revision"]
    if expected != payload.revision:
        raise SsoRejected("directory_changed", 409)
    if action in {"rotate", "enable"}:
        if (not registration.enabled or registration.active_revision != source.revision
                or provider_for(registration.pk).source.revision != source.revision):
            raise SsoRejected("directory_unavailable", 409)
    token = None
    if action == "rotate":
        token = "cdir_" + secrets.token_urlsafe(32)
        directory.token_digest = digest("scim-token", token)
    elif action == "revoke":
        if not directory.token_digest:
            raise SsoRejected("directory_changed", 409)
        directory.token_digest = None
    else:
        enable = action == "enable"
        if directory.managed == enable:
            raise SsoRejected("directory_changed", 409)
        if enable and (not directory.token_digest or not state["userCount"]
                       or state["unmatchedCount"] or state["conflictCount"]):
            raise SsoRejected("directory_not_ready", 409)
        directory.managed = enable
        directory.managed_at = timezone.now()
        if not enable:
            directory.token_digest = None
    directory.control_generation += 1
    directory.save()
    if action == "enable":
        reconcile_directory_links(directory)
    if action in {"enable", "disable"}:
        refresh_directory_groups(directory, actor_id=request.user.pk)
    IdentityAuditEvent.objects.create(
        action="directory_" + action, outcome="success", actor_id=request.user.pk,
        provider_id=registration.pk, resource_type="directory", resource_id=registration.pk,
        revision=source.revision,
    )
    return {"directory": _settings(source, registration, directory), "token": token}


@router.post(DIRECTORY, auth=superuser_auth, response={200: DirectoryResult} | EDIT_ERRORS)
def update_directory(request, providerId: str, payload: DirectoryAction):
    try:
        return _update(request, _source(request, providerId), payload)
    except SsoRejected as error:
        return Status(error.status, {"error": error.code})
