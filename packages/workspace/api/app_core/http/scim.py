"""An authenticated SCIM 2.0 endpoint separate from browser and model credentials."""
from functools import lru_cache
from http import HTTPStatus
import logging
import re

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.db import DatabaseError, transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache
from scim2_models import (
    AuthenticationScheme, EnterpriseUser, Error, ETag, Filter, Group, InvalidSyntaxException,
    PayloadTooLargeException, ResourceType, SCIMException, ScimPolicy, ScimProvider,
    UnauthorizedException, User,
)
from scim2_server.handler import ScimHandler
from scim2_server.requests import ScimRequest
from scim2_server.responses import SCIM_MEDIA_TYPE
from scim2_server.service import ScimService, patch_only_config

from app_core.directory_identity import entra_tenant
from app_core.identity import require_installation
from app_core.identity_contract import SsoRejected, check_registration
from app_core.login_sessions import digest
from app_core.models import DirectoryConnection, IdentityAuditEvent, IdentityProviderRegistration
from app_core.scim_storage import DirectoryStorage
from app_core.sso_config import provider_for


class DirectoryService(ScimService):
    def query_response(self, base_url, resource, response_parameters, conditions):
        response = super().query_response(base_url, resource, response_parameters, conditions)
        if (isinstance(resource, Group) and response.body and not response_parameters.attributes
                and not response_parameters.excluded_attributes):
            response.body.setdefault("members", [])
        return response

    def apply_replacement(self, current, replacement, conditions):
        # A name-only group update carries no membership information. Only
        # an explicit list (including []) replaces the complete member set.
        if isinstance(current, Group) and "members" not in replacement.model_fields_set:
            replacement.members = current.members
        return super().apply_replacement(current, replacement, conditions)


@lru_cache(maxsize=2)
def _service(entra):
    config = patch_only_config()
    config.filter = Filter(supported=True, max_results=200)
    config.etag = ETag(supported=True)
    config.authentication_schemes = [AuthenticationScheme(
        type=AuthenticationScheme.Type.oauthbearertoken, name="Bearer",
        description="Directory access token", primary=True,
    )]
    policy = ScimPolicy(remove_value_as_filter="apply", unmatched_path_filter="create") if entra else None
    provider = ScimProvider(
        models=[User, Group, EnterpriseUser],
        resource_types=[ResourceType.from_resource(User[EnterpriseUser]), ResourceType.from_resource(Group)],
        config=config, policy=policy,
    )
    return DirectoryService(provider)


def _authenticate(request):
    authorization = request.headers.get("Authorization", "")
    token = re.fullmatch(r"(?i:Bearer) (cdir_[A-Za-z0-9_-]{43})", authorization)
    if not token or settings.SESSION_COOKIE_NAME in request.COOKIES:
        raise UnauthorizedException()
    key = digest("scim-token", token[1])
    candidate = DirectoryConnection.objects.filter(token_digest=key).values_list("pk", flat=True).first()
    if not candidate:
        raise UnauthorizedException()
    # Login, CLI updates, token rotation and directory writes all lock the
    # registration first. Recheck the token after waiting for that lock.
    registration = IdentityProviderRegistration.objects.select_for_update().get(pk=candidate)
    connection = DirectoryConnection.objects.select_for_update().filter(provider=registration, token_digest=key).first()
    if not connection:
        raise UnauthorizedException()
    provider = provider_for(candidate)
    check_registration(registration, provider.source)
    if registration.active_revision != provider.source.revision or provider.protocol not in {"oidc", "saml"}:
        raise UnauthorizedException()
    connection.provider = registration
    return connection, bool(entra_tenant(provider))


def unavailable(status):
    message = Error(status=status, detail=HTTPStatus(status).phrase)
    return JsonResponse(message.model_dump(), status=status, content_type=SCIM_MEDIA_TYPE,
                        headers={"Cache-Control": "no-store"})


def _respond(result):
    if result.body is None:
        return HttpResponse(status=result.status, headers=result.headers)
    return JsonResponse(result.body, status=result.status, content_type=None, headers=result.headers)


@csrf_exempt
@never_cache
def scim(request, path=""):
    connection = None
    service = _service(False)
    try:
        require_installation()
        with transaction.atomic():
            connection, entra = _authenticate(request)
            service = _service(entra)
            if any(len(values) != 1 for _, values in request.GET.lists()):
                raise InvalidSyntaxException()
            message = ScimRequest(
                request.method, settings.WEB_ORIGIN.rstrip("/") + "/api/scim/v2", "/" + path.rstrip("/"),
                query=request.GET.dict(), headers=request.headers, body=request.body, subject=connection.pk,
            )
            handler = ScimHandler(service, DirectoryStorage(connection, entra=entra))
            response = _respond(handler.handle(message))
            if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not path.rstrip("/").endswith(".search"):
                connection.last_sync_at = timezone.now()
                connection.generation += 1
                connection.save(update_fields=["generation", "last_sync_at"])
            return response
    except SsoRejected as error:
        return unavailable(error.status if error.status in (403, 503) else 403)
    except (SCIMException, RequestDataTooBig, DatabaseError) as error:
        result = service.error_response(PayloadTooLargeException() if isinstance(error, RequestDataTooBig) else error)
        # Upstream details can echo invalid values, attribute names or IDs.
        result.body["detail"] = result.status.phrase
        if connection:
            try:
                with transaction.atomic():
                    IdentityAuditEvent.objects.create(
                        action="directory_request_failed", outcome="rejected", provider_id=connection.pk,
                        resource_type="directory", resource_id=connection.pk,
                        reason_code=result.body.get("scimType") or f"scim_{int(result.status)}",
                    )
            except DatabaseError:
                logging.getLogger(__name__).error("Directory request failed and its audit event could not be saved")
                return unavailable(503)
        return _respond(result)
