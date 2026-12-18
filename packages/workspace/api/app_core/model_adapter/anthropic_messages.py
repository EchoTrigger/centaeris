import asyncio
import json

from anthropic import Anthropic, AsyncAnthropic, DefaultAsyncHttpxClient, DefaultHttpxClient
from asgiref.sync import sync_to_async
from django.conf import settings

from .common import (
    ModelConfig,
    ModelProviderError,
    build_messages,
    build_tool_choice,
    build_tools,
    model_payload,
    model_database_operation,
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


@model_database_operation
def _client_arguments(model, request_body, *, title_session_id=None):
    _, api_base = resolve_model_route(model)
    return resolve_model_secret(model), api_base, provider_client_options(
        model, request_body, title_session_id=title_session_id,
    )


def anthropic_messages_client(model: ModelConfig, request_body: dict | None = None) -> Anthropic:
    api_key, api_base, options = _client_arguments(model, request_body)
    return Anthropic(
        api_key=api_key,
        base_url=api_base,
        http_client=DefaultHttpxClient(follow_redirects=False),
        timeout=settings.MODEL_PROVIDER_TIMEOUT_SECONDS,
        max_retries=0,
        **options,
    )


async def async_anthropic_messages_client(
    model: ModelConfig, request_body: dict | None = None, *, title_session_id: str | None = None,
) -> AsyncAnthropic:
    api_key, api_base, options = await sync_to_async(_client_arguments, thread_sensitive=True)(
        model, request_body, title_session_id=title_session_id,
    )
    return AsyncAnthropic(
        api_key=api_key,
        base_url=api_base,
        http_client=DefaultAsyncHttpxClient(follow_redirects=False),
        timeout=settings.MODEL_PROVIDER_TIMEOUT_SECONDS,
        max_retries=0,
        **options,
    )


def build_anthropic_messages_request(model: ModelConfig, request_body: dict) -> dict:
    prepared_prompt = validate_prepared_prompt(model, request_body)
    messages = build_messages(prepared_prompt, "anthropic_messages")
    system = "\n\n".join(
        message["content"] for message in messages if message["role"] == "system"
    )
    payload = {
        "model": model.modelName,
        "max_tokens": prepared_prompt["maxOutputTokens"],
        "messages": anthropic_messages(messages),
    }
    thinking_mode = request_thinking_mode(model, request_body)
    if thinking_mode is not None:
        payload["output_config"] = {"effort": thinking_mode}
    if system:
        payload["system"] = system
    tools = build_tools(prepared_prompt.get("toolDefinitions", []))
    choice = build_tool_choice(prepared_prompt.get("toolChoice")) if tools else "none"
    if tools and choice != "none":
        payload["tools"] = [
            {
                "name": tool["function"]["name"],
                "description": tool["function"]["description"],
                "input_schema": tool["function"]["parameters"],
            }
            for tool in tools
        ]
        payload["tool_choice"] = anthropic_tool_choice(choice)
    return payload


def anthropic_messages(messages: list[dict]) -> list[dict]:
    projected = []
    for message in messages:
        role = message["role"]
        if role == "system":
            continue
        if role == "tool":
            projected.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": message["tool_call_id"],
                            "content": message["content"],
                        }
                    ],
                }
            )
            continue
        if role == "assistant" and message.get("tool_calls"):
            content = []
            if message["content"]:
                content.append({"type": "text", "text": message["content"]})
            for call in message["tool_calls"]:
                content.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["function"]["name"],
                        "input": json.loads(call["function"]["arguments"]),
                    }
                )
            projected.append({"role": "assistant", "content": content})
            continue
        projected.append({"role": role, "content": message["content"]})
    return projected


def anthropic_tool_choice(choice: str | dict) -> dict:
    if choice == "auto":
        return {"type": "auto"}
    if choice == "required":
        return {"type": "any"}
    if isinstance(choice, dict):
        return {"type": "tool", "name": choice["function"]["name"]}
    raise ModelProviderError("prepared_prompt_tool_choice_invalid")


def call_anthropic_messages(model: ModelConfig, request_body: dict, *, before_dispatch=None) -> dict:
    client = anthropic_messages_client(model, request_body)
    try:
        request = build_anthropic_messages_request(model, request_body)
        if before_dispatch is not None:
            before_dispatch()
        payload = model_payload(client.messages.create(**request))
        if isinstance(payload.get("error"), dict):
            raise provider_event_error(payload["error"], client)
        return parse_anthropic_message(payload)
    except Exception as error:
        mapped = provider_error(error, client=client)
        if mapped is not None:
            raise mapped from error
        raise
    finally:
        client.close()


