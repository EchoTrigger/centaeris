from ninja import Router, Status
from pydantic import Field

from app_core.identity import RevokedLogin, audit_identity, configured_sources, unlink_identity
from app_core.identity_contract import SsoRejected, public_identity_label, subject_hint
from app_core.sso import begin_authorization, complete_authorization
from .schema import ErrorResponse, StrictSchema
from .security import require_public_csrf, session_auth


router = Router(tags=["auth"], by_alias=True)


class AuthorizationRequest(StrictSchema):
    resume: bool = False
    return_to: str = Field(default="/", min_length=1, max_length=2048)


class LinkRequest(StrictSchema):
    current_password: str = Field(min_length=1, max_length=4096)
    return_to: str = Field(default="/settings/security", min_length=1, max_length=2048)


class UnlinkRequest(StrictSchema):
    current_password: str = Field(min_length=1, max_length=4096)


class ProviderResponse(StrictSchema):
    id: str
    display_name: str


class ProviderList(StrictSchema):
    providers: list[ProviderResponse]


class ExternalIdentityResponse(StrictSchema):
    id: str
    display_name: str
    subject_hint: str
    created_at: str
    last_login_at: str | None
    is_current_session: bool


class AccountProvider(ProviderResponse):
    enabled: bool
    identity: ExternalIdentityResponse | None


class AccountProviders(StrictSchema):
    providers: list[AccountProvider]
    can_verify_password: bool


class AuthorizationResponse(StrictSchema):
    authorization_url: str


class UnlinkResponse(StrictSchema):
    ok: bool
    signed_out: bool


INSTALLATION_ERRORS = {403: ErrorResponse, 503: ErrorResponse}
ERROR_RESPONSES = INSTALLATION_ERRORS | {
    400: ErrorResponse, 401: ErrorResponse, 404: ErrorResponse, 409: ErrorResponse, 429: ErrorResponse,
}


@router.get("/sso/providers", auth=None, response={200: ProviderList} | INSTALLATION_ERRORS)
def list_sso_providers(request):
    return {"providers": [{"id": p.provider_id, "displayName": p.display_name} for p, _ in configured_sources()
                          if p.show_login_button]}


@router.get("/account/external-identities", auth=session_auth, response={
    200: AccountProviders, 400: ErrorResponse, 401: ErrorResponse,
} | INSTALLATION_ERRORS)
def list_external_identities(request):
    identities = {item.provider_id: item for item in request.user.external_identities.all()}
    configured = {p.provider_id: p for p, _ in configured_sources()}
    result = []
    for provider_id in dict.fromkeys([*configured, *identities]):
        provider = configured.get(provider_id)
        identity = identities.get(provider_id)
        result.append({"id": provider_id, "displayName": provider.display_name if provider else identity.provider_name,
            "enabled": bool(provider), "identity": None if not identity else {
                "id": identity.pk, "displayName": public_identity_label(identity.display_name, identity.subject),
                "subjectHint": subject_hint(identity.subject),
                "createdAt": identity.created_at.isoformat(),
                "lastLoginAt": identity.last_login_at.isoformat() if identity.last_login_at else None,
                "isCurrentSession": request.session.get("externalIdentityId") == identity.pk}})
    return {"providers": result, "canVerifyPassword": request.user.has_usable_password()}


@router.post("/sso/{provider_id}/login", auth=require_public_csrf, response={200: AuthorizationResponse} | ERROR_RESPONSES)
def start_sso_login(request, provider_id: str, payload: AuthorizationRequest):
    try:
        if request.GET:
            return Status(400, {"error": "sso_request_invalid"})
        return begin_authorization(request, provider_id, purpose="login",
                                   return_to=payload.return_to, resume=payload.resume)
    except SsoRejected as error:
        return Status(error.status, {"error": error.code})


@router.post("/account/external-identities/{provider_id}/link", auth=session_auth, response={200: AuthorizationResponse} | ERROR_RESPONSES)
def start_sso_link(request, provider_id: str, payload: LinkRequest):
    try:
        return begin_authorization(request, provider_id, purpose="link",
            return_to=payload.return_to, current_password=payload.current_password)
    except SsoRejected as error:
        return Status(error.status, {"error": error.code})


@router.get(
    "/sso/{provider_id}/callback",
    auth=None,
    response={302: None} | INSTALLATION_ERRORS,
    openapi_extra={
        "responses": {302: {
            "headers": {"Location": {"schema": {"type": "string", "format": "uri"}}},
        }},
    },
)
def sso_callback(request, provider_id: str):
    return complete_authorization(request, provider_id)


@router.post("/account/external-identities/{identity_id}/unlink", auth=session_auth, response={
    200: UnlinkResponse, 400: ErrorResponse, 401: ErrorResponse, 404: ErrorResponse, 409: ErrorResponse,
} | INSTALLATION_ERRORS)
def unlink_external_identity(request, identity_id: str, payload: UnlinkRequest):
    try:
        return unlink_identity(request, identity_id, payload.current_password)
    except RevokedLogin as error:
        error.sign_out(request)
        return Status(401, {"error": "authentication_required"})
    except SsoRejected as error:
        audit_identity("unlink", actor_id=request.user.pk, reason=error.code)
        return Status(error.status, {"error": error.code})
