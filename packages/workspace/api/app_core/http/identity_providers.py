"""Platform administrators control availability without exposing provider credentials."""

from typing import Annotated, Literal
from uuid import UUID

from django.conf import settings
from django.contrib.auth import logout
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from ninja import Router, Status
from pydantic import Field

from app_core.identity import audit_identity, configured_sources, register_provider
from app_core.identity_contract import SsoRejected, check_namespace
from app_core.login_sessions import revoke_provider_sessions
from app_core.managed_oauth import Configuration, saved_configurations
from app_core.models import IdentityApplication, IdentityProviderRegistration, SsoAuthorizationAttempt, Workspace
from app_core.oauth_adapter import probe_provider
from app_core.protocol_config import CasEndpoints, OidcEndpoints, SamlEndpoints
from app_core.provider_management import (
    check_current, check_workspaces, decide_application, require_admin, revision_token, save_configuration,
    validate_configuration,
)
from app_core.sso import TEST_RETURN, begin_authorization
from app_core.sso_config import OAuthEndpoints, administrative_sources, deployment_providers
from .schema import ErrorResponse, OkResponse, StrictSchema
from .security import superuser_auth
from .sso import AuthorizationResponse


router = Router(tags=["auth"], by_alias=True)
PATH = "/admin/identity-providers"
MANAGE = PATH + "/manage"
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


ProviderId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
EDIT_ERRORS = ERRORS | {404: ErrorResponse, 409: ErrorResponse}


class ProviderEdit(StrictSchema):
    id: ProviderId
    revision: Revision | None
    configuration: Configuration


class TestLogin(StrictSchema):
    id: ProviderId
    revision: Revision


class ConfigurationEntry(StrictSchema):
    id: str
    owner: Literal["deployment", "database"]
    revision: Revision
    configuration: Configuration | None


class WorkspaceOption(StrictSchema):
    id: str
    name: str


class ClientReference(OAuthEndpoints):
    name: str


class OidcReference(OidcEndpoints):
    name: str


class CasReference(CasEndpoints):
    name: str


class SamlReference(SamlEndpoints):
    name: str


class ConfigurationOptions(StrictSchema):
    providers: list[ConfigurationEntry]
    workspaces: list[WorkspaceOption]
    secret_refs: list[ClientReference | OidcReference | CasReference | SamlReference]
    callback_base_url: str


class PendingApplication(StrictSchema):
    id: str
    provider_id: str
    provider_name: str
    workspace_id: str
    workspace_name: str
    display_name: str
    login_name: str
    subject_hint: str
    created_at: str
    expires_at: str


class PendingApplications(StrictSchema):
    applications: list[PendingApplication]


class ApplicationDecision(StrictSchema):
    decision: Literal["approve", "reject"]


def describe(request, source, registration):
    current = getattr(request, "login_source", None)
    enabled = registration is None or registration.enabled
    return {
        "id": source.provider_id, "displayName": source.display_name, "protocol": source.protocol,
        "enabled": enabled, "revision": revision_token(source.revision, registration),
        "isCurrentLogin": bool(enabled and current and current.provider_id == source.provider_id),
    }


@router.get(PATH, auth=superuser_auth, response={200: ManagedProviders} | ERRORS)
def list_identity_providers(request):
    if request.GET:
        return Status(400, {"error": "identity_provider_request_invalid"})
    return {"providers": [
        describe(request, source, row) for source, row in configured_sources(include_disabled=True)
    ]}


@router.get(MANAGE + "/configuration", auth=superuser_auth, response={200: ConfigurationOptions, 409: ErrorResponse} | ERRORS)
def identity_provider_configuration(request):
    if request.GET:
        return Status(400, {"error": "identity_provider_request_invalid"})
    entries = []
    deployed = deployment_providers()
    rows = IdentityProviderRegistration.objects.in_bulk([p.provider_id for p in deployed])
    for provider in deployed:
        row = rows.get(provider.provider_id)
        if row and row.owner != "deployment":
            return Status(409, {"error": "identity_provider_namespace_conflict"})
        entries.append({"id": provider.provider_id, "owner": "deployment",
                        "revision": revision_token(provider.revision, row), "configuration": None})
    for source, configuration, row in saved_configurations():
        entries.append({"id": source.provider_id, "owner": "database",
                        "revision": revision_token(source.revision, row), "configuration": configuration})
    return {
        "providers": entries,
        "workspaces": list(Workspace.objects.filter(status="active").order_by("name", "pk").values("id", "name")),
        "secretRefs": [{"name": name, **client.endpoints()} for name, client in settings.SSO_CLIENT_SECRETS.items()],
        "callbackBaseUrl": settings.WEB_ORIGIN + "/api/sso/",
    }