async def stream_anthropic_messages(
    model: ModelConfig,
    request_body: dict,
    result_holder: dict,
    encode_event,
    *,
    before_dispatch=None,
):
    text_parts = []
    reasoning_blocks = {}
    tool_calls = {}
    usage = {}
    saw_stop = False
    stop_reason = None
    client = await async_anthropic_messages_client(model, request_body)
    try:
        request = build_anthropic_messages_request(model, request_body) | {"stream": True}
        if before_dispatch is not None:
            await sync_to_async(before_dispatch, thread_sensitive=True)()
        stream = await client.messages.create(**request)
        async for raw_event in stream:
            event = model_payload(raw_event)
            event_type = event.get("type")
            if event_type == "error":
                raise provider_event_error(event.get("error"), client)
            if event_type == "message_start":
                message = event.get("message")
                if isinstance(message, dict) and isinstance(message.get("usage"), dict):
                    usage |= message["usage"]
            elif event_type == "message_delta":
                details = event.get("delta")
                if isinstance(details, dict) and isinstance(details.get("stop_reason"), str):
                    stop_reason = details["stop_reason"]
                delta = event.get("usage")
                if isinstance(delta, dict):
                    usage |= delta
                if stop_reason == "max_tokens":
                    break
            elif event_type == "content_block_start":
                block = event.get("content_block")
                index = event.get("index")
                if isinstance(block, dict) and block.get("type") == "text":
                    text = _required_string_field(block, "text")
                    if text:
                        text_parts.append(text)
                        yield encode_event("delta", {"delta": text})
                if isinstance(index, int) and isinstance(block, dict) and block.get("type") == "thinking":
                    reasoning_blocks[index] = _required_string_field(block, "thinking")
                    if reasoning_blocks[index]:
                        yield encode_event("reasoning", {"text": "\n".join(value for _, value in sorted(reasoning_blocks.items()) if value)})
                if isinstance(index, int) and isinstance(block, dict) and block.get("type") == "tool_use":
                    arguments = block.get("input", {})
                    if not isinstance(arguments, dict):
                        raise ModelProviderError("provider_response_invalid")
                    tool_calls[index] = {
                        "id": block.get("id"),
                        "name": block.get("name"),
                        "argsJson": (
                            ""
                            if not arguments
                            else json.dumps(arguments)
                        ),
                    }
            elif event_type == "content_block_delta":
                index = event.get("index")
                delta = event.get("delta")
                if not isinstance(delta, dict):
                    continue
                if delta.get("type") == "text_delta":
                    text = _required_string_field(delta, "text")
                    text_parts.append(text)
                    yield encode_event("delta", {"delta": text})
                elif delta.get("type") == "thinking_delta":
                    if not isinstance(index, int) or index not in reasoning_blocks:
                        raise ModelProviderError("provider_response_invalid")
                    reasoning_blocks[index] += _required_string_field(delta, "thinking")
                    yield encode_event("reasoning", {"text": "\n".join(value for _, value in sorted(reasoning_blocks.items()) if value)})
                elif delta.get("type") == "input_json_delta":
                    if not isinstance(index, int) or index not in tool_calls:
                        raise ModelProviderError("provider_response_invalid")
                    partial_json = _required_string_field(delta, "partial_json")
                    tool_calls[index]["argsJson"] += partial_json
            elif event_type == "message_stop":
                saw_stop = True
                break
    except asyncio.CancelledError:
        raise
    except Exception as error:
        mapped = provider_error(error, client=client)
        failure = mapped or error
        if isinstance(failure, ModelProviderError) and failure.usage is None:
            failure.usage = _observed_anthropic_usage(usage)
        if mapped is not None:
            raise mapped from error
        raise
    finally:
        await client.close()
    if stop_reason == "max_tokens":
        raise output_token_limit_error(
            [tool_calls[index] for index in sorted(tool_calls)],
            _observed_anthropic_usage(usage),
            partial_content="".join(text_parts),
        )
    if not saw_stop:
        raise ModelProviderError("provider_stream_interrupted")
    captured_usage = _observed_anthropic_usage(usage)
    _check_stop_reason(stop_reason, captured_usage)
    parsed_calls = []
    for index in sorted(tool_calls):
        call = tool_calls[index]
        if not isinstance(call["id"], str) or not call["id"] or not isinstance(call["name"], str) or not call["name"]:
            raise ModelProviderError("provider_response_invalid", usage=captured_usage)
        call["argsJson"] = call["argsJson"] or "{}"
        try:
            arguments = json.loads(call["argsJson"])
        except ValueError as error:
            raise ModelProviderError("provider_response_invalid", usage=captured_usage) from error
        if not isinstance(arguments, dict):
            raise ModelProviderError("provider_response_invalid", usage=captured_usage)
        parsed_calls.append(call)
    text = "".join(text_parts)
    _check_final_answer(stop_reason, text, parsed_calls, captured_usage)
    result_holder["result"] = {
        "text": text,
        "reasoningContent": "\n".join(reasoning_blocks[index] for index in sorted(reasoning_blocks) if reasoning_blocks[index]) or None,
        "toolCalls": parsed_calls,
        "usage": anthropic_usage(usage),
    }


