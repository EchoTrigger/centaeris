import asyncio
import hashlib
import json
import logging
import re
from functools import wraps
import httpx
from .images import project_images

from asgiref.sync import sync_to_async
from django.db import connection
from anthropic import (
    APIError as AnthropicAPIError,
    APIConnectionError as AnthropicAPIConnectionError,
    APITimeoutError as AnthropicAPITimeoutError,
)
from openai import (
    APIError,
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    RateLimitError,
)

from ..credentials import CredentialDecryptionError, decrypt_credential_secret
from ..models import (
    AgentRun,
    MODEL_API_IDS,
    ModelConfig,
    ModelEndpointValidationError,
    ModelProvider,
    ModelRunLog,
    ProviderCredential,
    model_endpoint_origin,
    validate_thinking_mode,
    validate_model_endpoint,
)


MODEL_STREAM_SCHEMA = "api.model.stream.v1"
PREPARED_PROMPT_FIELDS = {"schema", "systemPrompt", "messages", "toolDefinitions", "toolChoice", "maxOutputTokens", "inputImages"}
logger = logging.getLogger(__name__)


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


def model_database_call(operation):
    return sync_to_async(model_database_operation(operation), thread_sensitive=True)


class ModelProviderError(RuntimeError):
    def __init__(
        self, reason_type: str, http_status: int | None = None, retry_after: str | None = None, *,
        truncated_tool_calls: list[dict] | None = None, usage: dict | None = None,
        length_stop: bool = False, partial_content: str = "",
    ):
        super().__init__(reason_type)
        self.reasonType = reason_type
        self.httpStatus = http_status
        self.retryAfter = retry_after
        self.providerMessage: str | None = None
        # Only output-limit failures carry rejected identities and argument digests.
        # Raw unfinished arguments must never cross the hosted failure boundary.
        self.truncatedToolCalls = truncated_tool_calls
        self.usage = usage
        self.lengthStop = length_stop
        self.partialContent = partial_content


def observed_usage(normalize, raw_usage) -> dict | None:
    """Retain billed usage without changing the reason a provider request stopped."""
    try:
        return normalize(raw_usage)
    except ModelProviderError:
        return None


def output_token_limit_error(
    calls: list[dict], usage: dict | None, *, length_stop: bool = False, partial_content: str = "",
) -> ModelProviderError:
    rejected = []
    for call in calls:
        args = call.get("argsJson")
        if not isinstance(args, str):
            raise ModelProviderError("provider_response_invalid", usage=usage)
        call_id, name = call.get("id"), call.get("name")
        encoded_args = args.encode("utf-8")
        rejected.append({
            "callId": call_id if isinstance(call_id, str) and call_id and call_id == call_id.strip() else None,
            "toolName": name if isinstance(name, str) and len(name.encode("utf-8")) <= 128
                and re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", name) else None,
            "argsBytes": len(encoded_args),
            "argsSha256": "sha256:" + hashlib.sha256(encoded_args).hexdigest(),
        })
    return ModelProviderError(
        "incomplete_output_token_limit", truncated_tool_calls=rejected, usage=usage,
        length_stop=length_stop, partial_content=partial_content,
    )


def safe_model_error_reason(error: Exception) -> str:
    return error.reasonType if isinstance(error, ModelProviderError) else "model_adapter_failed"


def model_payload(value) -> dict:
    model_dump = getattr(value, "model_dump", None)
    payload = model_dump() if callable(model_dump) else dict(value) if isinstance(value, dict) else None
    if not isinstance(payload, dict):
        raise ModelProviderError("provider_response_invalid")
    return payload


def _provider_message(details, client) -> str | None:
    # The SDK may unwrap error.message into body.message. Never use str(error),
    # response text, or the exception's generic message as a substitute.
    if not isinstance(details, dict):
        return None
    message = details.get("message")
    if not isinstance(message, str) or not message.strip():
        return None
    key = getattr(client, "api_key", None)
    if isinstance(key, str) and key:
        message = message.replace(key, "[redacted]")
    if re.search(r"""(?:authorization|cookie|password|api[_ -]?key|access[_ -]?token|secret|prompt|messages)["']?\s*[:=]|"""
                 r"bearer\s+\S+|-----BEGIN |[\ud800-\udfff]", message, re.I):
        return None
    message = re.sub(r"(?i)\b(?:sk-|gh[pousr]_|github_pat_|eyJ)[\w*-][\w.*-]{4,}[\w*-]", "[redacted]", message)
    message = re.sub(r"(?i)https?://\S*[?@]\S*", "[redacted]", message)
    message = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", message).strip()
    return (message[:1023] + "…" if len(message) > 1024 else message) or None


