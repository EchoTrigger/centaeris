import asyncio
import json
import logging
from copy import copy

from asgiref.sync import sync_to_async
from django.conf import settings

from ..credentials import encrypt_credential_secret
from ..model_usage import model_attempt, record_usage
from ..models import AgentRun, ModelConfig
from . import anthropic_messages, openai_completions, openai_responses
from .anthropic_messages import call_anthropic_messages, stream_anthropic_messages
from .common import (
    MODEL_STREAM_SCHEMA,
    ModelProviderError,
    build_messages,
    build_tool_choice,
    build_tools,
    credential_for_model,
    credential_for_provider,
    fake_model_response,
    model_payload,
    provider_error,
    model_database_operation,
    record_model_run,
    record_model_run_cancellation_safe,
    resolve_model_route,
    resolve_model_secret,
    safe_model_error_reason,
    validate_prepared_prompt,
    validated_usage,
)
from .openai_completions import (
    async_open_ai_completions_client,
    build_open_ai_completions_request,
    call_open_ai_completions,
    open_ai_completions_client,
    stream_open_ai_completions,
)
from .openai_responses import call_open_ai_responses, stream_open_ai_responses
from .diagnostics import report_model_failure

logger = logging.getLogger(__name__)


@model_database_operation
def _load_model_attempt(agent_run_id, model_config_ref, *, diagnostic_only, before_dispatch):
    # The diagnostic endpoint must never load a provider if the route changed after admission.
    if diagnostic_only:
        model = ModelConfig.objects.get(id=model_config_ref, provider__isnull=True)
    else:
        model = ModelConfig.objects.get(id=model_config_ref)
    if model.provider_id is None and before_dispatch is not None:
        # The final diagnostic check already loads the authorized Run. SDK calls check at send time.
        run = before_dispatch()
    else:
        run = AgentRun.objects.only("workspace_id", "user_id", "modelConfig_id").filter(
            pk=agent_run_id, session__deletedAt__isnull=True,
        ).first()
    if run is None or run.pk != agent_run_id or run.modelConfig_id != model.pk:
        raise ModelProviderError("model_dispatch_authority_denied")
    return model, model_attempt(run)


_record_model_log = model_database_operation(record_usage)


def _report_log_failure(agent_run_id, log_error):
    logger.error("Model failure log could not be recorded", extra={
        "agentRunId": agent_run_id,
        "transitionReason": "model_failure_log_unavailable",
        "exceptionType": type(log_error).__name__,
    })


def encode_model_stream_event(event_type: str, payload: dict) -> bytes:
    event = {"schema": MODEL_STREAM_SCHEMA, "type": event_type} | payload
    body = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event_type}\ndata: {body}\n\n".encode("utf-8")


def call_model(model: ModelConfig, request_body: dict, cancel_event=None, *, before_dispatch=None) -> dict:
    if model.provider_id is None:
        if before_dispatch is not None:
            before_dispatch()
        return fake_model_response(model, request_body)
    if cancel_event is not None and cancel_event.is_set():
        raise ModelProviderError("model_run_cancelled")
    api, _ = model_database_operation(resolve_model_route)(model)
    dispatch = {'before_dispatch': before_dispatch} if before_dispatch is not None else {}
    if api == "openai-completions":
        return call_open_ai_completions(model, request_body, **dispatch)
    if api == "openai-responses":
        return call_open_ai_responses(model, request_body, **dispatch)
    if api == "anthropic-messages":
        return call_anthropic_messages(model, request_body, **dispatch)
    raise ModelProviderError("provider_api_unsupported")


def run_model(agent_run_id: str, model_config_ref: str, request_body: dict, cancel_event=None, *,
              before_dispatch=None, diagnostic_only=False) -> dict:
    model, attempt = _load_model_attempt(
        agent_run_id, model_config_ref, diagnostic_only=diagnostic_only, before_dispatch=before_dispatch,
    )
    try:
        dispatch = {}
        if model.provider_id is not None and before_dispatch is not None:
            dispatch["before_dispatch"] = before_dispatch
        result = call_model(model, request_body, cancel_event, **dispatch)
        usage = validated_usage(result.get("usage"))
        response = {
            "text": result["text"],
            "reasoningContent": result.get("reasoningContent"),
            "continuationReasoningContent": result.get("continuationReasoningContent"),
            "toolCalls": result.get("toolCalls", []),
            "usage": usage,
        }
    except Exception as error:
        report_model_failure(agent_run_id, model_config_ref, "generate", error)
        try:
            _record_model_log(
                attempt, status="error", error=safe_model_error_reason(error),
                usage=error.usage if isinstance(error, ModelProviderError) else None,
            )
        except Exception as log_error:
            _report_log_failure(agent_run_id, log_error)
        raise

    _record_model_log(attempt, status="success", usage=usage)
    return response


