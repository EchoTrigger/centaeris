from time import perf_counter
from functools import wraps

from django.db import IntegrityError, transaction
from django.utils import timezone
from ninja import Status
from pydantic import Field

from app_core.model_access_admin import AccessError, locked_access, save_model_access
from app_core.model_adapter import (
    ModelProviderError,
    credential_for_provider,
    encrypt_credential_secret,
    safe_model_error_reason,
    test_model_config,
)
from app_core.models import (
    MODEL_API_IDS,
    AgentRun,
    CredentialAuditEvent,
    ModelConfig,
    ModelEndpointValidationError,
    ModelProvider,
    ProviderCredential,
    model_endpoint_origin,
)
from app_core.runtime_client import request_model_catalog
from app_core.workspace_resources import workspace_resource_admin

from .model_access_schema import ChangeModelAccess, InitialModelAccess
from .schema import StrictSchema
from .serialization import (
    serialize_admin_model,
    serialize_model_provider,
)


def _model_resource_authority(action):
    """Protect shared HTTP/service operations with current, transaction-pinned authority."""
    @wraps(action)
    def authorized(request, *args, **kwargs):
        user = getattr(request, "user", None)
        workspace = getattr(request, "resource_workspace", None)
        if user is None or not user.is_authenticated or workspace is None:
            return Status(403, {"error": "workspace_resource_forbidden"})
        with transaction.atomic():
            try:
                request.resource_workspace = workspace_resource_admin(user, workspace.pk)
            except PermissionError:
                return Status(403, {"error": "workspace_resource_forbidden"})
            try:
                return action(request, *args, **kwargs)
            except AccessError as error:
                transaction.set_rollback(True)
                return Status(error.status, {"error": error.code})
    return authorized



def _catalog_templates() -> tuple[dict, dict]:
    templates = {}
    route_overrides = {}
    for provider in request_model_catalog()["providers"]:
        models = []
        for definition in provider["models"]:
            model = {
                "modelName": definition["model"],
                "displayName": definition["displayName"],
                "contextTokens": definition["contextTokens"],
                "maxOutputTokens": definition["maxOutputTokens"],
                "thinkingMode": definition["thinkingMode"],
                "thinkingModes": definition["thinkingModes"],
            }
            if definition["apiOverride"] is not None:
                model["apiOverride"] = definition["apiOverride"]
            if definition["apiBaseOverride"] is not None:
                route_overrides[(provider["catalogId"], definition["model"])] = definition[
                    "apiBaseOverride"
                ]
            models.append(model)
        templates[provider["catalogId"]] = {
            "id": provider["catalogId"],
            "displayName": provider["displayName"],
            "tier": provider.get("tier", "direct_api"),
            "logoSvg": provider.get("logoSvg"),
            "api": provider["api"],
            "apiBase": provider["apiBase"],
            "models": models,
        }
    return templates, route_overrides


class CreateModelProviderRequest(StrictSchema):
    display_name: str
    api: str
    api_base: str
    secret: str = Field(repr=False, json_schema_extra={"writeOnly": True})


class UpdateModelProviderRequest(StrictSchema):
    display_name: str = Field(default=None)
    api: str = None
    api_base: str = Field(default=None)
    enabled: bool = None
    secret: str = Field(default=None, repr=False, json_schema_extra={"writeOnly": True})
    expected_api_base: str = Field(default=None)


class ProviderSecretRequest(StrictSchema):
    secret: str = Field(repr=False, json_schema_extra={"writeOnly": True})


class InstantiateProviderRequest(ProviderSecretRequest):
    access: InitialModelAccess = Field(default=None)


class RotateProviderCredentialRequest(ProviderSecretRequest):
    expected_api_base: str = Field(default=None)


class CreateModelRequest(StrictSchema):
    access: InitialModelAccess = Field(default=None)
    display_name: str = Field(default='')
    provider_id: str
    model_name: str
    api_override: str | None = Field(default=None)
    context_tokens: int
    max_output_tokens: int
    thinking_mode: str | None = Field(default=None)
    thinking_modes: list[str] = Field(default_factory=list)
    enabled: bool