def provider_event_error(details, client, *, usage=None) -> ModelProviderError:
    code = details.get("code") or details.get("type") if isinstance(details, dict) else None
    reason = {
        "context_length_exceeded": "context_length_exceeded",
        "server_error": "provider_server_error",
        "rate_limit_exceeded": "provider_rate_limited",
        "rate_limit_error": "provider_rate_limited",
    }.get(code, "provider_response_invalid") if isinstance(code, str) else "provider_response_invalid"
    failure = ModelProviderError(reason, usage=usage)
    failure.providerMessage = _provider_message(details, client)
    return failure


def provider_error(error: Exception, *, client=None) -> ModelProviderError | None:
    body = getattr(error, "body", None)
    # An SDK can raise an in-band error after successful SSE headers.
    # A 200 on the stream is not an HTTP status for that failure.
    if client is not None and isinstance(error, (APIError, AnthropicAPIError)) and isinstance(body, dict):
        status = getattr(error, "status_code", None)
        if status is None or 200 <= status < 300:
            return provider_event_error(body.get("error", body), client)
    mapped = _classify_provider_error(error)
    if mapped is not None and client is not None and isinstance(body, dict):
        mapped.providerMessage = _provider_message(body.get("error", body), client)
    return mapped


def _classify_provider_error(error: Exception) -> ModelProviderError | None:
    if isinstance(error, ModelProviderError):
        return None
    if isinstance(error, httpx.TimeoutException):
        return ModelProviderError("provider_timeout")
    if isinstance(error, httpx.NetworkError):
        return ModelProviderError("provider_unreachable")
    if isinstance(error, httpx.RemoteProtocolError):
        return ModelProviderError("provider_stream_interrupted")
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    retry_after = headers.get("retry-after") if headers is not None else None
    if isinstance(error, AuthenticationError):
        return ModelProviderError("provider_authentication_failed", getattr(error, "status_code", 401))
    if isinstance(error, (APITimeoutError, AnthropicAPITimeoutError)):
        return ModelProviderError("provider_timeout")
    if isinstance(error, (APIConnectionError, AnthropicAPIConnectionError)):
        return ModelProviderError("provider_unreachable")
    status_code = getattr(error, "status_code", 429 if isinstance(error, RateLimitError) else None)
    body = getattr(error, "body", None)
    outer = {}
    if status_code == 429 and isinstance(error, APIStatusError):
        # OpenAI unwraps error.body. Recover sibling usage and quota signals
        # from the buffered response, keeping display text on the SDK path.
        try:
            payload = response.json()
        except (ValueError, RecursionError, httpx.ResponseNotRead):
            payload = None
        if isinstance(payload, dict) and "error" in payload:
            outer = payload
    details = body.get("error", body) if isinstance(body, dict) else {}
    if isinstance(details, dict) and details.get("code") == "context_length_exceeded":
        return ModelProviderError("context_length_exceeded", status_code)
    if status_code in {401, 403}:
        return ModelProviderError("provider_authentication_failed", status_code)
    if status_code == 429:
        # The SDK uses the same HTTP status for transient throttling and exhausted quota.
        envelope = body if isinstance(body, dict) else {}
        reports = (outer.get("usage"), envelope.get("usage"),
                   details.get("usage") if isinstance(details, dict) else None)
        limit_codes = (None, "rate_limit_error", "rate_limit_exceeded")
        signals = [outer.get("code"), envelope.get("code")]
        if outer.get("type") != "error":
            signals.append(outer.get("type"))
        if isinstance(details, dict):
            signals.extend((details.get("code"), details.get("type")))
        if "error" in envelope and envelope.get("type") != "error":
            signals.append(envelope.get("type"))
        if ((body is not None and not isinstance(body, dict)) or not isinstance(details, dict)
                or any(code not in limit_codes for code in signals)
                or any(raw not in (None, {}) for raw in reports)):
            return ModelProviderError("provider_request_rejected", status_code, retry_after,
                                      usage=_failure_usage(*reports))
        return ModelProviderError("provider_rate_limited", status_code, retry_after)
    if status_code == 408:
        return ModelProviderError("provider_timeout", status_code, retry_after)
    if isinstance(error, APIStatusError):
        return ModelProviderError(
            "provider_unavailable" if error.status_code >= 500 else "provider_request_rejected",
            error.status_code,
            retry_after,
        )
    if isinstance(status_code, int):
        return ModelProviderError(
            "provider_unavailable" if status_code >= 500 else "provider_request_rejected",
            status_code,
            retry_after,
        )
    return None


