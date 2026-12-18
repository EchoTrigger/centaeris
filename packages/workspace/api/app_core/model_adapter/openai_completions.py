import asyncio
import json
import re

from asgiref.sync import sync_to_async
from django.conf import settings
from openai import AsyncOpenAI, OpenAI

from .common import (
    ModelConfig,
    ModelProviderError,
    build_messages,
    build_tool_choice,
    build_tools,
    model_payload,
    model_database_operation,
    parse_tool_calls,
    provider_error,
    provider_event_error,
    provider_client_options,
    request_thinking_mode,
    resolve_model_route,
    resolve_model_secret,
    validate_prepared_prompt,
    observed_usage,
    output_token_limit_error,
    validated_usage,
)

GEMINI_TOOL_CONTINUATION_SCHEMA = "gemini_chat_tool_signatures.v1"
GEMINI_IMPORTED_TOOL_SIGNATURE = "skip_thought_signature_validator"


def _is_gemini(model: ModelConfig | None) -> bool:
    return getattr(getattr(model, "provider", None), "template_id", None) == "google"


def _gemini_tool_continuation(tool_calls: list[dict]) -> str:
    signatures = {}
    for call in tool_calls:
        extra = call.get("extra_content") or {}
        google = extra.get("google") if isinstance(extra, dict) else None
        signature = google.get("thought_signature") if isinstance(google, dict) else None
        if isinstance(signature, str) and signature:
            signatures[call["id"]] = signature
    if not tool_calls or tool_calls[0].get("id") not in signatures:
        raise ModelProviderError("provider_gemini_thought_signature_missing")
    return json.dumps(
        {"schema": GEMINI_TOOL_CONTINUATION_SCHEMA, "toolSignatures": signatures},
        separators=(",", ":"),
    )


def _project_gemini_messages(messages: list[dict]) -> None:
    for message in messages:
        if message["role"] != "assistant":
            continue
        raw = message.pop("reasoning_content", None)
        signatures = {}
        if isinstance(raw, str):
            try:
                continuation = json.loads(raw)
            except ValueError:
                continuation = None
            if (
                isinstance(continuation, dict)
                and continuation.get("schema") == GEMINI_TOOL_CONTINUATION_SCHEMA
            ):
                signatures = continuation.get("toolSignatures") or {}
        for index, call in enumerate(message.get("tool_calls") or []):
            signature = signatures.get(call["id"]) if isinstance(signatures, dict) else None
            if not isinstance(signature, str) or not signature:
                signature = None
            if signature is None and index == 0:
                signature = GEMINI_IMPORTED_TOOL_SIGNATURE
            if signature:
                call["extra_content"] = {"google": {"thought_signature": signature}}


@model_database_operation
def _client_arguments(model, request_body, *, title_session_id=None):
    _, api_base = resolve_model_route(model)
    return resolve_model_secret(model), api_base, provider_client_options(
        model, request_body, title_session_id=title_session_id,
    )


def open_ai_completions_client(model: ModelConfig, request_body: dict | None = None) -> OpenAI:
    api_key, api_base, options = _client_arguments(model, request_body)
    return OpenAI(
        api_key=api_key,
        base_url=api_base,
        timeout=settings.MODEL_PROVIDER_TIMEOUT_SECONDS,
        max_retries=0,
        **options,
    )


async def async_open_ai_completions_client(
    model: ModelConfig, request_body: dict | None = None, *, title_session_id: str | None = None,
) -> AsyncOpenAI:
    api_key, api_base, options = await sync_to_async(_client_arguments, thread_sensitive=True)(
        model, request_body, title_session_id=title_session_id,
    )
    return AsyncOpenAI(
        api_key=api_key,
        base_url=api_base,
        timeout=settings.MODEL_PROVIDER_TIMEOUT_SECONDS,
        max_retries=0,
        **options,
    )


def build_open_ai_completions_request(model: ModelConfig, request_body: dict) -> dict:
    prepared_prompt = validate_prepared_prompt(model, request_body)
    messages = build_messages(prepared_prompt)
    if _is_gemini(model):
        _project_gemini_messages(messages)
    payload = {
        "model": model.modelName,
        "messages": messages,
        "max_tokens": prepared_prompt["maxOutputTokens"],
    }
    thinking_mode = request_thinking_mode(model, request_body)
    if thinking_mode is not None:
        payload["reasoning_effort"] = thinking_mode
    tools = build_tools(prepared_prompt.get("toolDefinitions", []))
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = build_tool_choice(prepared_prompt.get("toolChoice"))
    return payload


