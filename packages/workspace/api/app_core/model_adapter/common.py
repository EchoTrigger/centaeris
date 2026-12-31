"""Validate live provider credentials, routes and request identities for the Worker."""
from functools import wraps

from django.db import connection

from ..models import (
    AgentRun,
    MODEL_API_IDS,
    ModelConfig,
    ModelEndpointValidationError,
    ModelProvider,
    ProviderCredential,
    model_endpoint_origin,
    validate_model_endpoint,
)


class ModelProviderError(RuntimeError):
    def __init__(self, reason_type: str, http_status: int | None = None):
        super().__init__(reason_type)
        self.reasonType = reason_type
        self.httpStatus = http_status


def release_model_connection():
    # A caller-owned transaction cannot surrender its connection here.
    # Inspect an open connection first: get_autocommit() can connect.
    if (
        connection.connection is not None
        and not connection.in_atomic_block
        and connection.get_autocommit()
    ):
        connection.close()


def model_database_operation(operation):
    """Finish one ordinary ORM fragment before the model's next external wait."""
    @wraps(operation)
    def call(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        finally:
            release_model_connection()

    return call


def safe_model_error_reason(error: Exception) -> str:
    return error.reasonType if isinstance(error, ModelProviderError) else "model_adapter_failed"


def credential_for_provider(provider: ModelProvider, lock: bool = False) -> ProviderCredential:
    query = ProviderCredential.objects
    if lock:
        query = query.select_for_update()
    try:
        return query.get(provider_id=provider.id)
    except ProviderCredential.DoesNotExist as error:
        raise ModelProviderError("provider_secret_unavailable") from error


def credential_for_model(model: ModelConfig, lock: bool = False) -> ProviderCredential:
    if model.provider_id is None:
        raise ModelProviderError("provider_secret_unavailable")
    # Read the route and secret in one snapshot even if the caller cached a provider.
    query = ProviderCredential.objects.select_related("provider")
    if lock:
        query = query.select_for_update()
    try:
        credential = query.get(provider_id=model.provider_id)
    except ProviderCredential.DoesNotExist as error:
        raise ModelProviderError("provider_secret_unavailable") from error
    provider = credential.provider
    if not provider.enabled or provider.archivedAt is not None:
        raise ModelProviderError("provider_unavailable")
    # Immutable catalog templates may explicitly route individual models to other hosts.
    if provider.template_id is None:
        try:
            if model_endpoint_origin(model.resolvedApiBase) != model_endpoint_origin(provider.apiBase):
                raise ModelProviderError("provider_unavailable")
        except ModelEndpointValidationError as error:
            raise ModelProviderError(error.code) from error
    return credential


def resolve_model_route(model: ModelConfig) -> tuple[str, str]:
    if model.provider_id is None:
        raise ModelProviderError("provider_unsupported")
    try:
        provider = ModelProvider.objects.get(id=model.provider_id)
    except ModelProvider.DoesNotExist as error:
        raise ModelProviderError("provider_unavailable") from error
    if not provider.enabled or provider.archivedAt is not None:
        raise ModelProviderError("provider_unavailable")
    if model.resolvedApi not in MODEL_API_IDS:
        raise ModelProviderError("provider_api_unsupported")
    try:
        validate_model_endpoint(model.resolvedApiBase)
    except ModelEndpointValidationError as error:
        raise ModelProviderError(error.code) from error
    return model.resolvedApi, model.resolvedApiBase


def provider_client_options(
    model: ModelConfig, request_body: dict | None = None, *, title_session_id: str | None = None,
) -> dict:
    template = getattr(getattr(model, "provider", None), "template_id", None)
    if template not in {"opencode_zen_go", "command_code_goat"}:
        return {}
    if request_body is not None and ("subagentJobId" in request_body or "subagentLeaseOwner" in request_body):
        raise ModelProviderError("model_session_unavailable")
    run_id = (request_body or {}).get("agentRunId")
    if run_id:
        try:
            session_id = AgentRun.objects.get(id=run_id, modelConfig_id=model.id).session_id
        except AgentRun.DoesNotExist as error:
            raise ModelProviderError("model_session_unavailable") from error
    elif template == "command_code_goat" and title_session_id is not None:
        session_id = title_session_id
    else:
        session_id = f"model-test:{model.id}"
    if template == "command_code_goat":
        if not (isinstance(session_id, str) and session_id.strip() and len(session_id) <= 256
                and session_id.isascii() and session_id.isprintable()):
            raise ModelProviderError("model_session_unavailable")
        return {"default_headers": {"CommandCode-Session-Id": session_id}}
    return {"default_headers": {
        "User-Agent": "CentaerisWorkspace",
        "x-opencode-session": session_id,
    }}
