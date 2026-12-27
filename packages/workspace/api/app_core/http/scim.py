"""An authenticated SCIM 2.0 endpoint separate from browser and model credentials."""
from functools import lru_cache
from http import HTTPStatus
import json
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
    AuthenticationScheme, BaseModel, EnterpriseUser, Error, ETag, Filter, Group, InvalidSyntaxException,
    InvalidValueException, Path, PayloadTooLargeException, Resource, ResourceType, SCIMException,
    ResponseParameters, ScimPolicy, ScimProvider, SearchRequest, UnauthorizedException,
)
from scim2_models.path import LogicalExpr, Not
from scim2_server.handler import ScimHandler
from scim2_server.requests import ScimRequest
from scim2_server.responses import SCIM_MEDIA_TYPE
from scim2_server.service import ScimService, patch_only_config

from app_core.directory_identity import entra_tenant
from app_core.identity import require_installation
from app_core.identity_contract import SsoRejected, check_registration
from app_core.login_sessions import digest
from app_core.models import DirectoryConnection, IdentityAuditEvent, IdentityProviderRegistration
from app_core.scim_storage import DirectoryStorage, ProvisionedUser
from app_core.sso_config import provider_for


def _check_filter(model, node):
    if isinstance(node, LogicalExpr):
        for term in node.terms:
            _check_filter(model, term)
    elif isinstance(node, Not):
        _check_filter(model, node.expr)
    elif isinstance(model, type) and issubclass(model, BaseModel):
        _check_names(Path[model](str(node.attr_path)))


def _check_names(path, value=None):
    # SCIM bindings also accept Python field names. Compare the original spelling
    # with the declared attribute before those names become indistinguishable.
    model = path.model
    if model is None:
        binding = path.resolve()
        if not binding or path.attr.lower() != binding.urn.rpartition(":")[2].lower():
            raise InvalidValueException()
        if path.value_filter:
            _check_filter(binding.field_type, path.value_filter)
        model = binding.target_type
    if not isinstance(model, type) or not issubclass(model, BaseModel):
        return
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict):
            for key, child in item.items():
                _check_names(Path[model](key), child)


def _check_query_names(model, query):
    # The server drops unrecognized URL parameters. Check known Python names before it does.
    for key in query:
        if key.lower() in model.model_fields:
            _check_names(Path[model](key))


def _check_projection(params):
    for path in params.attributes or params.excluded_attributes or ():
        _check_names(path)
    return params


class DirectoryService(ScimService):
    def read_body(self, model, body, content_type, scim_ctx):
        message = super().read_body(model, body, content_type, scim_ctx)
        if isinstance(message, Resource):
            _check_names(Path[model](""), self.decode_body(body, content_type))
        return message

    def read_patch(self, resource_type, body, content_type):
        patch = super().read_patch(resource_type, body, content_type)
        root = Path[self.get_model(resource_type)]("")
        for operation in patch.operations:
            _check_names(operation.path or root, operation.value)
        return patch

    def read_response_parameters(self, resource_type, query):
        _check_query_names(ResponseParameters, query)
        return _check_projection(super().read_response_parameters(resource_type, query))

    def read_search_query(self, resource_types, query):
        _check_query_names(SearchRequest, query)
        return super().read_search_query(resource_types, query)

    def read_search(self, resource_types, payload):
        if isinstance(payload, dict):
            _check_query_names(SearchRequest, payload)
        search, position = super().read_search(resource_types, payload)
        if search.filter and len(resource_types) == 1:
            _check_filter(search.filter.model, search.filter.ast)
        return _check_projection(search), position

    def query_response(self, base_url, resource, response_parameters, conditions):
        response = super().query_response(base_url, resource, response_parameters, conditions)
        if (isinstance(resource, Group) and response.body and not response_parameters.attributes
                and not response_parameters.excluded_attributes):
            response.body.setdefault("members", [])
        return response

    def apply_replacement(self, current, replacement, conditions):
        # A name-only group update carries no membership information. Only
        # an explicit list (including []) replaces the complete member set.
        if isinstance(current, Group):
            if "members" not in replacement.model_fields_set:
                replacement.members = current.members
            elif replacement.members is None:
                raise InvalidValueException()
        return super().apply_replacement(current, replacement, conditions)


class EntraService(DirectoryService):
    """Normalize Entra's placeholders before standard SCIM validation."""

    def read_creation(self, resource_type, body, content_type):
        payload = self.decode_body(body, content_type)
        if resource_type.name == "User" and isinstance(payload, dict) and payload.get("roles") == []:
            del payload["roles"]
            body = json.dumps(payload).encode()
        elif resource_type.name == "Group":
            marker = "http://schemas.microsoft.com/2006/11/ResourceManagement/ADSCIM/2.0/Group"
            # This marker names no attributes and is not a SCIM extension URN.
            if isinstance(payload, dict) and payload.get("schemas") in (
                [Group.__schema__, marker], [marker, Group.__schema__],
            ):
                payload["schemas"] = [Group.__schema__]
                body = json.dumps(payload).encode()
        return super().read_creation(resource_type, body, content_type)

    def read_patch(self, resource_type, body, content_type):
        patch = super().read_patch(resource_type, body, content_type)
        if resource_type.name == "Group":
            for operation in patch.operations:
                path = operation.path
                if (operation.op != "remove" or not path or len(path.parts) != 1
                        or path.parts[0].casefold() != "members" or path.value_filter or operation.value is None):
                    continue
                # The library compares every supplied key. Entra uses a null
                # reference as a placeholder alongside the actual member ID.
                members = operation.value if isinstance(operation.value, list) else [operation.value]
                for member in members:
                    if not isinstance(member, dict) or not isinstance(member.get("value"), str) or not member["value"]:
                        raise InvalidValueException()
                    if member.get("$ref") is None:
                        member.pop("$ref", None)
        return patch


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
        models=[ProvisionedUser, Group, EnterpriseUser],
        resource_types=[ResourceType.from_resource(ProvisionedUser[EnterpriseUser]), ResourceType.from_resource(Group)],
        config=config, policy=policy,
    )
    return EntraService(provider) if entra else DirectoryService(provider)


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