@router.get(MANAGE + "/applications", auth=superuser_auth, response={200: PendingApplications} | ERRORS)
def list_identity_applications(request):
    if request.GET:
        return Status(400, {"error": "identity_provider_request_invalid"})
    provider_names = {
        source.revision: source.display_name for source, _ in configured_sources()
        if source.provisioning_mode == "approval"
    }
    pending = IdentityApplication.objects.filter(
        revision_id__in=provider_names.keys(), provider__enabled=True, workspace__status="active",
        status="pending", expires_at__gt=timezone.now(),
    ).annotate(workspace_name=F("workspace__name")).order_by("created_at", "id")
    return {"applications": [{
        "id": str(row.pk), "providerId": row.provider_id, "providerName": provider_names[row.revision_id],
        "workspaceId": row.workspace_id, "workspaceName": row.workspace_name,
        "displayName": row.display_name, "loginName": row.login_name, "subjectHint": row.subject_hint,
        "createdAt": row.created_at.isoformat(), "expiresAt": row.expires_at.isoformat(),
    } for row in pending]}


@router.post(MANAGE + "/applications/{applicationId}/decision", auth=superuser_auth,
             response={200: OkResponse} | EDIT_ERRORS)
def decide_identity_application(request, applicationId: str, payload: ApplicationDecision):
    try:
        if request.GET or str(UUID(applicationId)) != applicationId:
            raise ValueError
    except ValueError:
        return Status(400, {"error": "identity_provider_request_invalid"})
    try:
        decide_application(request, applicationId, payload.decision)
        return {"ok": True}
    except SsoRejected as error:
        audit_identity("application_decision", actor_id=request.user.pk, reason=error.code)
        return Status(error.status, {"error": error.code})


def probe_connection(provider):
    match provider.source.protocol:
        case "oauth2":
            probe_provider(provider)
        case "oidc":
            from app_core.oidc_adapter import probe_oidc
            probe_oidc(provider)
        case "saml":
            from app_core.saml_adapter import probe_saml
            probe_saml(provider)
        case "cas":
            from app_core.cas_adapter import probe_cas
            probe_cas(provider)
        case _:
            raise SsoRejected("identity_provider_configuration_invalid")


def edit_provider(request, payload, *, probe=False, save=False):
    if request.GET:
        return Status(400, {"error": "identity_provider_request_invalid"})
    try:
        provider = validate_configuration(request, payload.id, payload.revision, payload.configuration)
        if probe:
            probe_connection(provider)
        if save:
            row = save_configuration(request, provider, payload.revision)
            return {"provider": describe(request, provider.source, row), "signedOut": False}
        return {"ok": True}
    except SsoRejected as error:
        return Status(error.status, {"error": error.code})


@router.post(MANAGE + "/validate", auth=superuser_auth, response={200: OkResponse} | EDIT_ERRORS)
def validate_identity_provider(request, payload: ProviderEdit):
    return edit_provider(request, payload)


@router.post(MANAGE + "/test-connection", auth=superuser_auth,
             response={200: OkResponse, 502: ErrorResponse} | EDIT_ERRORS)
def test_identity_provider_connection(request, payload: ProviderEdit):
    return edit_provider(request, payload, probe=True)


@router.post(MANAGE + "/save", auth=superuser_auth,
             response={200: ProviderUpdated, 502: ErrorResponse} | EDIT_ERRORS)
def save_identity_provider(request, payload: ProviderEdit):
    return edit_provider(request, payload, probe=True, save=True)


@router.post(MANAGE + "/test-login", auth=superuser_auth,
             response={200: AuthorizationResponse, 429: ErrorResponse} | EDIT_ERRORS)
def test_identity_provider_login(request, payload: TestLogin):
    if request.GET:
        return Status(400, {"error": "identity_provider_request_invalid"})
    try:
        return begin_authorization(request, payload.id, purpose="test", return_to=TEST_RETURN,
                                   expected_revision=payload.revision)
    except SsoRejected as error:
        if error.code == "sso_provider_unavailable":
            return Status(404, {"error": "sso_provider_not_found"})
        return Status(error.status, {"error": error.code})


@router.patch(PATH + "/{providerId}", auth=superuser_auth,
              response={200: ProviderUpdated, 404: ErrorResponse, 409: ErrorResponse} | ERRORS)
def update_identity_provider(request, providerId: str, payload: ProviderAccess):
    if request.GET:
        return Status(400, {"error": "identity_provider_request_invalid"})
    source = next(administrative_sources(providerId), None)
    if source is None:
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
    require_admin(request)
    configuration = check_current(source)
    if payload.revision != revision_token(source.revision, row):
        raise SsoRejected("identity_provider_changed", 409)
    if payload.enabled and configuration is not None:
        configuration.resolve(row.pk)
        check_workspaces(configuration, lock=True)
    signed_out = False
    if row.enabled != payload.enabled:
        row.enabled = payload.enabled
        row.access_revision += 1
        row.save(update_fields=["enabled", "access_revision"])
        if row.enabled:
            SsoAuthorizationAttempt.objects.filter(provider_id=row.pk, purpose="test").update(expires_at=timezone.now())
        else:
            IdentityApplication.objects.filter(provider=row).delete()
            revoke_provider_sessions(row.pk, actor_id=actor_id)
            current = getattr(request, "login_source", None)
            if current and current.provider_id == row.pk:
                logout(request)
                signed_out = True
        audit_identity("provider_enabled" if row.enabled else "provider_disabled",
                       actor_id=actor_id, provider=source)
    return {"provider": describe(request, source, row), "signedOut": signed_out}
