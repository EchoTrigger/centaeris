"""Preview provider models without locks. Import only selected, signed candidates."""

import hashlib
import json
from typing import Annotated, Literal

from django.contrib.auth import get_user_model
from django.core import signing
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from pydantic import Field

from app_core.credentials import CredentialDecryptionError, decrypt_credential_secret
from app_core.identity import locked_actor
from app_core.model_access_admin import AccessError, save_model_access
from app_core.model_adapter import ModelProviderError, credential_for_provider
from app_core.model_background import discover_models
from app_core.models import (
    MODEL_API_IDS, ModelConfig, ModelEndpointValidationError, ModelProvider,
    validate_model_endpoint, validate_thinking_config,
)
from app_core.workspace_resources import workspace_resource_admin

from . import model_management as mm
from .model_access_schema import InitialModelAccess
from .schema import StrictSchema
from .security import PublicAuthenticationRequired


SNAPSHOT_SECONDS = 15 * 60
UPSTREAM_ERRORS = {
    "model_discovery_unauthorized", "model_discovery_unsupported",
    "model_discovery_unavailable", "model_discovery_invalid_response",
}
TokenLimit = Annotated[int, Field(gt=0, le=2_147_483_647)]
ModelName = Annotated[str, Field(min_length=1, max_length=160)]
ThinkingMode = Annotated[str, Field(min_length=1, max_length=64)]


class DiscoveryRequest(StrictSchema):
    source: Literal["upstream", "catalog"] = "upstream"


class UpstreamModel(StrictSchema):
    model_name: ModelName
    display_name: ModelName = Field(default=None)
    context_tokens: TokenLimit = Field(default=None)
    max_output_tokens: TokenLimit = Field(default=None)


class DiscoveredModel(StrictSchema):
    model_name: ModelName
    display_name: ModelName
    context_tokens: TokenLimit | None
    max_output_tokens: TokenLimit | None
    thinking_mode: ThinkingMode | None
    thinking_modes: list[ThinkingMode] = Field(max_length=16)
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


def _candidates(provider, source):
    # Catalog selection preserves the template's *explicit* route overrides.
    # Discovery can only borrow capabilities for the actual saved endpoint.
    templates, overrides = mm._catalog_templates()
    if source == "catalog":
        template = templates.get(provider.template_id)
        if not template or (template["api"], template["apiBase"]) != (provider.api, provider.apiBase):
            raise ModelProviderError("model_discovery_invalid_provider")
        return {
            model["modelName"]: dict(model, apiBaseOverride=overrides.get((template["id"], model["modelName"])))
            for model in template["models"]
        }

    matches = {}
    for template in templates.values():
        for model in template["models"]:
            name = model["modelName"]
            base = overrides.get((template["id"], name), template["apiBase"])
            api = model.get("apiOverride", template["api"])
            if (base, api) != (provider.apiBase, provider.api):
                continue
            fields = {key: value for key, value in model.items() if key != "apiOverride"}
            if name in matches and matches[name] != fields:
                # Ambiguous capabilities need manual limits, never a guess.
                matches[name] = None
            else:
                matches[name] = fields
    return matches


def _preview(provider, credential, source, reported, configured, salt):
    candidates = _candidates(provider, source)
    if source == "catalog":
        reported = [{"modelName": name} for name in candidates]
    if not isinstance(reported, list) or len(reported) > 10_000:
        raise ValueError
    secret = decrypt_credential_secret(credential.encryptedSecret)
    decision_models = {item["model"] for item in mm.request_model_catalog().get("decisionModels", [])}
    seen = set()
    results = []
    for row in reported:
        item = UpstreamModel.model_validate(row)
        name = item.model_name
        if name in seen:
            raise ValueError
        seen.add(name)
        if name in decision_models:
            continue
        fields = dict(candidates.get(name) or {
            "modelName": name, "displayName": name, "contextTokens": None,
            "maxOutputTokens": None, "thinkingMode": None, "thinkingModes": [],
        })
        if item.display_name is not None:
            fields["displayName"] = item.display_name
        for text in (name, fields["displayName"]):
            if text.strip() != text or secret in text or not text.isprintable():
                raise ValueError
        # An upstream limit can narrow a catalog limit but cannot raise it.
        for key, limit in (("contextTokens", item.context_tokens), ("maxOutputTokens", item.max_output_tokens)):
            if limit is not None:
                fields[key] = min(limit, fields[key]) if fields[key] is not None else limit
        context, output = fields["contextTokens"], fields["maxOutputTokens"]
        if context is not None and output is not None and output >= context:
            raise ValueError
        validate_thinking_config(fields["thinkingMode"] or "", fields["thinkingModes"])
        signed = dict(fields, configured=name in configured)
        visible = {key: value for key, value in signed.items() if key not in ("apiBaseOverride", "apiOverride")}
        visible["snapshot"] = signing.dumps(signed, salt=salt, compress=True)
        results.append(visible)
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
    access = InitialModelAccess.model_validate({"chat": nobody, "title": nobody})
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
        model = mm._new_model_config(
            provider=provider,
            model_name=name,
            display_name=fields["displayName"],
            api_override=fields.get("apiOverride"),
            resolved_api_base=fields.get("apiBaseOverride"),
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


def handle(request, workspace_id, provider_id, payload):
    if request.GET:
        return _error(400, "model_discovery_invalid_selection")
    try:
        with transaction.atomic():
            provider, credential, salt = _connection(request, workspace_id, provider_id)
            if isinstance(payload, ImportModelsRequest):
                return _import(provider, request.user, salt, payload)

        @transaction.atomic(savepoint=False)
        def authorize():
            _, current, latest = _connection(request, workspace_id, provider_id)
            if latest != salt:
                raise signing.BadSignature("connection changed")
            return current

        reported = None
        if payload.source == "upstream":
            reported = discover_models(provider, authorize=authorize)
        with transaction.atomic():
            authorize()
            configured = set(ModelConfig.objects.filter(
                provider=provider, isCurrent=True,
            ).values_list("modelName", flat=True))
        return _preview(provider, credential, payload.source, reported, configured, salt)
    except PermissionError:
        return _error(404, "workspace_not_found")
    except ModelProvider.DoesNotExist:
        return _error(404, "model_provider_not_found")
    except ModelProviderError as error:
        if error.reasonType in UPSTREAM_ERRORS:
            return _error(502, error.reasonType)
        return _error(400, "model_discovery_invalid_provider")
    except (CredentialDecryptionError, ModelEndpointValidationError):
        return _error(400, "model_discovery_invalid_provider")
    except AccessError as error:
        return _error(error.status, error.code)
    except (signing.BadSignature, IntegrityError):
        return _error(409, "model_discovery_stale")
    except OSError:
        return _error(502, "model_discovery_unavailable")
    except (KeyError, TypeError, ValueError):
        if isinstance(payload, ImportModelsRequest):
            return _error(400, "model_discovery_invalid_selection")
        return _error(502, "model_discovery_invalid_response")