class UpdateModelRequest(StrictSchema):
    access: ChangeModelAccess = Field(default=None)
    display_name: str = Field(default=None)
    provider_id: str = Field(default=None)
    model_name: str = Field(default=None)
    api_override: str | None = Field(default=None)
    context_tokens: int = Field(default=None)
    max_output_tokens: int = Field(default=None)
    thinking_mode: str | None = Field(default=None)
    thinking_modes: list[str] | None = Field(default=None)
    enabled: bool = None


class EmptyRequest(StrictSchema):
    pass


@_model_resource_authority
def list_model_provider_templates(request):
    templates, _ = _catalog_templates()
    return {"templates": list(templates.values())}


@_model_resource_authority
def instantiate_model_provider_template(
    request,
    template_id: str,
    payload: InstantiateProviderRequest,
):
    templates, route_overrides = _catalog_templates()
    template = templates.get(template_id)
    if template is None:
        return Status(404, {"error": "model_provider_template_not_found"})
    try:
        secret = _validated_secret(payload.secret)
        with transaction.atomic():
            provider = _create_provider(
                request,
                display_name=template["displayName"],
                template_id=template_id,
                api=template["api"],
                api_base=template["apiBase"],
                secret=secret,
            )
            for values in template["models"]:
                model = _new_model_config(
                    provider=provider,
                    display_name=values["displayName"],
                    model_name=values["modelName"],
                    api_override=values.get("apiOverride"),
                    resolved_api_base=route_overrides.get(
                        (template_id, values["modelName"])
                    ),
                    context_tokens=values["contextTokens"],
                    max_output_tokens=values["maxOutputTokens"],
                    thinking_mode=values.get("thinkingMode"),
                    thinking_modes=values.get("thinkingModes", []),
                    enabled=True,
                )
                model.save()
                save_model_access(model, request.user, payload.access, initial=True)
    except IntegrityError:
        return Status(409, {"error": "model_provider_conflict"})
    except ModelEndpointValidationError as error:
        return Status(400, {"error": error.code})
    except (TypeError, ValueError):
        return Status(400, {"error": "model_provider_invalid"})
    return Status(201, {"provider": serialize_model_provider(provider)})


@_model_resource_authority
def create_model_provider(request, payload: CreateModelProviderRequest):
    try:
        secret = _validated_secret(payload.secret)
        with transaction.atomic():
            provider = _create_provider(
                request,
                display_name=payload.display_name,
                template_id=None,
                api=payload.api,
                api_base=payload.api_base,
                secret=secret,
            )
    except IntegrityError:
        return Status(409, {"error": "model_provider_conflict"})
    except ModelEndpointValidationError as error:
        return Status(400, {"error": error.code})
    except (TypeError, ValueError):
        return Status(400, {"error": "model_provider_invalid"})
    return Status(201, {"provider": serialize_model_provider(provider)})


@_model_resource_authority
def update_model_provider(request, provider_id: str, payload: UpdateModelProviderRequest):
    try:
        if payload.model_fields_set <= {"expected_api_base"}:
            raise ValueError
        secret = _validated_secret(payload.secret) if "secret" in payload.model_fields_set else None
        with transaction.atomic():
            provider = ModelProvider.objects.select_for_update().get(
                id=provider_id,
                workspace=getattr(request, "resource_workspace", None),
                archivedAt__isnull=True,
            )
            if provider.template_id is not None and payload.model_fields_set != {"enabled"}:
                return Status(400, {"error": "preset_model_provider_read_only"})
            if payload.expected_api_base is not None and payload.expected_api_base != provider.apiBase:
                return Status(409, {"error": "provider_address_changed"})
            old_route = (provider.api, provider.apiBase)
            if "display_name" in payload.model_fields_set:
                provider.displayName = payload.display_name.strip()
            if "api" in payload.model_fields_set:
                provider.api = payload.api.strip()
            if "api_base" in payload.model_fields_set:
                new_base = payload.api_base.strip()
                if secret is None and model_endpoint_origin(new_base) != model_endpoint_origin(provider.apiBase):
                    return Status(400, {"error": "provider_api_key_required"})
                provider.apiBase = new_base
            if "enabled" in payload.model_fields_set:
                provider.enabled = payload.enabled
            provider.save()
            credential = credential_for_provider(provider, lock=True)
            if secret is not None:
                _rotate_credential(credential, secret, request.user)
            if old_route != (provider.api, provider.apiBase):
                _replace_provider_model_revisions(provider, request.user)
    except ModelProvider.DoesNotExist:
        return Status(404, {"error": "model_provider_not_found"})
    except ModelProviderError:
        return Status(400, {"error": "provider_secret_unavailable"})
    except ModelEndpointValidationError as error:
        return Status(400, {"error": error.code})
    except (TypeError, ValueError):
        return Status(400, {"error": "model_provider_invalid"})
    return {"provider": serialize_model_provider(provider)}