def _failure_usage(*reports) -> dict | None:
    """Combine independent fields without adding repeated counts or choosing between conflicts."""
    def count(key):
        values = {raw[key] for raw in reports if isinstance(raw, dict)
                  and type(raw.get(key)) is int and 0 <= raw[key] < 2**63}
        return values.pop() if len(values) == 1 else None

    usage = {key: count(key) for key in (
        "prompt_tokens", "completion_tokens", "total_tokens",
        "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
    )}
    return usage if any(value is not None for value in usage.values()) else None


def validated_usage(raw_usage) -> dict:
    required = {"prompt_tokens", "completion_tokens", "total_tokens"}
    if not isinstance(raw_usage, dict) or not required.issubset(raw_usage):
        raise ModelProviderError("provider_usage_invalid")
    if any(not isinstance(raw_usage[key], int) or raw_usage[key] < 0 for key in required):
        raise ModelProviderError("provider_usage_invalid")
    prompt_tokens = raw_usage["prompt_tokens"]
    hit_tokens = raw_usage.get("prompt_cache_hit_tokens")
    if hit_tokens is None:
        details = raw_usage.get("prompt_tokens_details")
        hit_tokens = details.get("cached_tokens") if isinstance(details, dict) else None
    if hit_tokens is None:
        hit_tokens = raw_usage.get("cache_read_input_tokens")
    miss_tokens = raw_usage.get("prompt_cache_miss_tokens")
    if hit_tokens is not None and miss_tokens is None:
        miss_tokens = prompt_tokens - hit_tokens
    if any(
        value is not None and (not isinstance(value, int) or value < 0)
        for value in (hit_tokens, miss_tokens)
    ):
        raise ModelProviderError("provider_usage_invalid")
    if hit_tokens is not None and miss_tokens is not None and hit_tokens + miss_tokens != prompt_tokens:
        raise ModelProviderError("provider_usage_invalid")
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": raw_usage["completion_tokens"],
        "total_tokens": raw_usage["total_tokens"],
        "prompt_cache_hit_tokens": hit_tokens,
        "prompt_cache_miss_tokens": miss_tokens,
    }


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


def resolve_model_secret(model: ModelConfig) -> str:
    credential = credential_for_model(model)
    try:
        return decrypt_credential_secret(credential.encryptedSecret)
    except CredentialDecryptionError as error:
        raise ModelProviderError("provider_secret_decryption_failed") from error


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
    run_id = (request_body or {}).get("agentRunId")
    if run_id:
        try:
            session_id = AgentRun.objects.get(id=run_id, modelConfig_id=model.id).session_id
        except AgentRun.DoesNotExist as error:
            raise ModelProviderError("model_session_unavailable") from error
        if "subagentJobId" in request_body:
            # The relay verified the job and lease. Derive its conversation
            # from Runtime's immutable binding, never a caller-supplied ID.
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT child_session_id FROM runtime.subagent_job_bindings "
                    "WHERE job_id=%s AND parent_agent_run_id=%s",
                    [request_body["subagentJobId"], run_id],
                )
                row = cursor.fetchone()
            if not row or not row[0] or row[0] == session_id:
                raise ModelProviderError("model_session_unavailable")
            session_id = row[0]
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


