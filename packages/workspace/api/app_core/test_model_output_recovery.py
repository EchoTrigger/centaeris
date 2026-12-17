"""Hosted output truncation must reach Core without executing partial calls."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from django.test import SimpleTestCase

from .http import internal_model
from .http.internal_model import _model_stream_response
from .model_adapter import encode_model_stream_event
from .model_adapter import anthropic_messages, openai_completions, openai_responses
from .model_adapter.common import ModelProviderError


class ModelOutputRecoveryTests(SimpleTestCase):
    usage = {"prompt_tokens": 10, "completion_tokens": 64000, "total_tokens": 64010}

    def test_sync_output_limit_keeps_rejected_tool_identity_without_parsing_partial_json(self):
        args = '{"command":"private unfinished'
        for finish in ("length", "max_tokens"):
            with self.subTest(finish=finish):
                with self.assertRaises(ModelProviderError) as raised:
                    openai_completions.parse_open_ai_completions_response({
                        "choices": [{"finish_reason": finish, "message": {
                            "content": "\n部分  \n", "tool_calls": [{"id": "original-call", "function": {
                                "name": "bash", "arguments": args,
                            }}],
                        }}], "usage": self.usage,
                    })
                self.assertEqual(raised.exception.reasonType, "incomplete_output_token_limit")
                self.assertEqual(raised.exception.partialContent, "\n部分  \n")
                self.assertEqual(raised.exception.usage["completion_tokens"], 64000)
                self.assertEqual(raised.exception.truncatedToolCalls, [{
                    "callId": "original-call", "toolName": "bash", "argsBytes": len(args.encode()),
                    "argsSha256": "sha256:" + hashlib.sha256(args.encode()).hexdigest(),
                }])

    async def stream(self, frames):
        async def source():
            for frame in frames:
                yield frame

        client = Mock()
        client.chat.completions.create = AsyncMock(return_value=source())
        client.close = AsyncMock()
        holder = {}
        with (
            patch.object(openai_completions, "async_open_ai_completions_client", new=AsyncMock(return_value=client)),
            patch.object(openai_completions, "build_open_ai_completions_request", return_value={}),
        ):
            chunks = [part async for part in _model_stream_response(openai_completions.stream_open_ai_completions(
                Mock(provider=Mock(template_id="openai")), {}, holder, encode_model_stream_event,
            ))]
        client.close.assert_awaited_once()
        return [json.loads(part.decode().split("data: ", 1)[1]) for part in chunks], holder

    async def test_stream_output_limit_preserves_visible_prefix_and_safe_rejected_call_metadata(self):
        args = '{"command":"private unfinished'
        frames, holder = await self.stream([
            {"choices": [{"delta": {"content": "\n部分  \n", "tool_calls": [{
                "index": 0, "id": "original-call", "function": {"name": "bash", "arguments": args},
            }]}}]},
            {"choices": [{"delta": {}, "finish_reason": "length"}]},
            {"choices": [], "usage": self.usage},
        ])
        self.assertEqual(frames[0]["delta"], "\n部分  \n")
        self.assertEqual(frames[-1]["reasonType"], "incomplete_output_token_limit")
        self.assertEqual(frames[-1]["truncatedToolCalls"][0]["callId"], "original-call")
        self.assertEqual(frames[-1]["usage"], {
            "inputTokens": 10, "outputTokens": 64000, "totalTokens": 64010,
            "promptCacheHitTokens": None, "promptCacheMissTokens": None,
        })
        self.assertNotIn("private unfinished", json.dumps(frames))
        self.assertNotIn("result", holder)

    async def test_reasoning_only_length_is_output_limit_even_without_visible_body(self):
        frames, holder = await self.stream([
            {"choices": [{"delta": {"reasoning_content": "thinking"}}]},
            {"choices": [{"delta": {}, "finish_reason": "max_tokens"}], "usage": self.usage},
        ])
        self.assertEqual(frames[-1]["reasonType"], "incomplete_output_token_limit")
        self.assertEqual(frames[-1]["truncatedToolCalls"], [])
        self.assertNotIn("result", holder)

    def test_empty_stop_preserves_usage_and_has_its_own_reason(self):
        with self.assertRaises(ModelProviderError) as raised:
            openai_completions.parse_open_ai_completions_response({
                "choices": [{"finish_reason": "stop", "message": {"content": "", "reasoning_content": "thinking"}}],
                "usage": self.usage,
            })
        self.assertEqual(raised.exception.reasonType, "empty_final_response")
        self.assertEqual(raised.exception.usage["total_tokens"], 64010)

    async def test_unknown_finish_and_eof_are_distinct_and_keep_observed_usage(self):
        for finish, expected in [
            ("unknown_finish_tag", "provider_response_invalid"),
            (None, "provider_stream_interrupted"),
        ]:
            frames, holder = await self.stream([
                {"choices": [{"delta": {"content": "draft"}}]},
                {"choices": [{"delta": {}, "finish_reason": finish}], "usage": self.usage},
            ])
            self.assertEqual(frames[-1]["reasonType"], expected)
            self.assertEqual(frames[-1]["usage"]["outputTokens"], 64000)
            self.assertNotIn("result", holder)

    async def test_structured_context_overflow_survives_the_provider_stream_and_proxy(self):
        frames, holder = await self.stream([{
            "error": {"code": "context_length_exceeded", "message": "Input exceeds the context window.",
                      "debug": "provider private body"},
        }])
        self.assertEqual(frames[-1]["reasonType"], "context_length_exceeded")
        self.assertEqual(frames[-1]["providerMessage"], "Input exceeds the context window.")
        self.assertNotIn("provider private body", json.dumps(frames))
        self.assertNotIn("result", holder)

    async def test_stream_empty_stop_is_not_success(self):
        frames, holder = await self.stream([
            {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": self.usage},
        ])
        self.assertEqual(frames[-1]["reasonType"], "empty_final_response")
        self.assertNotIn("result", holder)

    def test_exact_token_usage_with_normal_finish_is_not_inferred_as_truncation(self):
        result = openai_completions.parse_open_ai_completions_response({
            "choices": [{"finish_reason": "stop", "message": {"content": "complete"}}], "usage": self.usage,
        })
        self.assertEqual(result["text"], "complete")

    async def test_nonstream_http_failure_carries_the_same_output_limit_identity(self):
        error = ModelProviderError(
            "incomplete_output_token_limit", truncated_tool_calls=[], partial_content="\n部分  \n",
        )
        request = SimpleNamespace(read=lambda limit: b'{"agentRunId":"run"}', headers={})
        with (
            patch.object(internal_model, "_validate_model_run", new=AsyncMock(return_value="model")),
            patch.object(internal_model, "run_model", side_effect=error),
        ):
            response = await internal_model.model_runs(request)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(json.loads(response.content), {
            "error": "model_run_failed", "reasonType": "incomplete_output_token_limit",
            "httpStatus": None, "truncatedToolCalls": [], "partialContent": "\n部分  \n",
        })

    def test_truncation_with_missing_identity_retains_digest_and_never_becomes_a_tool_call(self):
        with self.assertRaises(ModelProviderError) as raised:
            openai_completions.parse_open_ai_completions_response({
                "choices": [{"finish_reason": "length", "message": {"tool_calls": [{
                    "function": {"arguments": "partial"},
                }]}}], "usage": self.usage,
            })
        self.assertEqual(raised.exception.truncatedToolCalls[0]["callId"], None)
        self.assertEqual(raised.exception.truncatedToolCalls[0]["toolName"], None)
        self.assertEqual(raised.exception.truncatedToolCalls[0]["argsBytes"], 7)


class AnthropicTerminalTests(SimpleTestCase):
    async def test_terminal_codes_and_usage_in_both_modes(self):
        for finish, text, reason in [
            ("end_turn", "", "empty_final_response"),
            ("unknown_stop_reason", "", "provider_response_invalid"),
            ("tool_use", "", "provider_response_invalid"),
            ("pause_turn", "draft", "incomplete_response"),
            ("refusal", "", "incomplete_response"),
            ("model_context_window_exceeded", "draft", "context_length_exceeded"),
            ("max_tokens", "\n部分  \n", "incomplete_output_token_limit"),
            ("stop_sequence", "answer", None),
        ]:
            with self.subTest(finish=finish):
                block = {"type": "text", "text": text}
                usage = {"input_tokens": 11, "output_tokens": 7}
                body = {"stop_reason": finish, "content": [block], "usage": usage}
                if reason:
                    with self.assertRaises(ModelProviderError) as raised:
                        anthropic_messages.parse_anthropic_message(body)
                    self.assertEqual(raised.exception.reasonType, reason)
                    self.assertEqual(raised.exception.usage["completion_tokens"], 7)
                    if finish == "max_tokens":
                        self.assertEqual(raised.exception.partialContent, text)
                else:
                    self.assertEqual(anthropic_messages.parse_anthropic_message(body)["text"], "answer")

                async def stream():
                    yield {"type": "message_start", "message": {"usage": usage}}
                    yield {"type": "content_block_start", "index": 0, "content_block": block}
                    yield {"type": "message_delta", "delta": {"stop_reason": finish}}
                    yield {"type": "message_stop"}

                client = Mock()
                client.messages.create = AsyncMock(return_value=stream())
                client.close = AsyncMock()
                holder = {}
                with (
                    patch.object(anthropic_messages, "async_anthropic_messages_client", new=AsyncMock(return_value=client)),
                    patch.object(anthropic_messages, "build_anthropic_messages_request", return_value={}),
                ):
                    wire = _model_stream_response(anthropic_messages.stream_anthropic_messages(
                        Mock(), {}, holder, encode_model_stream_event,
                    ))
                    frames = [json.loads(part.decode().split("data: ", 1)[1]) async for part in wire]
                if reason:
                    self.assertEqual(frames[-1]["reasonType"], reason)
                    self.assertEqual(frames[-1]["usage"]["outputTokens"], 7)
                    if finish == "max_tokens":
                        self.assertEqual("".join(frame.get("delta", "") for frame in frames), text)
                    self.assertNotIn("result", holder)
                else:
                    self.assertEqual(frames[-1]["delta"], "answer")
                    self.assertEqual(holder["result"]["text"], "answer")


    async def collect_frames(self, events):
        client = Mock()
        client.messages.create = AsyncMock(return_value=events)
        client.close = AsyncMock()
        holder = {}
        with (
            patch.object(anthropic_messages, "async_anthropic_messages_client", new=AsyncMock(return_value=client)),
            patch.object(anthropic_messages, "build_anthropic_messages_request", return_value={}),
        ):
            wire = _model_stream_response(anthropic_messages.stream_anthropic_messages(
                Mock(), {}, holder, encode_model_stream_event,
            ))
            frames = [json.loads(part.decode().split("data: ", 1)[1]) async for part in wire]
        client.messages.create.assert_awaited_once()
        return frames, holder

    async def test_cap_before_message_stop_preserves_prefix_usage_and_never_needs_the_tail(self):
        for disconnect in (False, True):
            async def stream():
                yield {"type": "message_start", "message": {"usage": {"input_tokens": 51, "output_tokens": 0}}}
                yield {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "\npartial  \n"}}
                yield {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "unfinished", "name": "read", "input": {}}}
                yield {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{"}}
                yield {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 9}}
                if disconnect:
                    raise httpx.RemoteProtocolError("connection closed before message_stop")

            frames, holder = await self.collect_frames(stream())
            self.assertEqual(frames[0]["delta"], "\npartial  \n")
            self.assertEqual(frames[-1]["reasonType"], "incomplete_output_token_limit")
            self.assertEqual(frames[-1]["usage"]["outputTokens"], 9)
            self.assertEqual(frames[-1]["truncatedToolCalls"][0]["callId"], "unfinished")
            self.assertNotIn("result", holder)

    async def test_malformed_text_and_argument_types_preserve_usage(self):
        usage = {"input_tokens": 11, "output_tokens": 7}
        for block, delta in [
            ({"type": "text", "text": 17}, {"type": "text_delta", "text": 17}),
            ({"type": "tool_use", "id": "tool", "name": "read", "input": 17},
             {"type": "input_json_delta", "partial_json": 17}),
        ]:
            with self.assertRaises(ModelProviderError) as raised:
                anthropic_messages.parse_anthropic_message({
                    "stop_reason": "end_turn", "content": [block], "usage": usage,
                })
            self.assertEqual(raised.exception.reasonType, "provider_response_invalid")
            self.assertEqual(raised.exception.usage["completion_tokens"], 7)

            async def stream():
                yield {"type": "message_start", "message": {"usage": {"input_tokens": 11}}}
                yield {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "tool", "name": "read", "input": {}}}
                yield {"type": "content_block_delta", "index": 0, "delta": delta}
                yield {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
                yield {"type": "message_stop"}

            frames, holder = await self.collect_frames(stream())
            self.assertEqual(frames[-1]["reasonType"], "provider_response_invalid")
            self.assertEqual(frames[-1]["usage"]["inputTokens"], 11)
            self.assertIsNone(frames[-1]["usage"]["outputTokens"])
            self.assertNotIn("result", holder)


class ResponsesOutputRecoveryTests(SimpleTestCase):
    async def stream(self, events):
        async def source():
            for event in events:
                yield event

        client = Mock()
        client.responses.create = AsyncMock(return_value=source())
        client.close = AsyncMock()
        holder = {}
        with (
            patch.object(openai_responses, "async_open_ai_responses_client", new=AsyncMock(return_value=client)),
            patch.object(openai_responses, "build_open_ai_responses_request", return_value={}),
        ):
            chunks = [part async for part in _model_stream_response(openai_responses.stream_open_ai_responses(
                Mock(), {}, holder, encode_model_stream_event,
            ))]
        client.close.assert_awaited_once()
        return [json.loads(part.decode().split("data: ", 1)[1]) for part in chunks], holder

    async def test_failed_response_preserves_usage_and_distinguishes_transient_errors(self):
        for code, reason in [
            ("server_error", "provider_server_error"),
            ("rate_limit_exceeded", "provider_rate_limited"),
            ({}, "provider_response_invalid"),
        ]:
            frames, holder = await self.stream([{"type": "response.failed", "response": {
                "status": "failed", "error": {"code": code, "message": "Service busy."},
                "usage": {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13},
            }}])
            self.assertEqual(frames[-1]["reasonType"], reason)
            self.assertEqual(frames[-1]["providerMessage"], "Service busy.")
            self.assertIsNone(frames[-1]["httpStatus"])
            self.assertEqual(frames[-1]["usage"]["outputTokens"], 3)
            self.assertNotIn("result", holder)

    async def test_output_limit_rejects_tool_calls_and_preserves_only_recovery_metadata(self):
        for args in ('{"command":"private"}', '{"command":"private unfinished'):
            with self.subTest(args=args):
                item = {"type": "function_call", "call_id": "original-call", "name": "bash", "arguments": args}
                response = {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output_text": "\n部分  \n",
                    "output": [item],
                    "usage": {"input_tokens": 10, "output_tokens": 40, "total_tokens": 50},
                }
                rejected = [{
                    "callId": "original-call", "toolName": "bash", "argsBytes": len(args.encode()),
                    "argsSha256": "sha256:" + hashlib.sha256(args.encode()).hexdigest(),
                }]
                with self.assertRaises(ModelProviderError) as raised:
                    openai_responses.parse_open_ai_responses_response(response)
                self.assertEqual(raised.exception.reasonType, "incomplete_output_token_limit")
                self.assertEqual(raised.exception.truncatedToolCalls, rejected)
                self.assertEqual(raised.exception.partialContent, "\n部分  \n")
                self.assertEqual(raised.exception.usage["completion_tokens"], 40)

                frames, holder = await self.stream([
                    {"type": "response.output_text.delta", "delta": "\n部分"},
                    {"type": "response.output_item.done", "item": item},
                    {"type": "response.incomplete", "response": {**response, "output": []}},
                ])
                self.assertEqual("".join(frame.get("delta", "") for frame in frames), "\n部分  \n")
                self.assertEqual(frames[-1]["reasonType"], "incomplete_output_token_limit")
                self.assertEqual(frames[-1]["truncatedToolCalls"], rejected)
                self.assertNotIn("private", json.dumps(frames))
                self.assertNotIn("result", holder)

    async def test_other_incomplete_response_is_a_terminal_failure(self):
        response = {
            "status": "incomplete", "incomplete_details": {"reason": "content_filter"},
            "output_text": "partial answer", "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
        }
        with self.assertRaises(ModelProviderError) as raised:
            openai_responses.parse_open_ai_responses_response(response)
        self.assertEqual(raised.exception.reasonType, "incomplete_response")
        self.assertEqual(raised.exception.usage["completion_tokens"], 20)
        frames, holder = await self.stream([{"type": "response.incomplete", "response": response}])
        self.assertEqual(frames[-1]["reasonType"], "incomplete_response")
        self.assertEqual(frames[-1]["usage"]["outputTokens"], 20)
        self.assertNotIn("truncatedToolCalls", frames[-1])
        self.assertNotIn("result", holder)