@_model_resource_authority
def rotate_model_provider_credential(
    request,
    provider_id: str,
    payload: RotateProviderCredentialRequest,
):
    try:
        secret = _validated_secret(payload.secret)
        with transaction.atomic():
            provider = ModelProvider.objects.select_for_update().get(
                id=provider_id,
                workspace=getattr(request, "resource_workspace", None),
                archivedAt__isnull=True,
            )
            if payload.expected_api_base is not None and payload.expected_api_base != provider.apiBase:
                return Status(409, {"error": "provider_address_changed"})
            _rotate_credential(credential_for_provider(provider, lock=True), secret, request.user)
    except ModelProvider.DoesNotExist:
        return Status(404, {"error": "model_provider_not_found"})
    except ModelProviderError:
        return Status(400, {"error": "provider_secret_unavailable"})
    except (TypeError, ValueError):
        return Status(400, {"error": "credential_invalid"})
    return {"provider": serialize_model_provider(provider)}


@_model_resource_authority
def delete_model_provider(request, provider_id: str):
    with transaction.atomic():
        try:
            provider = ModelProvider.objects.select_for_update().get(
                id=provider_id,
                workspace=getattr(request, "resource_workspace", None),
                archivedAt__isnull=True,
            )
        except ModelProvider.DoesNotExist:
            return Status(404, {"error": "model_provider_not_found"})
        active_agent_run_ids = list(
            AgentRun.objects.filter(
                modelConfig__provider=provider,
                status__in=["queued", "running"],
            ).values_list("id", flat=True)
        )
        if active_agent_run_ids:
            return Status(409, {"error": "model_provider_has_active_agent_runs", "agentRunIds": active_agent_run_ids})
        now = timezone.now()
        provider.enabled = False
        provider.archivedAt = now
        provider.save(update_fields=["enabled", "archivedAt", "updatedAt"])
        ModelConfig.objects.filter(provider=provider, isCurrent=True).update(
            enabled=False,
            isCurrent=False,
            updatedAt=now,
        )
    return Status(204, None)


@_model_resource_authority
def create_model(request, payload: CreateModelRequest):
    try:
        with transaction.atomic():
            provider = _active_provider(payload.provider_id, workspace=getattr(request, "resource_workspace", None))
            if provider.template_id is not None:
                return Status(400, {"error": "preset_provider_models_read_only"})
            credential_for_provider(provider, lock=True)
            model = _new_model_config(
                provider=provider,
                display_name=payload.display_name,
                model_name=payload.model_name,
                api_override=payload.api_override,
                context_tokens=payload.context_tokens,
                max_output_tokens=payload.max_output_tokens,
                thinking_mode=payload.thinking_mode,
                thinking_modes=payload.thinking_modes,
                enabled=payload.enabled,
            )
            model.save()
            access = save_model_access(model, request.user, payload.access, initial=True)
    except ModelProvider.DoesNotExist:
        return Status(400, {"error": "model_provider_unavailable"})
    except ModelProviderError:
        return Status(400, {"error": "provider_secret_unavailable"})
    except ModelEndpointValidationError as error:
        return Status(400, {"error": error.code})
    except IntegrityError:
        return Status(409, {"error": "model_provider_model_conflict"})
    except (TypeError, ValueError):
        return Status(400, {"error": "model_config_invalid"})
    return Status(201, {"model": serialize_admin_model(model, access)})


