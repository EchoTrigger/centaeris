"""Preview provider models without locks. Import only selected, signed candidates."""

import hashlib
import json
import time
from http.client import HTTPException
from typing import Annotated, Literal
from urllib.error import HTTPError

from django.contrib.auth import get_user_model
from django.core import signing
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from pydantic import Field

from app_core import runtime_http
from app_core.credentials import CredentialDecryptionError, decrypt_credential_secret
from app_core.identity import locked_actor
from app_core.model_access_admin import AccessError, save_model_access
from app_core.model_adapter import ModelProviderError, credential_for_provider
from app_core.models import (
    MODEL_API_IDS, ModelConfig, ModelEndpointValidationError, ModelProvider,
    validate_model_endpoint, validate_thinking_config,
)
from app_core.workspace_resources import workspace_resource_admin

from . import model_management as mm
from .model_access_schema import InitialModelAccess
from .schema import StrictSchema
from .security import PublicAuthenticationRequired


SEALED_SCHEMA = "workspace.model_discovery.sealed.v1"
SNAPSHOT_SECONDS = 15 * 60
RUNTIME_ERRORS = {
    400: ("model_discovery_invalid_provider",),
    502: (
        "model_discovery_unauthorized", "model_discovery_unsupported",
        "model_discovery_unavailable", "model_discovery_invalid_response",
    ),
}
TokenLimit = Annotated[int, Field(gt=0, le=2_147_483_647)]
ModelName = Annotated[str, Field(min_length=1, max_length=160)]
ThinkingMode = Annotated[str, Field(min_length=1, max_length=64)]


class ModelDetails(StrictSchema):
    display_name: ModelName
    context_tokens: TokenLimit | None
    max_output_tokens: TokenLimit | None
    thinking_mode: ThinkingMode | None
    thinking_modes: list[ThinkingMode] = Field(max_length=16)


class RuntimeCandidate(ModelDetails):
    model: ModelName
    supports_vision: bool


class RuntimeResult(StrictSchema):
    schema_id: Literal["runtime.model_discovery.result.v1"] = Field(alias="schema")
    models: list[RuntimeCandidate] = Field(max_length=10_000)


class DiscoveredModel(ModelDetails):
    model_name: ModelName
    configured: bool
    snapshot: str


class DiscoveryResponse(StrictSchema):
    models: list[DiscoveredModel]


class ModelSelection(StrictSchema):
    model_name: ModelName
    snapshot: str = Field(min_length=1, repr=False)
    context_tokens: TokenLimit = Field(default=None)
    max_output_tokens: TokenLimit = Field(default=None)


class ImportModelsRequest(StrictSchema):
    models: list[ModelSelection] = Field(min_length=1, max_length=500)
    access: InitialModelAccess = Field(default=None)


class ImportModelsResponse(StrictSchema):
    added: list[str]
    existing: list[str]


def _connection(request, workspace_id, provider_id):
    users = get_user_model().objects.select_for_update().in_bulk([request.user.pk])
    if not locked_actor(request, users):
        raise PublicAuthenticationRequired("authentication_required")
    actor = users[request.user.pk]
    workspace = workspace_resource_admin(actor, workspace_id)
    provider = mm._active_provider(provider_id, workspace=workspace)
    validate_model_endpoint(provider.apiBase)
    if provider.api not in MODEL_API_IDS:
        raise ModelProviderError("provider_api_unsupported")
    credential = credential_for_provider(provider, lock=True)
    # Django signatures are readable. Bind the saved route and secret to the
    # signing salt, never to the data sent to the browser.
    binding = json.dumps([
        actor.pk, workspace.pk, provider.pk, provider.template_id, provider.api, provider.apiBase,
        provider.updatedAt.isoformat(), credential.pk, credential.version, credential.encryptedSecret,
    ]).encode()
    salt = "workspace.model-discovery.v1." + hashlib.sha256(binding).hexdigest()
    return provider, credential, salt


def _discover(provider, credential):
    secret = decrypt_credential_secret(credential.encryptedSecret)
    body = runtime_http.seal_model_payload(
        {"issuedAt": int(time.time()), "catalogId": provider.template_id,
         "api": provider.api, "apiBase": provider.apiBase, "apiKey": secret},
        schema=SEALED_SCHEMA, domain=b"workspace:model-discovery:v1\0", aad=SEALED_SCHEMA.encode(),
    )
    response = runtime_http.request_json("/internal/model-discovery", body, timeout=20)
    models = RuntimeResult.model_validate(response).models
    names = set()
    for item in models:
        for value in [item.model, item.display_name, *item.thinking_modes]:
            if value != value.strip() or secret in value or any(ord(c) < 32 for c in value):
                raise ValueError
        if item.model in names or (item.context_tokens and item.max_output_tokens
                                   and item.max_output_tokens >= item.context_tokens):
            raise ValueError
        validate_thinking_config(item.thinking_mode or "", item.thinking_modes)
        names.add(item.model)
    return models


