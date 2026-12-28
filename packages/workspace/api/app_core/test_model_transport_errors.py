"""Exercise failure facts through provider iteration and the hosted SSE boundary."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import anthropic
import httpx
import openai
from django.test import SimpleTestCase
from openai import APIStatusError

from .http import internal_model
from .http.internal_model import _model_stream_response
from .model_adapter import encode_model_stream_event
from .model_adapter import anthropic_messages, openai_completions, openai_responses
from .model_adapter.common import ModelProviderError, provider_error


class ModelTransportErrorTests(SimpleTestCase):
    async def test_only_provider_wording_survives_sdk_and_transport(self):
        response = httpx.Response(429, request=httpx.Request("POST", "https://synthetic.invalid"))
        message = "Monthly allocation exhausted.\n请明天再试。"
        for module in (openai_completions, openai_responses, anthropic_messages):
            sdk = anthropic if module is anthropic_messages else openai
            for body in ({"message": message}, {"error": {"message": message, "debug": "private"}}):
                error = sdk.APIStatusError("private", response=response, body=body)
                frames = await self.frames_after_partial_output(module, error)
                self.assertEqual(frames[-1]["providerMessage"], message)
                self.assertEqual(frames[-1]["httpStatus"], 429)
                self.assertNotIn("private", json.dumps(frames))
        failure = provider_error(error, client=Mock(api_key="test-key"))
        request = SimpleNamespace(read=lambda limit: b'{"agentRunId":"run"}', headers={})
        with (
            patch.object(internal_model, "_validate_model_run", new=AsyncMock(return_value="model")),
            patch.object(internal_model, "run_model", side_effect=failure),
        ):
            result = await internal_model.model_runs(request)
        self.assertEqual(result.status_code, 502)
        self.assertEqual(json.loads(result.content), {
            "error": "model_run_failed", "reasonType": "provider_rate_limited",
            "providerMessage": message, "httpStatus": 429,
        })
        self.assertEqual(str(failure), "provider_rate_limited")

    def test_openai_sdk_preserves_outer_usage_and_quota_on_rate_limit_errors(self):
        def handle(request):
            return httpx.Response(429, headers={"Retry-After": "3"}, json={
                "error": {"code": "rate_limit_exceeded", "message": "Busy."},
                "message": "private",
                **fields,
            })

        with openai.OpenAI(
            api_key="test-key", base_url="https://synthetic.invalid/v1", max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(handle), trust_env=False),
        ) as client:
            for fields, reason in (
                ({"usage": {"completion_tokens": 2}}, "provider_request_rejected"),
                ({"code": "insufficient_quota"}, "provider_request_rejected"),
                ({}, "provider_rate_limited"),
            ):
                with self.subTest(fields=fields):
                    with self.assertRaises(openai.RateLimitError) as caught:
                        client.chat.completions.create(model="test", messages=[])
                    failure = provider_error(caught.exception, client=client)
                    self.assertEqual((failure.reasonType, failure.httpStatus, failure.retryAfter), (reason, 429, "3"))
                    self.assertEqual(failure.providerMessage, "Busy.")
                    if "usage" in fields:
                        self.assertEqual(failure.usage["completion_tokens"], 2)
                        self.assertIsNone(failure.usage["total_tokens"])
                    else:
                        self.assertIsNone(failure.usage)

    def test_openai_sdk_keeps_nested_rejections_and_combines_sparse_counts(self):
        for body, expected in (
            ({"error": {"error": {"code": "insufficient_quota"}}}, None),
            ({"error": {"error": {"usage": {"completion_tokens": 2}}}}, (None, 2)),
            ({"usage": {"prompt_tokens": 3}, "error": {"usage": {"completion_tokens": 2}}}, (3, 2)),
        ):
            transport = httpx.MockTransport(lambda request, data=body: httpx.Response(429, json=data))
            with self.subTest(body=body), openai.OpenAI(
                api_key="test-key", base_url="https://synthetic.invalid/v1", max_retries=0,
                http_client=httpx.Client(transport=transport, trust_env=False),
            ) as client:
                with self.assertRaises(openai.RateLimitError) as caught:
                    client.chat.completions.create(model="test", messages=[])
                failure = provider_error(caught.exception, client=client)
                self.assertEqual(failure.reasonType, "provider_request_rejected")
                if expected is None:
                    self.assertIsNone(failure.usage)
                else:
                    self.assertEqual((failure.usage["prompt_tokens"], failure.usage["completion_tokens"]), expected)
                    self.assertIsNone(failure.usage["total_tokens"])

    def test_quota_or_usage_cannot_be_mistaken_for_retryable_rate_limiting(self):
        response = httpx.Response(429, headers={"Retry-After": "0"},
                                  request=httpx.Request("POST", "https://synthetic.invalid"))
        for sdk in (openai, anthropic):
            for body, reason in (
                ({"error": "busy", "usage": {"completion_tokens": 2}}, "provider_request_rejected"),
                ({"type": "busy"}, "provider_request_rejected"),
                ({"code": "insufficient_quota"}, "provider_request_rejected"),
                ({"error": {"type": "insufficient_quota"}}, "provider_request_rejected"),
                ({"error": {"code": "unknown"}}, "provider_request_rejected"),
                ({"code": "rate_limit_exceeded", "type": "insufficient_quota"}, "provider_request_rejected"),
                ({"code": "insufficient_quota", "error": {"type": "rate_limit_error"}}, "provider_request_rejected"),
                ({"usage": None, "error": {"usage": {"completion_tokens": 2}}}, "provider_request_rejected"),
                ({"error": {"code": "rate_limit_exceeded"}, "usage": {"completion_tokens": 2}},
                 "provider_request_rejected"),
                ({"type": "error", "error": {"type": "rate_limit_error"}}, "provider_rate_limited"),
            ):
                with self.subTest(sdk=sdk.__name__, body=body):
                    failure = provider_error(sdk.RateLimitError("failed", response=response, body=body))
                    self.assertEqual((failure.reasonType, failure.httpStatus), (reason, 429))
                    self.assertEqual(failure.retryAfter, "0")
                    if "usage" in body:
                        self.assertEqual(failure.usage["completion_tokens"], 2)
                        self.assertIsNone(failure.usage["prompt_tokens"])
                        self.assertIsNone(failure.usage["total_tokens"])

    def test_display_text_is_bounded_and_never_uses_http_body_or_credentials(self):
        response = httpx.Response(401, request=httpx.Request("POST", "https://synthetic.invalid"))
        def message(body):
            error = APIStatusError("private exception", response=response, body=body)
            return provider_error(error, client=Mock(api_key="opaque-key")).providerMessage
        for body in (None, "private", {"error": "private"}, {"message": 42}, {"message": "Authorization: Bearer test"},
                     {"message": "password=private"}, {"message": "prompt: private"}):
            self.assertIsNone(message(body))
        self.assertEqual(message({"message": "Invalid opaque-key, sk-1234567890."}), "Invalid [redacted], [redacted].")
        self.assertEqual(message({"message": "a" * 1025}), "a" * 1023 + "…")

    async def test_in_band_errors_do_not_claim_the_stream_http_status(self):
        request = httpx.Request("POST", "https://synthetic.invalid")
        for module, error in (
            (openai_completions, openai.APIError("private", request, body={"code": "rate_limit_exceeded", "message": "Busy."})),
            (anthropic_messages, anthropic.APIStatusError("private", response=httpx.Response(200, request=request),
                                                         body={"error": {"type": "rate_limit_error", "message": "Busy."}})),
        ):
            frames = await self.frames_after_partial_output(module, error)
            self.assertEqual(frames[-1], {"schema": "api.model.stream.v1", "type": "error",
                                          "reasonType": "provider_rate_limited", "httpStatus": None,
                                          "providerMessage": "Busy."})

    async def test_retry_after_reaches_runtime_without_private_provider_details(self):
        async def rejected():
            raise ModelProviderError("provider_rate_limited", 429, "5")
            yield
        frames = [json.loads(frame.decode().split("data: ", 1)[1])
                  async for frame in _model_stream_response(rejected())]
        self.assertEqual(frames, [{"schema": "api.model.stream.v1", "type": "error",
                                  "reasonType": "provider_rate_limited", "httpStatus": 429,
                                  "retryAfter": "5"}])

    def test_anthropic_sdk_timeout_and_connection_keep_transport_categories(self):
        request = httpx.Request("POST", "https://synthetic.invalid/messages")
        for error, reason in (
            (anthropic.APITimeoutError(request), "provider_timeout"),
            (anthropic.APIConnectionError(request=request), "provider_unreachable"),
        ):
            with self.subTest(error_type=type(error).__name__):
                mapped = provider_error(error)
                self.assertIsInstance(mapped, ModelProviderError)
                self.assertEqual(mapped.reasonType, reason)
                self.assertIsNone(mapped.httpStatus)

    def test_openai_forbidden_is_authentication_failure_and_preserves_status(self):
        response = httpx.Response(403, request=httpx.Request("POST", "https://synthetic.invalid"))
        mapped = provider_error(APIStatusError("private body", response=response, body=None))
        self.assertEqual(mapped.reasonType, "provider_authentication_failed")
        self.assertEqual(mapped.httpStatus, 403)

    def test_provider_status_and_retry_after_remain_available_to_the_caller(self):
        request = httpx.Request("POST", "https://synthetic.invalid")
        for status, reason in (
            (408, "provider_timeout"),
            (429, "provider_rate_limited"),
            (503, "provider_unavailable"),
        ):
            for sdk in (openai, anthropic):
                with self.subTest(status=status, sdk=sdk.__name__):
                    response = httpx.Response(status, headers={"Retry-After": "3"}, request=request)
                    mapped = provider_error(sdk.APIStatusError("private body", response=response, body=None))
                    self.assertEqual(mapped.reasonType, reason)
                    self.assertEqual(mapped.httpStatus, status)
                    self.assertEqual(mapped.retryAfter, "3")

    async def frames_after_partial_output(self, module, error):
        if module is openai_completions:
            frame = {"choices": [{"delta": {"content": "partial"}}]}
            create_path = "chat.completions.create"
            client_factory = "async_open_ai_completions_client"
            request_builder = "build_open_ai_completions_request"
            stream_function = module.stream_open_ai_completions
        elif module is openai_responses:
            frame = {"type": "response.output_text.delta", "delta": "partial"}
            create_path = "responses.create"
            client_factory = "async_open_ai_responses_client"
            request_builder = "build_open_ai_responses_request"
            stream_function = module.stream_open_ai_responses
        else:
            frame = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "partial"}}
            create_path = "messages.create"
            client_factory = "async_anthropic_messages_client"
            request_builder = "build_anthropic_messages_request"
            stream_function = module.stream_anthropic_messages

        async def provider_events():
            yield frame
            raise error

        client = Mock()
        owner = client
        parts = create_path.split(".")
        for part in parts[:-1]:
            owner = getattr(owner, part)
        setattr(owner, parts[-1], AsyncMock(return_value=provider_events()))
        client.close = AsyncMock()
        holder = {}
        with (
            patch.object(module, client_factory, new=AsyncMock(return_value=client)),
            patch.object(module, request_builder, return_value={}),
        ):
            model = Mock(modelName="synthetic", provider=Mock(template_id="openai"))
            frames = [frame async for frame in _model_stream_response(stream_function(model, {}, holder, encode_model_stream_event))]
        client.close.assert_awaited_once()
        self.assertNotIn("result", holder)
        return [json.loads(frame.decode().split("data: ", 1)[1]) for frame in frames]

    async def test_anthropic_sdk_transport_failure_after_partial_output_is_a_typed_terminal_frame(self):
        request = httpx.Request("POST", "https://synthetic.invalid/messages")
        for error, reason in (
            (anthropic.APITimeoutError(request), "provider_timeout"),
            (anthropic.APIConnectionError(request=request), "provider_unreachable"),
        ):
            with self.subTest(error_type=type(error).__name__):
                frames = await self.frames_after_partial_output(anthropic_messages, error)
                self.assertEqual(frames, [
                    {"schema": "api.model.stream.v1", "type": "delta", "delta": "partial"},
                    {"schema": "api.model.stream.v1", "type": "error", "reasonType": reason, "httpStatus": None},
                ])

    async def test_all_adapters_preserve_raw_transport_and_http_failure_facts_after_partial_output(self):
        response = httpx.Response(403, request=httpx.Request("POST", "https://synthetic.invalid"))
        for module in (openai_completions, openai_responses, anthropic_messages):
            status_error = anthropic.APIStatusError if module is anthropic_messages else APIStatusError
            for error, reason, status in (
                (httpx.ReadTimeout("private endpoint"), "provider_timeout", None),
                (httpx.ReadError("private endpoint"), "provider_unreachable", None),
                (httpx.RemoteProtocolError("private response"), "provider_stream_interrupted", None),
                (status_error("private body", response=response, body=None), "provider_authentication_failed", 403),
            ):
                with self.subTest(adapter=module.__name__, error_type=type(error).__name__):
                    frames = await self.frames_after_partial_output(module, error)
                    self.assertEqual(len(frames), 2)
                    self.assertEqual(frames[0]["delta"], "partial")
                    self.assertEqual(frames[1], {
                        "schema": "api.model.stream.v1", "type": "error", "reasonType": reason, "httpStatus": status,
                    })
                    self.assertNotIn("private", json.dumps(frames))