def validate_prepared_prompt(model: ModelConfig, request_body: dict) -> dict:
    prepared_prompt = request_body.get("preparedPrompt")
    if not isinstance(prepared_prompt, dict) or prepared_prompt.get("schema") != "prepared_prompt.v1":
        raise ModelProviderError("prepared_prompt_invalid")
    if set(prepared_prompt) - PREPARED_PROMPT_FIELDS:
        raise ModelProviderError("prepared_prompt_fields_invalid")
    max_output_tokens = prepared_prompt.get("maxOutputTokens")
    if (
        not isinstance(max_output_tokens, int)
        or isinstance(max_output_tokens, bool)
        or max_output_tokens <= 0
        or max_output_tokens > model.maxOutputTokens
    ):
        raise ModelProviderError("prepared_prompt_output_limit_mismatch")
    build_messages(prepared_prompt)
    tools = build_tools(prepared_prompt.get("toolDefinitions"))
    tool_choice = prepared_prompt.get("toolChoice")
    if tools:
        build_tool_choice(tool_choice)
        if tool_choice.get("type") == "specific":
            projected_names = {tool["function"]["name"] for tool in tools}
            if tool_choice.get("name") not in projected_names:
                raise ModelProviderError("prepared_prompt_tool_choice_invalid")
    elif tool_choice != {"type": "none"}:
        raise ModelProviderError("prepared_prompt_tool_choice_invalid")
    return prepared_prompt


def request_thinking_mode(model: ModelConfig, request_body: dict) -> str | None:
    value = request_body.get("thinkingMode")
    if value is None:
        return None
    try:
        validate_thinking_mode(value)
    except ValueError as error:
        raise ModelProviderError("model_thinking_mode_unsupported") from error
    if value not in model.thinkingModes:
        raise ModelProviderError("model_thinking_mode_unsupported")
    return value


def build_messages(prepared_prompt: dict, image_api: str = "openai_completions") -> list[dict]:
    messages = []
    system_prompt = prepared_prompt.get("systemPrompt")
    if system_prompt is not None and (
        not isinstance(system_prompt, str) or not system_prompt.strip()
    ):
        raise ModelProviderError("prepared_prompt_system_prompt_invalid")
    if isinstance(system_prompt, str) and system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt})
    raw_messages = prepared_prompt.get("messages")
    if not isinstance(raw_messages, list):
        raise ModelProviderError("prepared_prompt_messages_invalid")
    pending_tool_call_ids = []
    seen_message_ids = set()
    seen_tool_call_ids = set()
    message_indexes = {}
    for message in raw_messages:
        projected_index = len(messages)
        if not isinstance(message, dict):
            raise ModelProviderError("prepared_prompt_message_invalid")
        message_id = message.get("messageId")
        if not isinstance(message_id, str) or not message_id.strip():
            raise ModelProviderError("prepared_prompt_message_id_invalid")
        if message_id in seen_message_ids:
            raise ModelProviderError("prepared_prompt_message_id_duplicate")
        seen_message_ids.add(message_id)
        role = message.get("role")
        if role not in {"system", "user", "assistant", "tool"}:
            raise ModelProviderError("prepared_prompt_message_role_invalid")
        allowed_fields = {"messageId", "role", "content"}
        if role == "assistant":
            allowed_fields |= {"toolCalls", "reasoningContent"}
        elif role == "tool":
            allowed_fields.add("toolCallId")
        if set(message) - allowed_fields:
            raise ModelProviderError("prepared_prompt_message_fields_invalid")
        if pending_tool_call_ids and role != "tool":
            raise ModelProviderError("prepared_prompt_tool_pairing_invalid")
        content = message.get("content", "")
        if not isinstance(content, str):
            raise ModelProviderError("prepared_prompt_message_content_invalid")
        if role == "assistant":
            item = {"role": "assistant", "content": content}
            tool_calls = assistant_tool_calls(message)
            if tool_calls:
                item["tool_calls"] = tool_calls
                for call in tool_calls:
                    if call["id"] in seen_tool_call_ids:
                        raise ModelProviderError("prepared_prompt_tool_call_id_duplicate")
                    seen_tool_call_ids.add(call["id"])
                    pending_tool_call_ids.append(call["id"])
            reasoning_content = message.get("reasoningContent")
            if reasoning_content is not None and not isinstance(reasoning_content, str):
                raise ModelProviderError("prepared_prompt_reasoning_content_invalid")
            if isinstance(reasoning_content, str):
                item["reasoning_content"] = reasoning_content
            messages.append(item)
        elif role == "tool":
            tool_call_id = message.get("toolCallId")
            if not isinstance(tool_call_id, str) or not tool_call_id:
                raise ModelProviderError("prepared_prompt_tool_result_missing_call_id")
            if not pending_tool_call_ids or pending_tool_call_ids[0] != tool_call_id:
                raise ModelProviderError("prepared_prompt_tool_pairing_invalid")
            pending_tool_call_ids.pop(0)
            messages.append({"role": "tool", "tool_call_id": tool_call_id, "content": content})
        elif role in {"system", "user"} and content.strip():
            messages.append({"role": role, "content": content})
        if len(messages) > projected_index:
            message_indexes[message_id] = projected_index
    if pending_tool_call_ids:
        raise ModelProviderError("prepared_prompt_tool_pairing_invalid")
    if not messages:
        raise ModelProviderError("prepared_prompt_messages_required")
    try:
        return project_images(prepared_prompt, messages, message_indexes, image_api)
    except ValueError as error:
        raise ModelProviderError(str(error)) from error


