"""Exercise Worker database boundaries with one real PostgreSQL pool slot."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
import secrets
from unittest.mock import patch

from django.conf import settings
from django.http import JsonResponse
from django.db import connection, connections, transaction
from django.db.backends.postgresql.base import DatabaseWrapper
from django.test import TransactionTestCase, override_settings

from . import model_background
from .chat_dispatch import ChatDispatch
from .management.commands.run_chat_worker import _db
from .model_adapter.common import ModelProviderError, model_database_operation
from .models import ModelConfig, ModelRunLog, ProviderCredential
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run


def database_probe(request):
    if not secrets.compare_digest(
        request.headers.get("X-Internal-Token", ""), settings.INTERNAL_API_TOKEN
    ):
        return JsonResponse({"error": "unauthorized"}, status=401)
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        value = cursor.fetchone()[0]
    # Let the real ASGI request_finished lifecycle return this request's lease.
    return JsonResponse({"value": value, "pid": os.getpid()})


@override_settings(WORKSPACE_EXECUTOR="worker")
class ModelDatabaseLeaseTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.run_record = self.submit()
        self.dispatch = ChatDispatch(claim_workspace_run(self.run_record.pk))
        connections.close_all()
        previous = DatabaseWrapper._connection_pools.pop("default", None)
        if previous is not None:
            previous.close()
        config = connections.settings["default"]
        options = deepcopy(config.get("OPTIONS", {}))
        config["OPTIONS"] = {
            **options, "pool": {"min_size": 0, "max_size": 1, "timeout": .3},
        }

        def restore_pool():
            connections.close_all()
            pool = DatabaseWrapper._connection_pools.pop("default", None)
            if pool is not None:
                pool.close()
            config["OPTIONS"] = options

        self.addCleanup(restore_pool)

    def assert_pool_available(self):
        def probe():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    return cursor.fetchone()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as other:
            self.assertEqual(other.submit(probe).result(timeout=5), (1,))
        self.assertEqual(DatabaseWrapper._connection_pools["default"].get_stats()["pool_available"], 1)

    def test_nonstream_provider_pause_returns_ordinary_database_lease(self):
        def diagnostic(operation, timeout, prepare):
            self.assertEqual(operation, "diagnostic")
            self.assertEqual(prepare()["apiKey"], "synthetic")
            self.assert_pool_available()
            return {"status": "ok"}

        with patch.object(model_background, "_call", side_effect=diagnostic) as send:
            self.assertEqual(model_background.diagnose(self.model), "ok")
        send.assert_called_once()

    def test_diagnostic_model_reload_cannot_acquire_a_revoked_provider(self):
        def diagnostic(operation, timeout, prepare):
            ProviderCredential.objects.filter(provider=self.model.provider).delete()
            prepare()
            self.fail("a revoked credential crossed the Worker boundary")

        with patch.object(model_background, "_call", side_effect=diagnostic):
            with self.assertRaisesRegex(ModelProviderError, "provider_secret_unavailable"):
                model_background.diagnose(self.model)

    def stream(self):
        request = _db(self.dispatch.start, True)
        self.assertNotIn("apiKey", request)
        self.assertEqual(_db(self.dispatch.reserve, "a" * 64), {"apiKey": "synthetic"})
        self.assert_pool_available()
        _db(self.dispatch.receive, {"op": "text", "text": "partial"})
        self.assert_pool_available()

    def test_stream_provider_pause_returns_ordinary_database_lease(self):
        self.stream()
        _db(self.dispatch.receive, {"op": "settle", "status": "success", "error": "",
                                   "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                                   "response": {"output": [
                                       {"type": "message", "role": "assistant",
                                        "content": [{"type": "output_text", "text": "partial"}]},
                                   ]}})
        self.assert_pool_available()
        log = ModelRunLog.objects.get()
        self.assertEqual((log.status, log.promptTokens, log.completionTokens, log.totalTokens), ("success", 1, 1, 2))

    def test_stream_cancellation_releases_connections_and_records_a_single_receipt(self):
        self.stream()
        _db(cancel_workspace_run, self.run_record)
        _db(self.dispatch.receive, {"op": "settle", "status": "cancelled", "error": "cancelled", "usage": None})
        with self.assertRaises(WorkspaceLeaseLost):
            _db(self.dispatch.receive, {"op": "text", "text": "late"})
        self.assert_pool_available()
        log = ModelRunLog.objects.get()
        self.assertEqual((log.status, log.error), ("cancelled", "cancelled"))

    def test_model_operation_preserves_caller_owned_transaction_and_rollback(self):
        original_name = ModelConfig.objects.get(pk=self.model.pk).displayName
        with transaction.atomic():
            name = model_database_operation(lambda: ModelConfig.objects.get(pk=self.model.pk).displayName)()
            self.assertEqual(name, original_name)
            ModelConfig.objects.filter(pk=self.model.pk).update(displayName="rolled-back-name")
            transaction.set_rollback(True)
        self.assertEqual(ModelConfig.objects.get(pk=self.model.pk).displayName, original_name)