@model_database_operation
def _completion_request(model, request_body):
    payload = build_open_ai_completions_request(model, request_body)
    return payload, _is_gemini(model)


def call_open_ai_completions(model: ModelConfig, request_body: dict, *, before_dispatch=None) -> dict:
    client = open_ai_completions_client(model, request_body)
    try:
        request, gemini = _completion_request(model, request_body)
        if before_dispatch is not None:
            before_dispatch()
        payload = model_payload(client.chat.completions.create(**request))
        if isinstance(payload.get("error"), dict):
            raise provider_event_error(payload["error"], client, usage=observed_usage(validated_usage, payload.get("usage")))
        return parse_open_ai_completions_response(payload, gemini=gemini)
    except Exception as error:
        mapped = provider_error(error, client=client)
        if mapped is not None:
            raise mapped from error
        raise
    finally:
        client.close()


async def stream_open_ai_completions(
    model: ModelConfig,
    request_body: dict,
    result_holder: dict,
    encode_event,
    *,
    before_dispatch=None,
):
    text_parts = []
    reasoning_parts = []
    reasoning_field = None
    tool_calls = {}
    usage = {}
    finish_reason = None
    client = await async_open_ai_completions_client(model, request_body)
    try:
        request, gemini = await sync_to_async(_completion_request, thread_sensitive=True)(model, request_body)
        request = request | {"stream": True}
        request["stream_options"] = {"include_usage": True}
        if before_dispatch is not None:
            await sync_to_async(before_dispatch, thread_sensitive=True)()
        stream = await client.chat.completions.create(**request)
        async for raw_chunk in stream:
            chunk = model_payload(raw_chunk)
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            if finish_reason is not None:
                continue
            failure = chunk.get("error")
            if isinstance(failure, dict):
                raise provider_event_error(failure, client, usage=observed_usage(validated_usage, usage))
            choices = chunk.get("choices")
            if choices is None:
                continue
            if not isinstance(choices, list):
                raise ModelProviderError("provider_response_invalid")
            if not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                raise ModelProviderError("provider_response_invalid")
            if choice.get("finish_reason") is not None:
                finish_reason = choice["finish_reason"]
                if not isinstance(finish_reason, str):
                    raise ModelProviderError("provider_response_invalid")
            delta = choice.get("delta")
            if delta is None:
                delta = {}
            if not isinstance(delta, dict):
                raise ModelProviderError("provider_response_invalid")
            chunk_reasoning_field, chunk_reasoning = _openai_reasoning(delta)
            if chunk_reasoning_field is not None:
                if reasoning_field is not None and reasoning_field != chunk_reasoning_field:
                    raise ModelProviderError("provider_response_invalid")
                reasoning_field = chunk_reasoning_field
                reasoning_parts.append(chunk_reasoning)
                if chunk_reasoning:
                    yield encode_event("reasoning", {"text": "".join(reasoning_parts)})
            content = delta.get("content")
            if content:
                if not isinstance(content, str):
                    raise ModelProviderError("provider_response_invalid")
                text_parts.append(content)
                yield encode_event("delta", {"delta": content})
            elif content is not None and not isinstance(content, str):
                raise ModelProviderError("provider_response_invalid")
            for call in delta.get("tool_calls") or []:
                index = call.get("index")
                if not isinstance(index, int):
                    raise ModelProviderError("provider_response_invalid")
                aggregate = tool_calls.setdefault(index, {"id": "", "name": "", "argsJson": ""})
                if call.get("id"):
                    aggregate["id"] = call["id"]
                function = call.get("function") or {}
                if function.get("name"):
                    aggregate["name"] += function["name"]
                if function.get("arguments"):
                    aggregate["argsJson"] += function["arguments"]
                if call.get("extra_content") is not None:
                    aggregate["extra_content"] = call["extra_content"]
    except asyncio.CancelledError:
        raise
    except Exception as error:
        mapped = provider_error(error, client=client)
        failure = mapped or error
        if not isinstance(failure, ModelProviderError):
            raise
        if finish_reason is None or failure.reasonType not in {
            "provider_stream_interrupted", "provider_timeout", "provider_unreachable"
        }:
            if failure.usage is None:
                failure.usage = observed_usage(validated_usage, usage)
            if failure is error:
                raise
            raise failure from error
    finally:
        await client.close()
    if finish_reason is None:
        raise ModelProviderError("provider_stream_interrupted", usage=observed_usage(validated_usage, usage))
    _reject_incomplete_finish(
        finish_reason, [tool_calls[index] for index in sorted(tool_calls)], usage, "".join(text_parts),
    )
    captured_usage = observed_usage(validated_usage, usage)
    parsed_calls = []
    raw_calls = []
    for index in sorted(tool_calls):
        call = tool_calls[index]
        if not call["id"] or not call["name"]:
            raise ModelProviderError("provider_response_invalid", usage=captured_usage)
        try:
            json.loads(call["argsJson"])
        except (TypeError, ValueError) as error:
            raise ModelProviderError("provider_response_invalid", usage=captured_usage) from error
        raw_calls.append(call)
        parsed_calls.append({key: call[key] for key in ("id", "name", "argsJson")})
    gemini_continuation = _gemini_tool_continuation(raw_calls) if gemini and raw_calls else None
    _reject_empty_final("".join(text_parts), parsed_calls, finish_reason, captured_usage)
    result_holder["result"] = {
        "text": "".join(text_parts),
        "reasoningContent": "".join(reasoning_parts) if reasoning_field is not None else None,
        "continuationReasoningContent": gemini_continuation or ("".join(reasoning_parts) if reasoning_field is not None else None),
        "toolCalls": parsed_calls,
        "usage": validated_usage(usage),
    }