async def stream_model_async(agent_run_id: str, model_config_ref: str, request_body: dict, *,
                             before_dispatch=None, diagnostic_only=False):
    model, attempt = await sync_to_async(_load_model_attempt, thread_sensitive=True)(
        agent_run_id, model_config_ref, diagnostic_only=diagnostic_only, before_dispatch=before_dispatch,
    )
    usage = None
    terminal_delivered = False
    provider_stream = None
    try:
        if model.provider_id is None:
            result = await sync_to_async(fake_model_response, thread_sensitive=True)(model, request_body)
            text = result["text"]
            for index in range(0, len(text), 4):
                await asyncio.sleep(0.02)
                yield encode_model_stream_event("delta", {"delta": text[index : index + 4]})
        else:
            api, _ = await sync_to_async(
                model_database_operation(resolve_model_route), thread_sensitive=True,
            )(model)
            result_holder = {}
            dispatch = {'before_dispatch': before_dispatch} if before_dispatch is not None else {}
            if api == "openai-completions":
                provider_stream = stream_open_ai_completions(model, request_body, result_holder, encode_model_stream_event, **dispatch)
            elif api == "openai-responses":
                provider_stream = stream_open_ai_responses(model, request_body, result_holder, encode_model_stream_event, **dispatch)
            elif api == "anthropic-messages":
                provider_stream = stream_anthropic_messages(model, request_body, result_holder, encode_model_stream_event, **dispatch)
            else:
                raise ModelProviderError("provider_api_unsupported")
            try:
                async for event in provider_stream:
                    yield event
            finally:
                await provider_stream.aclose()
                provider_stream = None
            result = result_holder["result"]
        usage = validated_usage(result.get("usage"))
        yield encode_model_stream_event(
            "result",
            {
                "text": result["text"],
                "reasoningContent": result.get("reasoningContent"),
                "continuationReasoningContent": result.get("continuationReasoningContent"),
                "toolCalls": result.get("toolCalls", []),
                "usage": usage,
            },
        )
        terminal_delivered = True
        await record_model_run_cancellation_safe(attempt=attempt, status="success", usage=usage)
    except (asyncio.CancelledError, GeneratorExit):
        if not terminal_delivered:
            try:
                await record_model_run_cancellation_safe(
                    attempt=attempt, status="error", usage=usage, error="provider_stream_cancelled",
                )
            except (asyncio.CancelledError, GeneratorExit):
                pass
            except Exception as log_error:
                logger.error("Model cancellation log could not be recorded", extra={
                    "agentRunId": agent_run_id,
                    "transitionReason": "model_cancellation_log_unavailable",
                    "exceptionType": type(log_error).__name__,
                })
        raise
    except Exception as error:
        if terminal_delivered:
            raise
        report_model_failure(agent_run_id, model_config_ref, "stream", error)
        try:
            await record_model_run(
                attempt=attempt,
                status="error",
                error=safe_model_error_reason(error),
                usage=error.usage if isinstance(error, ModelProviderError) else None,
            )
        except Exception as log_error:
            _report_log_failure(agent_run_id, log_error)
        raise
    finally:
        if provider_stream is not None:
            await provider_stream.aclose()


def test_model_config(model: ModelConfig) -> int:
    """Report the provider's HTTP response without waiting for generation."""
    probe_model = copy(model)
    probe_model.maxOutputTokens = min(model.maxOutputTokens, 32)
    request_body = {
        "preparedPrompt": {
            "schema": "prepared_prompt.v1",
            "messages": [{"messageId": "health", "role": "user", "content": "Reply OK."}],
            "toolDefinitions": [],
            "toolChoice": {"type": "none"},
            "maxOutputTokens": probe_model.maxOutputTokens,
        }
    }
    api, _ = model_database_operation(resolve_model_route)(probe_model)
    if api == "openai-completions":
        payload = openai_completions.build_open_ai_completions_request(probe_model, request_body)
        client = openai_completions.open_ai_completions_client(probe_model, request_body)
        resource = client.chat.completions
    elif api == "openai-responses":
        payload = openai_responses.build_open_ai_responses_request(probe_model, request_body)
        client = openai_responses.open_ai_responses_client(probe_model, request_body)
        resource = client.responses
    elif api == "anthropic-messages":
        payload = anthropic_messages.build_anthropic_messages_request(probe_model, request_body)
        client = anthropic_messages.anthropic_messages_client(probe_model, request_body)
        resource = client.messages
    else:
        raise ModelProviderError("provider_api_unsupported")

    timeout = min(settings.MODEL_PROVIDER_TIMEOUT_SECONDS, 12)
    try:
        with resource.with_streaming_response.create(**payload, stream=True, timeout=timeout) as response:
            return response.status_code
    except Exception as error:
        mapped = provider_error(error)
        if mapped is not None:
            raise mapped from error
        raise
    finally:
        client.close()
