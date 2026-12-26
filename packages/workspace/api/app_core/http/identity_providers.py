"""Platform administrators control availability without exposing provider credentials."""

from typing import Annotated

from django.contrib.auth import get_user_model, logout
from django.db import transaction
from ninja import Router, Status
from pydantic import Field

from app_core.identity import audit_identity, configured_sources, locked_actor, register_provider
from app_core.identity_contract import SsoRejected, check_namespace
from app_core.login_sessions import digest, revoke_provider_sessions
from app_core.models import IdentityProviderRegistration
from app_core.sso_config import provider_for
from .schema import ErrorResponse, StrictSchema
from .security import superuser_auth


router = Router(tags=["auth"], by_alias=True)
PATH = "/admin/identity-providers"
ERRORS = {400: ErrorResponse, 401: ErrorResponse, 403: ErrorResponse, 503: ErrorResponse}
Revision = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ProviderAccess(StrictSchema):
    enabled: bool
    revision: Revision


class ManagedProvider(ProviderAccess):
    id: str
    display_name: str
    protocol: str
    is_current_login: bool


class ManagedProviders(StrictSchema):
    providers: list[ManagedProvider]


class ProviderUpdated(StrictSchema):
    provider: ManagedProvider
    signed_out: bool


def access_revision(source, registration):
    # Bind the version to both the deployment configuration and every admin change.
    generation = registration.access_revision if registration else 0
    return digest("provider-access", f"{source.revision}:{generation}")


def describe(request, source, registration):
    current = getattr(request, "login_source", None)
    enabled = registration is None or registration.enabled
    return {
        "id": source.provider_id, "displayName": source.display_name, "protocol": source.protocol,
        "enabled": enabled, "revision": access_revision(source, registration),
        "isCurrentLogin": bool(enabled and current and current.provider_id == source.provider_id),
    }


@router.get(PATH, auth=superuser_auth, response={200: ManagedProviders} | ERRORS)
def list_identity_providers(request):
    if request.GET:
        return Status(400, {"error": "identity_provider_request_invalid"})
    return {"providers": [
        describe(request, source, row) for source, row in configured_sources(include_disabled=True)
    ]}


@router.patch(PATH + "/{providerId}", auth=superuser_auth,
              response={200: ProviderUpdated, 404: ErrorResponse, 409: ErrorResponse} | ERRORS)
def update_identity_provider(request, providerId: str, payload: ProviderAccess):
    if request.GET:
        return Status(400, {"error": "identity_provider_request_invalid"})
    try:
        source = provider_for(providerId).source
    except SsoRejected:
        return Status(404, {"error": "sso_provider_not_found"})
    try:
        return change_access(request, source, payload)
    except SsoRejected as error:
        if error.code == "sso_provider_changed":
            return Status(409, {"error": "identity_provider_changed"})
        return Status(error.status, {"error": error.code})


@transaction.atomic
def change_access(request, source, payload):
    # Use the callback lock order. No login can commit between disable and revocation.
    register_provider(source)
    row = IdentityProviderRegistration.objects.select_for_update().get(pk=source.provider_id)
    check_namespace(row, source)
    actor_id = request.user.pk
    users = get_user_model().objects.select_for_update().in_bulk([actor_id])
    if not locked_actor(request, users):
        raise SsoRejected("authentication_required", 401)
    if not users[actor_id].is_superuser:
        raise SsoRejected("superuser_required", 403)
    if payload.revision != access_revision(source, row):
        raise SsoRejected("identity_provider_changed", 409)
    signed_out = False
    if row.enabled != payload.enabled:
        row.enabled = payload.enabled
        row.access_revision += 1
        row.save(update_fields=["enabled", "access_revision"])
        if not row.enabled:
            revoke_provider_sessions(row.pk, actor_id=actor_id)
            current = getattr(request, "login_source", None)
            if current and current.provider_id == row.pk:
                logout(request)
                signed_out = True
        audit_identity("provider_enabled" if row.enabled else "provider_disabled",
                       actor_id=actor_id, provider=source)
    return {"provider": describe(request, source, row), "signedOut": signed_out}