def parse_anthropic_message(payload: dict) -> dict:
    stop_reason = payload.get("stop_reason")
    usage = _observed_anthropic_usage(payload.get("usage"))
    if stop_reason == "max_tokens":
        blocks = payload.get("content")
        blocks = [block for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []
        raise output_token_limit_error(
            [
                {"id": block.get("id"), "name": block.get("name"), "argsJson": json.dumps(block.get("input"))}
                for block in blocks
                if block.get("type") == "tool_use"
            ],
            usage,
            partial_content="".join(
                block["text"] for block in blocks
                if block.get("type") == "text" and isinstance(block.get("text"), str)
            ),
        )
    _check_stop_reason(stop_reason, usage)
    text_parts = []
    reasoning_parts = []
    tool_calls = []
    for block in payload.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text_parts.append(_required_string_field(block, "text", usage))
        elif block.get("type") == "thinking":
            text = _required_string_field(block, "thinking", usage)
            if text:
                reasoning_parts.append(text)
        elif block.get("type") == "tool_use":
            call_id = block.get("id")
            name = block.get("name")
            arguments = block.get("input")
            if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name or not isinstance(arguments, dict):
                raise ModelProviderError("provider_response_invalid", usage=usage)
            tool_calls.append({"id": call_id, "name": name, "argsJson": json.dumps(arguments)})
    text = "".join(text_parts)
    _check_final_answer(stop_reason, text, tool_calls, usage)
    return {
        "text": text,
        "reasoningContent": "\n".join(reasoning_parts) or None,
        "toolCalls": tool_calls,
        "usage": anthropic_usage(payload.get("usage")),
    }


def _check_stop_reason(stop_reason, usage):
    if stop_reason in ("end_turn", "stop_sequence", "tool_use"):
        return
    if stop_reason == "model_context_window_exceeded":
        reason = "context_length_exceeded"
    elif stop_reason in ("pause_turn", "refusal"):
        reason = "incomplete_response"
    else:
        reason = "provider_response_invalid"
    raise ModelProviderError(reason, usage=usage)


def _check_final_answer(stop_reason, text, tool_calls, usage):
    if stop_reason == "tool_use" and not tool_calls:
        raise ModelProviderError("provider_response_invalid", usage=usage)
    if not tool_calls and not text.strip():
        raise ModelProviderError("empty_final_response", usage=usage)


def _required_string_field(block, name, usage=None):
    value = block.get(name)
    if not isinstance(value, str):
        raise ModelProviderError("provider_response_invalid", usage=usage)
    return value


def _observed_anthropic_usage(raw_usage):
    usage = observed_usage(anthropic_usage, raw_usage)
    if usage is not None or not isinstance(raw_usage, dict):
        return usage

    def count(field):
        value = raw_usage.get(field)
        return value if type(value) is int and value >= 0 else None

    raw_input = count("input_tokens")
    output = count("output_tokens")
    cache_hit = count("cache_read_input_tokens")
    cache_write = count("cache_creation_input_tokens")
    cache_miss = raw_input + (cache_write or 0) if raw_input is not None else None
    prompt = cache_miss + (cache_hit or 0) if cache_miss is not None else None
    if prompt is None and output is None and cache_hit is None:
        return None
    return {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": prompt + output if prompt is not None and output is not None else None,
        "prompt_cache_hit_tokens": cache_hit,
        "prompt_cache_miss_tokens": cache_miss,
    }


def anthropic_usage(raw_usage) -> dict:
    if not isinstance(raw_usage, dict):
        raise ModelProviderError("provider_usage_invalid")
    input_tokens = raw_usage.get("input_tokens")
    output_tokens = raw_usage.get("output_tokens")
    cache_read = raw_usage.get("cache_read_input_tokens", 0)
    cache_write = raw_usage.get("cache_creation_input_tokens", 0)
    if any(not isinstance(value, int) or value < 0 for value in (input_tokens, output_tokens, cache_read, cache_write)):
        raise ModelProviderError("provider_usage_invalid")
    prompt_tokens = input_tokens + cache_read + cache_write
    return validated_usage(
        {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": prompt_tokens + output_tokens,
            "prompt_cache_hit_tokens": cache_read,
            "prompt_cache_miss_tokens": input_tokens + cache_write,
        }
    )
