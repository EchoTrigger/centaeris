from unittest.mock import patch

import httpx
from anthropic import APIStatusError
from django.test import SimpleTestCase, override_settings

from .model_adapter import anthropic_messages


@override_settings(MODEL_PROVIDER_TIMEOUT_SECONDS=17)
class AnthropicRedirectTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"NO_PROXY": "*"}))
        self.enterContext(patch.object(
            anthropic_messages, "_client_arguments", return_value=("test-secret", "https://provider.invalid", {})
        ))
        self.requests = []
        self.transport = httpx.MockTransport(self.redirect)
        self.payload = {"model": "test", "max_tokens": 8, "messages": [{"role": "user", "content": "Hello"}]}

    def redirect(self, request):
        self.requests.append(request)
        if request.url.host != "provider.invalid":
            return httpx.Response(403)
        return httpx.Response(307, headers={"Location": "https://other.invalid/v1/messages"})

    def assert_redirect_blocked(self, error):
        self.assertEqual([request.url.host for request in self.requests], ["provider.invalid"])
        self.assertEqual(self.requests[0].headers["x-api-key"], "test-secret")
        self.assertEqual(self.requests[0].extensions["timeout"]["read"], 17)
        self.assertEqual(error.status_code, 307)

    def test_messages_do_not_follow_redirects(self):
        with patch.object(httpx.HTTPTransport, "handle_request", self.transport.handle_request):
            with anthropic_messages.anthropic_messages_client(None) as client:
                with self.assertRaises(APIStatusError) as caught:
                    client.messages.create(**self.payload)
        self.assert_redirect_blocked(caught.exception)

    async def test_streaming_messages_do_not_follow_redirects(self):
        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", self.transport.handle_async_request):
            async with await anthropic_messages.async_anthropic_messages_client(None) as client:
                with self.assertRaises(APIStatusError) as caught:
                    await client.messages.create(**self.payload, stream=True)
        self.assert_redirect_blocked(caught.exception)