def assistant_tool_calls(message: dict) -> list[dict]:
    raw_calls = message.get("toolCalls", [])
    if not isinstance(raw_calls, list):
        raise ModelProviderError("prepared_prompt_tool_calls_invalid")
    calls = []
    for call in raw_calls:
        if not isinstance(call, dict) or set(call) != {"id", "name", "argsJson"}:
            raise ModelProviderError("prepared_prompt_tool_call_invalid")
        call_id = call.get("id")
        name = call.get("name")
        args_json = call.get("argsJson")
        if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
            raise ModelProviderError("prepared_prompt_tool_call_invalid")
        if not isinstance(args_json, str):
            raise ModelProviderError("prepared_prompt_tool_call_args_invalid")
        try:
            json.loads(args_json)
        except (TypeError, ValueError) as error:
            raise ModelProviderError("prepared_prompt_tool_call_args_invalid") from error
        calls.append(
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": args_json},
            }
        )
    return calls


def build_tools(tool_definitions) -> list[dict]:
    if not isinstance(tool_definitions, list):
        raise ModelProviderError("prepared_prompt_tool_definitions_invalid")
    tools = []
    seen_names = set()
    for definition in tool_definitions:
        if not isinstance(definition, dict) or set(definition) != {
            "name",
            "description",
            "inputSchema",
        }:
            raise ModelProviderError("prepared_prompt_tool_definition_invalid")
        name = definition.get("name")
        description = definition.get("description")
        input_schema = definition.get("inputSchema")
        if not isinstance(name, str) or not name or not isinstance(description, str):
            raise ModelProviderError("prepared_prompt_tool_definition_invalid")
        if not isinstance(input_schema, dict) or name in seen_names:
            raise ModelProviderError("prepared_prompt_tool_definition_schema_invalid")
        seen_names.add(name)
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": input_schema,
                },
            }
        )
    return tools


def build_tool_choice(tool_choice) -> str | dict:
    if not isinstance(tool_choice, dict):
        raise ModelProviderError("prepared_prompt_tool_choice_invalid")
    kind = tool_choice.get("type")
    if kind in {"auto", "none", "required"} and set(tool_choice) == {"type"}:
        return kind
    if kind == "specific" and set(tool_choice) == {"type", "name"}:
        name = tool_choice.get("name")
        if isinstance(name, str) and name:
            return {"type": "function", "function": {"name": name}}
    raise ModelProviderError("prepared_prompt_tool_choice_invalid")