def _preview(models, configured, salt):
    results = []
    for item in models:
        fields = item.model_dump(by_alias=True, exclude={"model", "supports_vision"})
        fields.update(modelName=item.model, configured=item.model in configured)
        fields["snapshot"] = signing.dumps(fields, salt=salt, compress=True)
        results.append(fields)
    return JsonResponse({"models": results}, headers={"Cache-Control": "no-store"})


def _selection(items, salt):
    selected = {}
    for item in items:
        fields = signing.loads(
            item.snapshot, salt=salt, max_age=SNAPSHOT_SECONDS, fallback_keys=[],
        )
        if item.model_name != fields["modelName"] or item.model_name in selected:
            raise ValueError
        for key, supplied in (("contextTokens", item.context_tokens), ("maxOutputTokens", item.max_output_tokens)):
            if supplied is None:
                continue
            if fields[key] is not None:
                raise ValueError
            fields[key] = supplied
        selected[item.model_name] = fields
    return selected


def _import(provider, actor, salt, payload):
    nobody = {"allMembers": False, "groupIds": []}
    access = payload.access or InitialModelAccess.model_validate({"chat": nobody, "title": nobody})
    selected = _selection(payload.models, salt)
    current = set(ModelConfig.objects.filter(
        provider=provider, isCurrent=True, modelName__in=selected.keys(),
    ).values_list("modelName", flat=True))
    added, existing = [], []
    for name, fields in selected.items():
        if name in current:
            existing.append(name)
            continue
        if fields["configured"]:
            raise signing.BadSignature("configured model removed")
        if fields["contextTokens"] is None or fields["maxOutputTokens"] is None:
            raise ValueError
        # Discovery is scoped to the saved API and base. A same-named template
        # model at a different endpoint is not the discovered model.
        model = mm._new_model_config(
            provider=provider,
            model_name=name,
            display_name=fields["displayName"],
            api_override=None,
            context_tokens=fields["contextTokens"],
            max_output_tokens=fields["maxOutputTokens"],
            thinking_mode=fields["thinkingMode"],
            thinking_modes=fields["thinkingModes"],
            enabled=True,
        )
        model.save()
        save_model_access(model, actor, access, initial=True)
        added.append(name)
    return JsonResponse({"added": added, "existing": existing})


def _error(status, code):
    return JsonResponse({"error": code}, status=status)


def _runtime_error(error):
    with error:
        try:
            body = json.loads(error.read(2048))
        except (ValueError, OSError, HTTPException):
            body = None
    if (isinstance(body, dict) and set(body) == {"error"}
            and body["error"] in RUNTIME_ERRORS.get(error.code, ())):
        return _error(error.code, body["error"])
    return _error(502, "model_discovery_unavailable")


def handle(request, workspace_id, provider_id, selection=None):
    if request.GET:
        return _error(400, "model_discovery_invalid_selection")
    try:
        with transaction.atomic():
            provider, credential, salt = _connection(request, workspace_id, provider_id)
            if selection is not None:
                return _import(provider, request.user, salt, selection)

        models = _discover(provider, credential)
        with transaction.atomic():
            provider, _, latest = _connection(request, workspace_id, provider_id)
            if latest != salt:
                return _error(409, "model_discovery_stale")
            configured = set(ModelConfig.objects.filter(
                provider=provider, isCurrent=True,
            ).values_list("modelName", flat=True))
        return _preview(models, configured, salt)
    except PermissionError:
        return _error(404, "workspace_not_found")
    except ModelProvider.DoesNotExist:
        return _error(404, "model_provider_not_found")
    except (ModelProviderError, CredentialDecryptionError, ModelEndpointValidationError):
        return _error(400, "model_discovery_invalid_provider")
    except AccessError as error:
        return _error(error.status, error.code)
    except (signing.BadSignature, IntegrityError):
        return _error(409, "model_discovery_stale")
    except HTTPError as error:
        return _runtime_error(error)
    except (OSError, HTTPException):
        return _error(502, "model_discovery_unavailable")
    except (KeyError, TypeError, ValueError):
        if selection is not None:
            return _error(400, "model_discovery_invalid_selection")
        return _error(502, "model_discovery_invalid_response")