def parse_open_ai_completions_response(payload: dict, *, gemini: bool = False) -> dict:
    usage = observed_usage(validated_usage, payload.get("usage"))
    try:
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ModelProviderError("provider_response_invalid")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ModelProviderError("provider_response_invalid")
        text = message.get("content")
        if text is None:
            text = ""
        if not isinstance(text, str):
            raise ModelProviderError("provider_response_invalid")
        _, reasoning_content = _openai_reasoning(message)
        raw_calls = message.get("tool_calls") or []
        if not isinstance(raw_calls, list) or any(not isinstance(call, dict) for call in raw_calls):
            raise ModelProviderError("provider_response_invalid")
        finish_reason = choice.get("finish_reason")
        _reject_incomplete_finish(finish_reason, [{
            "id": call.get("id"), "name": (call.get("function") or {}).get("name"),
            "argsJson": (call.get("function") or {}).get("arguments") or "",
        } for call in raw_calls], payload.get("usage"), text)
        _reject_empty_final(text, raw_calls, finish_reason, usage)
        gemini_continuation = _gemini_tool_continuation(raw_calls) if gemini and raw_calls else None
        return {
            "text": text,
            "reasoningContent": reasoning_content,
            "continuationReasoningContent": gemini_continuation or reasoning_content,
            "toolCalls": parse_tool_calls(raw_calls),
            "usage": validated_usage(payload.get("usage")),
        }
    except ModelProviderError as error:
        if error.usage is None:
            error.usage = usage
        raise
    except (TypeError, ValueError, AttributeError) as error:
        raise ModelProviderError("provider_response_invalid", usage=usage) from error


def _reject_incomplete_finish(finish_reason, calls: list[dict], usage, partial_content: str) -> None:
    if finish_reason in ("length", "max_tokens"):
        raise output_token_limit_error(
            calls, observed_usage(validated_usage, usage),
            length_stop=finish_reason == "length", partial_content=partial_content,
        )
    if finish_reason == "content_filter":
        raise ModelProviderError("incomplete_response", usage=observed_usage(validated_usage, usage))
    if finish_reason == "insufficient_system_resource":
        raise ModelProviderError("insufficient_system_resource", usage=observed_usage(validated_usage, usage))
    if finish_reason not in (None, "stop", "tool_calls", "function_call"):
        raise ModelProviderError("provider_response_invalid", usage=observed_usage(validated_usage, usage))


def _reject_empty_final(text: str, calls: list, finish_reason, usage) -> None:
    if not text.strip() and not calls:
        reason = "empty_final_response" if finish_reason == "stop" else "provider_response_invalid"
        raise ModelProviderError(reason, usage=usage)


def _openai_reasoning(payload: dict) -> tuple[str | None, str | None]:
    values = [
        (field, payload[field])
        for field in ("reasoning", "reasoning_content")
        if field in payload and payload[field] is not None
    ]
    if len(values) > 1:
        raise ModelProviderError("provider_response_invalid")
    if not values:
        return None, None
    field, value = values[0]
    if not isinstance(value, str):
        raise ModelProviderError("provider_response_invalid")
    return field, value