def parse_tool_calls(raw_tool_calls) -> list[dict]:
    if not raw_tool_calls:
        return []
    if not isinstance(raw_tool_calls, list):
        raise RuntimeError("model provider tool_calls must be a list")
    calls = []
    for index, item in enumerate(raw_tool_calls):
        function = item.get("function", {}) if isinstance(item, dict) else {}
        name = function.get("name")
        arguments = function.get("arguments", "{}")
        if not isinstance(name, str) or not name or not isinstance(arguments, str):
            raise RuntimeError("model provider tool call is invalid")
        try:
            json.loads(arguments or "{}")
        except ValueError as error:
            raise RuntimeError("model provider tool call arguments are invalid") from error
        calls.append(
            {
                "id": str(item.get("id") or f"call_{index}"),
                "name": name,
                "argsJson": arguments if arguments.strip() else "{}",
            }
        )
    return calls


@model_database_operation
def fake_model_response(model: ModelConfig, request_body: dict) -> dict:
    prepared_prompt = validate_prepared_prompt(model, request_body)
    messages = prepared_prompt["messages"]
    if model.modelName == "fake-streaming":
        return {"text": "流式输出用于验证断线续传。" * 20, "toolCalls": [], "usage": zero_usage()}
    if model.modelName in {"fake-evidence", "fake-evidence-pdf"}:
        query = "preop" if model.modelName == "fake-evidence-pdf" else "术前"
        agent_run_id = str(request_body.get("agentRunId", "")).strip()
        completed_calls = ModelRunLog.objects.filter(agentRunId=agent_run_id, status="success").count() if agent_run_id else 0
        tool_results = [message.get("content", "") for message in messages if message.get("role") == "tool"]
        if completed_calls == 0:
            return fake_tool_call("call_rga", "bash", {"command": f'rga -n "{query}" /mnt/data', "timeoutMs": 10000})
        latest = tool_results[-1] if tool_results else ""
        if completed_calls == 1 and "Bash ok" in latest:
            matched_path = re.search(r"/mnt/data/[^\s:]+\.(?:md|txt|pdf)", latest, flags=re.IGNORECASE)
            if matched_path is None:
                return {"text": "未在授权资料中找到可读取的依据。", "toolCalls": [], "usage": zero_usage()}
            return fake_tool_call("call_read", "read", {"path": matched_path.group(0), "limit": 50})
        return {"text": "根据授权资料，术前应完成身份确认和风险告知。", "toolCalls": [], "usage": zero_usage()}
    if model.modelName == "fake-bash":
        tool_results = [message.get("content", "") for message in messages if message.get("role") == "tool"]
        if not tool_results:
            return fake_tool_call("call_bash", "bash", {"command": "printf remote-bash-ok", "timeoutMs": 5000})
        text = "远程 Bash 执行成功。" if "remote-bash-ok" in tool_results[-1] else "Bash 结构化失败；未执行本地回退。"
        return {"text": text, "toolCalls": [], "usage": zero_usage()}
    if model.modelName == "fake-tool-call":
        if not any(message.get("role") == "tool" for message in messages):
            return fake_tool_call("call_write", "write", {"filename": "report.md", "content": "hello", "mimeType": "text/markdown"})
        return {"text": "已生成 report.md。", "toolCalls": [], "usage": zero_usage()}
    return {"text": "这是最小纵切响应。", "toolCalls": [], "usage": zero_usage()}


def zero_usage() -> dict:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def fake_tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {"text": "", "toolCalls": [{"id": call_id, "name": name, "argsJson": json.dumps(arguments)}], "usage": zero_usage()}


@model_database_call
def record_model_run(
    *,
    agent_run_id: str,
    model: ModelConfig,
    status: str,
    usage: dict | None = None,
    error: str = "",
) -> None:
    usage = usage or {}
    ModelRunLog.objects.create(
        agentRunId=agent_run_id,
        modelConfig=model,
        status=status,
        promptTokens=usage.get("prompt_tokens"),
        completionTokens=usage.get("completion_tokens"),
        totalTokens=usage.get("total_tokens"),
        promptCacheHitTokens=usage.get("prompt_cache_hit_tokens"),
        promptCacheMissTokens=usage.get("prompt_cache_miss_tokens"),
        error=error,
    )


async def record_model_run_cancellation_safe(**kwargs) -> None:
    record_task = asyncio.create_task(record_model_run(**kwargs))
    cancellation = None
    while not record_task.done():
        try:
            await asyncio.shield(record_task)
        except asyncio.CancelledError as error:
            cancellation = error
    record_task.result()
    if cancellation is not None:
        raise cancellation
