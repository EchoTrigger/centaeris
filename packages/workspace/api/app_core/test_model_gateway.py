"""Gateway calls need credentials, not an application-owned supplier quota."""
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from .credentials import encrypt_credential_secret
from .models import ModelConfig, ModelProvider, ProviderCredential
from . import model_background
from .model_adapter.common import ModelProviderError


def configure_gateway(test):
    test.admin = get_user_model().objects.create_superuser(
        username="gateway@example.com", password="password")
    test.provider = ModelProvider.objects.create(
        displayName="Gateway", api="openai-completions", apiBase="https://models.example.com/v1")
    ProviderCredential.objects.create(
        provider=test.provider, displayName="Test credential",
        encryptedSecret=encrypt_credential_secret("test-secret"),
        createdBy=test.admin, updatedBy=test.admin)
    test.model = ModelConfig.objects.create(
        displayName="test", provider=test.provider, modelName="test",
        resolvedApi=test.provider.api, resolvedApiBase=test.provider.apiBase)


class ModelGatewayTests(TestCase):
    setUp = configure_gateway

    def test_credential_without_quota_configuration_reaches_worker(self):
        def dispatch(operation, timeout, prepare):
            self.assertEqual(operation, "diagnostic")
            self.assertLessEqual(timeout, 12)
            self.assertEqual(prepare(), {
                "api": "openai-completions", "baseUrl": self.provider.apiBase,
                "apiKey": "test-secret", "model": "test", "headers": {},
                "maxOutputTokens": min(self.model.maxOutputTokens, 32),
            })
            return {"status": 200}

        with patch.object(model_background, "_call", side_effect=dispatch) as worker:
            self.assertEqual(model_background.diagnose(self.model), 200)
        worker.assert_called_once()

    def test_worker_failure_preserves_category_and_status_without_local_retry_or_cooldown(self):
        for status, reason in ((429, "provider_rate_limited"), (503, "provider_unavailable")):
            child = Mock()
            child.stdout.readline.side_effect = [
                (f'{{"status":{status},"error":"{reason}"}}\n').encode(), b'{"status":200}\n',
            ]
            with (
                self.subTest(status=status),
                patch.object(model_background, "_client", return_value=(child, False)),
                patch.object(model_background, "_idle"),
            ):
                with self.assertRaises(ModelProviderError) as caught:
                    model_background.diagnose(self.model)
                self.assertEqual((caught.exception.httpStatus, caught.exception.reasonType), (status, reason))
                child.stdin.write.assert_called_once()
                self.assertEqual(model_background.diagnose(self.model), 200)
                self.assertEqual(child.stdin.write.call_count, 2)

    def test_expired_request_cannot_start_provider(self):
        child = Mock()
        with (
            patch.object(model_background, "_client", return_value=(child, False)),
            patch.object(model_background, "monotonic", side_effect=[0, 0, 13]),
            self.assertRaisesRegex(ModelProviderError, "provider_timeout"),
        ):
            model_background.diagnose(self.model)
        child.stdin.write.assert_not_called()

    def test_disabled_provider_rechecked_after_worker_startup(self):
        def start():
            ModelProvider.objects.filter(pk=self.provider.pk).update(enabled=False)
            return child, False

        child = Mock()
        with patch.object(model_background, "_client", side_effect=start):
            with self.assertRaisesRegex(ModelProviderError, "provider_unavailable"):
                model_background.diagnose(self.model)
        child.stdin.write.assert_not_called()

    def test_malformed_worker_error_does_not_leak_payload_or_secret(self):
        child = Mock()
        child.stdout.readline.return_value = b'private upstream detail\n'
        with patch.object(model_background, "_client", return_value=(child, False)):
            with self.assertRaisesRegex(ModelProviderError, "^provider_unavailable$") as caught:
                model_background.diagnose(self.model)
        self.assertNotIn("test-secret", str(caught.exception))
        child.kill.assert_called_once()