@_model_resource_authority
def update_model(request, model_id: str, payload: UpdateModelRequest):
    try:
        if not payload.model_fields_set:
            raise ValueError
        with transaction.atomic():
            current = ModelConfig.objects.select_for_update(of=("self",)).get(id=model_id, isCurrent=True, provider__workspace=getattr(request, "resource_workspace", None))
            if payload.model_fields_set == {"access"}:
                access = save_model_access(current, request.user, payload.access)
                return {"model": serialize_admin_model(current, access)}
            if current.provider.template_id is not None:
                return Status(400, {"error": "preset_provider_models_read_only"})
            provider_id = (
                payload.provider_id.strip()
                if "provider_id" in payload.model_fields_set
                else current.provider_id
            )
            provider = _active_provider(provider_id, workspace=getattr(request, "resource_workspace", None))
            if provider.template_id is not None:
                return Status(400, {"error": "preset_provider_models_read_only"})
            credential_for_provider(provider, lock=True)
            model = _new_model_config(
                provider=provider,
                display_name=(payload.display_name if "display_name" in payload.model_fields_set else current.displayName),
                model_name=(payload.model_name if "model_name" in payload.model_fields_set else current.modelName),
                api_override=(payload.api_override if "api_override" in payload.model_fields_set else current.apiOverride),
                context_tokens=(payload.context_tokens if "context_tokens" in payload.model_fields_set else current.contextTokens),
                max_output_tokens=(payload.max_output_tokens if "max_output_tokens" in payload.model_fields_set else current.maxOutputTokens),
                thinking_mode=(payload.thinking_mode if "thinking_mode" in payload.model_fields_set else current.thinkingMode),
                thinking_modes=(payload.thinking_modes if "thinking_modes" in payload.model_fields_set else current.thinkingModes),
                enabled=(payload.enabled if "enabled" in payload.model_fields_set else current.enabled),
                family_id=current.familyId,
                revision=current.revision + 1,
            )
            current.isCurrent = False
            current.enabled = False
            current.save(update_fields=["isCurrent", "enabled", "updatedAt"])
            model.save()
            access = save_model_access(
                model, request.user, payload.access,
                changed_destination=(current.provider_id, current.resolvedApiBase, current.resolvedApi)
                != (model.provider_id, model.resolvedApiBase, model.resolvedApi),
            )
    except ModelConfig.DoesNotExist:
        return Status(404, {"error": "model_not_found"})
    except ModelProvider.DoesNotExist:
        return Status(400, {"error": "model_provider_unavailable"})
    except ModelProviderError:
        return Status(400, {"error": "provider_secret_unavailable"})
    except ModelEndpointValidationError as error:
        return Status(400, {"error": error.code})
    except IntegrityError:
        return Status(409, {"error": "model_provider_model_conflict"})
    except (TypeError, ValueError):
        return Status(400, {"error": "model_config_invalid"})
    return {"model": serialize_admin_model(model, access)}


@_model_resource_authority
def delete_model(request, model_id: str):
    with transaction.atomic():
        try:
            model = ModelConfig.objects.select_for_update(of=("self",)).get(id=model_id, isCurrent=True, provider__workspace=getattr(request, "resource_workspace", None))
        except ModelConfig.DoesNotExist:
            return Status(404, {"error": "model_not_found"})
        if model.provider.template_id is not None:
            return Status(400, {"error": "preset_provider_models_read_only"})
        model.isCurrent = False
        model.enabled = False
        model.save(update_fields=["isCurrent", "enabled", "updatedAt"])
    return Status(204, None)


@_model_resource_authority
def test_model(request, model_id: str, payload: EmptyRequest | None = None):
    started_at = perf_counter()
    try:
        model = ModelConfig.objects.select_related("provider").get(id=model_id, isCurrent=True, provider__workspace=getattr(request, "resource_workspace", None))
        if locked_access(model).requires_review:
            return Status(409, {"error": "model_access_review_required"})
        credential = credential_for_provider(model.provider)
        http_status = test_model_config(model)
    except AccessError:
        raise
    except ModelConfig.DoesNotExist:
        return Status(404, {"error": "model_not_found"})
    except ModelEndpointValidationError as error:
        return Status(400, {"error": error.code})
    except ModelProviderError as error:
        if error.reasonType in {"model_endpoint_https_required", "provider_unavailable"}:
            return Status(400, {"error": error.reasonType})
        return _test_result(error=error, started_at=started_at)
    except (TypeError, ValueError):
        return Status(400, {"error": "invalid_json"})
    except Exception as error:
        return _test_result(error=ModelProviderError(safe_model_error_reason(error)), started_at=started_at)
    _record_credential_audit(credential, "tested", request.user)
    return _test_result(http_status=http_status, started_at=started_at)


