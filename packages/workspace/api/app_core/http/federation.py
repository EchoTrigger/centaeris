"""Session-independent protocol messages. Browser authority stays on the GET callback."""
from urllib.parse import parse_qsl

from django.http import HttpResponse, HttpResponseRedirect, JsonResponse

from ninja import Router

from app_core.identity import audit_identity
from app_core.identity_contract import SsoRejected
from app_core.login_sessions import apply_verified_logout
from app_core.saml_bridge import accept_response
from app_core.sso import complete_authorization
from app_core.sso_config import provider_for
from .schema import ErrorResponse


router = Router(tags=["auth"], by_alias=True)
INSTALLATION_ERRORS = {403: ErrorResponse, 503: ErrorResponse}


def _private(response):
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _protocol(provider_id, expected):
    provider = provider_for(provider_id)
    if provider.source.protocol != expected:
        raise SsoRejected("sso_provider_unavailable", 404)
    return provider


def _form(request, fields, limit):
    if request.GET or request.content_type != "application/x-www-form-urlencoded":
        raise SsoRejected("sso_request_invalid")
    try:
        body = request.read(limit + 1)
        if len(body) > limit:
            raise ValueError
        values = dict(parse_qsl(body.decode("ascii"), max_num_fields=len(fields), strict_parsing=True,
                                errors="strict"))
        if set(values) != set(fields):
            raise ValueError
        return values
    except (ValueError, OSError):
        raise SsoRejected("sso_request_invalid") from None


def _form_schema(*names):
    return {"requestBody": {"required": True, "content": {"application/x-www-form-urlencoded": {
        "schema": {"type": "object", "required": list(names), "additionalProperties": False,
                   "properties": {name: {"type": "string"} for name in names}}
    }}}}


REDIRECT_HEADER = {"headers": {"Location": {"schema": {"type": "string", "format": "uri"}}}}


@router.get("/sso/{provider_id}/metadata", auth=None,
            response={200: None, 404: ErrorResponse} | INSTALLATION_ERRORS,
            openapi_extra={"responses": {200: {"content": {"application/samlmetadata+xml": {
                "schema": {"type": "string"}
            }}}}})
def saml_metadata(request, provider_id: str):
    from app_core.saml_adapter import SamlAdapter

    try:
        provider = _protocol(provider_id, "saml")
        metadata = SamlAdapter(provider).metadata()
    except SsoRejected as exc:
        return _private(JsonResponse({"error": exc.code}, status=exc.status))
    return _private(HttpResponse(metadata, content_type="application/samlmetadata+xml"))


@router.get("/sso/{provider_id}/callback", auth=None, response={302: None} | INSTALLATION_ERRORS,
            openapi_extra={"responses": {302: REDIRECT_HEADER}})
def sso_callback(request, provider_id: str):
    return complete_authorization(request, provider_id)


@router.post("/sso/{provider_id}/callback", auth=None,
             response={303: None, 400: ErrorResponse} | INSTALLATION_ERRORS,
             openapi_extra={**_form_schema("RelayState", "SAMLResponse"), "responses": {303: REDIRECT_HEADER}})
def saml_acs(request, provider_id: str):
    source = None
    try:
        provider = _protocol(provider_id, "saml")
        source = provider.source
        data = _form(request, ("RelayState", "SAMLResponse"), 2 * 1024 * 1024)
        browser = (request.headers.get("Sec-Fetch-Dest") == "document"
                   or "text/html" in request.headers.get("Accept", ""))
        target = accept_response(provider, data["RelayState"], data["SAMLResponse"], browser=browser)
    except SsoRejected as exc:
        audit_identity("callback", provider=source, reason=exc.code)
        return _private(JsonResponse({"error": "sso_authorization_failed"}, status=400))
    return _private(HttpResponseRedirect(target, status=303))


@router.post("/sso/{provider_id}/logout", auth=None,
             response={200: None, 400: ErrorResponse} | INSTALLATION_ERRORS,
             openapi_extra=_form_schema("logout_token"))
def oidc_backchannel_logout(request, provider_id: str):
    from app_core.oidc_adapter import verify_logout

    try:
        data = _form(request, ("logout_token",), 160 * 1024)
        provider = _protocol(provider_id, "oidc")
        apply_verified_logout(provider.source, verify_logout(provider, data["logout_token"]))
    except SsoRejected:
        return _private(JsonResponse({"error": "sso_logout_invalid"}, status=400))
    return _private(HttpResponse(status=200))


@router.get("/sso/{provider_id}/logout", auth=None,
            response={302: None, 400: ErrorResponse} | INSTALLATION_ERRORS,
            openapi_extra={"responses": {302: REDIRECT_HEADER}})
def saml_single_logout(request, provider_id: str):
    from app_core.saml_adapter import SamlAdapter

    try:
        provider = _protocol(provider_id, "saml")
        notice, url = SamlAdapter(provider).verify_logout(request)
        apply_verified_logout(provider.source, notice)
        return _private(HttpResponseRedirect(url))
    except SsoRejected:
        return _private(JsonResponse({"error": "sso_logout_invalid"}, status=400))
