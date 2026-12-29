from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from . import model_adapter
from .model_usage import model_attempt, record_usage
from .models import AgentRun, ModelConfig, ModelRunLog, Session, Workspace, WorkspaceMembership


class ModelUsageTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        user = get_user_model().objects.create_user(username="model-usage")
        workspace = Workspace.objects.create(name="Model usage", createdBy=user)
        self.member = WorkspaceMembership.objects.create(workspace=workspace, user=user)
        self.run = AgentRun.objects.create(
            workspace=workspace, session=Session.objects.create(workspace=workspace, owner=user),
            user=user, modelConfig=ModelConfig.objects.create(), prompt="fixture",
        )
        self.attempt = model_attempt(self.run)

    def test_lost_write_acknowledgement_does_not_turn_a_success_into_a_second_failure(self):
        persist = model_adapter._record_model_log

        def lose_ack(*args, **kwargs):
            persist(*args, **kwargs)
            raise ConnectionError("acknowledgement lost")

        response = {"text": "done", "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 12}}
        with (
            patch.object(model_adapter, "call_model", return_value=response) as provider,
            patch.object(model_adapter, "_record_model_log", side_effect=lose_ack) as writer,
        ):
            with self.assertRaises(ConnectionError):
                model_adapter.run_model(self.run.pk, self.run.modelConfig_id, {})
        provider.assert_called_once()
        writer.assert_called_once()
        log = ModelRunLog.objects.get()
        self.assertEqual((log.status, log.promptTokens, log.completionTokens, log.totalTokens), ("success", 8, 2, 12))
        self.assertEqual((log.workspaceId, log.userId), (self.run.workspace_id, self.run.user_id))

    def test_receipt_failure_preserves_original_provider_error(self):
        failure = model_adapter.ModelProviderError("provider_timeout", usage={"prompt_tokens": 8})
        with (
            patch.object(model_adapter, "call_model", side_effect=failure),
            patch.object(model_adapter, "_record_model_log", side_effect=ConnectionError),
            self.assertLogs(model_adapter.logger, level="ERROR") as errors,
        ):
            with self.assertRaises(model_adapter.ModelProviderError) as caught:
                model_adapter.run_model(self.run.pk, self.run.modelConfig_id, {})
        self.assertIs(caught.exception, failure)
        self.assertEqual(errors.records[-1].transitionReason, "model_failure_log_unavailable")
        self.assertFalse(ModelRunLog.objects.exists())

    def test_receipt_preserves_independent_counters_and_original_owner_after_revocation(self):
        now = timezone.now()
        WorkspaceMembership.objects.filter(pk=self.member.pk).update(suspended_at=now, revoked_at=now)
        self.assertFalse(WorkspaceMembership.objects.filter(pk=self.member.pk).exists())
        record_usage(self.attempt, status="success", usage={
            "prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 12,
            "prompt_cache_hit_tokens": 3, "prompt_cache_miss_tokens": 5,
            "cache_creation_input_tokens": 2**32, "reasoning_tokens": 1,
        })
        log = ModelRunLog.objects.get()
        self.assertEqual(
            (log.pk, log.workspaceId, log.userId, log.agentRunId, log.modelConfig_id, log.admittedAt),
            (self.attempt.id, self.run.workspace_id, self.run.user_id, self.run.pk,
             self.run.modelConfig_id, self.attempt.admitted_at),
        )
        self.assertEqual(
            (log.promptTokens, log.completionTokens, log.totalTokens, log.promptCacheHitTokens,
             log.promptCacheMissTokens, log.cacheCreationInputTokens, log.reasoningTokens),
            (8, 2, 12, 3, 5, 2**32, 1),
        )

    def test_attempts_distinguish_missing_zero_and_billable_failures(self):
        for status, reason, usage, expected in (
            ("success", "", None, (None, None)),
            ("success", "", {"total_tokens": 0}, (None, 0)),
            ("error", "provider_timeout", {"prompt_tokens": 2**63 - 1}, (2**63 - 1, None)),
            ("error", "provider_stream_cancelled", {"prompt_tokens": 40, "total_tokens": 42}, (40, 42)),
        ):
            with self.subTest(status=status, usage=usage):
                attempt = model_attempt(self.run)
                record_usage(attempt, status=status, error=reason, usage=usage)
                log = ModelRunLog.objects.get(pk=attempt.id)
                self.assertEqual((log.status, log.error), (status, reason))
                self.assertEqual((log.promptTokens, log.totalTokens), expected)
        self.assertEqual(ModelRunLog.objects.count(), 4)

    def test_rejects_wrong_model_unknown_run_and_deleted_session(self):
        wrong_model = ModelConfig.objects.create()
        with patch.object(model_adapter, "call_model") as provider:
            for run_id, config in [(self.run.pk, wrong_model.pk), ("missing", self.run.modelConfig_id)]:
                with self.subTest(run_id=run_id), self.assertRaisesRegex(
                    model_adapter.ModelProviderError, "model_dispatch_authority_denied",
                ):
                    model_adapter.run_model(run_id, config, {})
            Session.objects.filter(pk=self.run.session_id).update(status="deleted", deletedAt=timezone.now())
            with self.assertRaisesRegex(model_adapter.ModelProviderError, "model_dispatch_authority_denied"):
                model_adapter.run_model(self.run.pk, self.run.modelConfig_id, {})
            provider.assert_not_called()
        self.assertFalse(ModelRunLog.objects.exists())

    def test_invalid_counter_or_raw_error_does_not_create_a_receipt(self):
        bad_counts = [{"prompt_tokens": value} for value in (-1, True, 1.5, "2", 2**63)]
        for usage in [{"tokens": 1}, [], *bad_counts]:
            with self.subTest(usage=usage), self.assertRaisesRegex(ValueError, "model_usage_invalid"):
                record_usage(self.attempt, status="success", usage=usage)
        with self.assertRaisesRegex(ValueError, "model_receipt_invalid"):
            record_usage(self.attempt, status="error", error="raw provider text")
        self.assertFalse(ModelRunLog.objects.exists())

    def test_replay_rejects_identity_and_outcome_changes(self):
        record_usage(self.attempt, status="error", error="provider_timeout")
        for changed in (
            {"workspace_id": "other"}, {"user_id": self.run.user_id + 1},
            {"agent_run_id": "other"}, {"model_config_id": ModelConfig.objects.create().pk},
            {"admitted_at": self.attempt.admitted_at + timedelta(seconds=1)},
        ):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
                record_usage(replace(self.attempt, **changed), status="error", error="provider_timeout")
        with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
            record_usage(self.attempt, status="success")
        with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
            record_usage(self.attempt, status="error", error="provider_unavailable")
        self.assertEqual(ModelRunLog.objects.get().error, "provider_timeout")
        ModelRunLog.objects.filter(pk=self.attempt.id).update(error="")
        record_usage(self.attempt, status="error", error="provider_timeout")
        self.assertEqual(ModelRunLog.objects.get().error, "")

    def test_total_can_arrive_late_without_changing_any_reported_value(self):
        partial = {"prompt_tokens": 8, "completion_tokens": 2, "reasoning_tokens": 0}
        complete = partial | {"total_tokens": 12, "prompt_cache_hit_tokens": 3}
        with transaction.atomic():
            record_usage(self.attempt, status="success", usage=partial)
            for conflicting in (
                {"total_tokens": 12}, complete | {"completion_tokens": 4}, partial | {"prompt_cache_hit_tokens": 3},
            ):
                with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
                    record_usage(self.attempt, status="success", usage=conflicting)
            self.assertIsNone(ModelRunLog.objects.get().totalTokens)
            record_usage(self.attempt, status="success", usage=complete)
            record_usage(self.attempt, status="success", usage=complete)
            with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
                record_usage(self.attempt, status="success", usage=complete | {"total_tokens": 13})
        log = ModelRunLog.objects.get()
        self.assertEqual(
            (log.promptTokens, log.completionTokens, log.reasoningTokens, log.totalTokens, log.promptCacheHitTokens),
            (8, 2, 0, 12, 3),
        )

    def test_concurrent_delivery_persists_one_receipt(self):
        barrier = Barrier(4)

        def deliver():
            try:
                connection.ensure_connection()
                barrier.wait(timeout=10)
                return record_usage(self.attempt, status="success", usage={"total_tokens": 8192}).pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=4) as pool:
            deliveries = [pool.submit(deliver) for _ in range(4)]
            self.assertEqual([delivery.result() for delivery in deliveries], [self.attempt.id] * 4)
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 8192)