def _rotate_credential(credential: ProviderCredential, secret: str, actor) -> None:
    credential.encryptedSecret = encrypt_credential_secret(secret)
    credential.version += 1
    credential.updatedBy = actor
    credential.save(update_fields=["encryptedSecret", "version", "updatedBy", "updatedAt"])
    _record_credential_audit(credential, "rotated", actor)


def _validated_secret(secret: str) -> str:
    if not isinstance(secret, str) or not secret.strip() or len(secret) > 4096:
        raise ValueError("credential secret is required")
    return secret


def _create_provider(
    request,
    *,
    display_name: str,
    template_id: str | None,
    api: str,
    api_base: str,
    secret: str,
) -> ModelProvider:
    provider = ModelProvider(
        workspace=getattr(request, "resource_workspace", None),
        displayName=display_name.strip(),
        template_id=template_id,
        api=api.strip(),
        apiBase=api_base.strip(),
    )
    provider.save()
    credential = ProviderCredential.objects.create(
        provider=provider,
        displayName=provider.displayName,
        encryptedSecret=encrypt_credential_secret(secret),
        createdBy=request.user,
        updatedBy=request.user,
    )
    _record_credential_audit(credential, "created", request.user)
    return provider


def _test_result(*, started_at: float, http_status: int | None = None, error: ModelProviderError | None = None) -> dict:
    latency_ms = max(0, round((perf_counter() - started_at) * 1000))
    if error is not None:
        return {
            "ok": False,
            "httpStatus": error.httpStatus,
            "latencyMs": latency_ms,
            "outputPreview": None,
            "errorKeyword": error.reasonType,
        }
    return {
        "ok": True,
        "httpStatus": http_status,
        "latencyMs": latency_ms,
        "outputPreview": None,
        "errorKeyword": None,
    }


def _active_provider(provider_id: str, *, workspace=None) -> ModelProvider:
    return ModelProvider.objects.select_for_update().get(
        id=provider_id.strip(),
        workspace=workspace,
        enabled=True,
        archivedAt__isnull=True,
    )


def _new_model_config(
    *,
    provider: ModelProvider,
    display_name: str,
    model_name: str,
    api_override: str | None,
    context_tokens: int,
    max_output_tokens: int,
    thinking_mode: str | None,
    thinking_modes: list[str],
    enabled: bool,
    resolved_api_base: str | None = None,
    family_id: str | None = None,
    revision: int = 1,
) -> ModelConfig:
    api_override = api_override.strip() if isinstance(api_override, str) else None
    if api_override not in {None, *MODEL_API_IDS}:
        raise ValueError("apiOverride is unsupported")
    values = {
        "provider": provider,
        "displayName": display_name.strip(),
        "modelName": model_name.strip(),
        "apiOverride": api_override,
        "resolvedApi": api_override or provider.api,
        "resolvedApiBase": resolved_api_base or provider.apiBase,
        "contextTokens": context_tokens,
        "maxOutputTokens": max_output_tokens,
        "thinkingMode": thinking_mode or "",
        "thinkingModes": thinking_modes,
        "enabled": enabled,
        "revision": revision,
    }
    if family_id is not None:
        values["familyId"] = family_id
    return ModelConfig(**values)


def _replace_provider_model_revisions(provider: ModelProvider, actor) -> None:
    current_models = list(
        ModelConfig.objects.select_for_update(of=("self",)).filter(provider=provider, isCurrent=True)
    )
    for current in current_models:
        replacement = _new_model_config(
            provider=provider,
            display_name=current.displayName,
            model_name=current.modelName,
            api_override=current.apiOverride,
            context_tokens=current.contextTokens,
            max_output_tokens=current.maxOutputTokens,
            thinking_mode=current.thinkingMode,
            thinking_modes=current.thinkingModes,
            enabled=current.enabled,
            family_id=current.familyId,
            revision=current.revision + 1,
        )
        current.isCurrent = False
        current.enabled = False
        current.save(update_fields=["isCurrent", "enabled", "updatedAt"])
        replacement.save()
        save_model_access(replacement, actor, None, changed_destination=True)


def _record_credential_audit(credential: ProviderCredential, action: str, actor) -> None:
    CredentialAuditEvent.objects.create(
        credentialId=credential.id,
        provider=credential.provider_id,
        displayName=credential.displayName,
        action=action,
        actor=actor,
    )
