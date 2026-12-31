"""Check final quota admission and receipts on independent PostgreSQL connections."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from queue import Queue
from threading import Barrier
import time

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models.functions import Now
from django.test import TransactionTestCase
from django.utils import timezone

from .credentials import encrypt_credential_secret
from .model_quota_dispatch import reserve_model_attempt, settle_model_attempt
from .model_usage import model_attempt, record_usage
from .models import (
    AgentRun, ModelConfig, ModelProvider, ModelQuota, ModelRunLog, ProviderCredential,
    Session, Workspace, WorkspaceGroup, WorkspaceMembership, WorkspaceModelAccess,
)


def create_model(workspace):
    provider = ModelProvider.objects.create(
        workspace=workspace, displayName="Models", api="openai-responses", apiBase="https://models.example.invalid/v1",
    )
    ProviderCredential.objects.create(
        provider=provider, displayName="Fixture", encryptedSecret=encrypt_credential_secret("synthetic"),
        createdBy=workspace.createdBy, updatedBy=workspace.createdBy,
    )
    return ModelConfig.objects.create(provider=provider, modelName="fixture")


def create_run(model, user):
    workspace = model.provider.workspace
    return AgentRun.objects.create(
        workspace=workspace, user=user, session=Session.objects.create(workspace=workspace, owner=user),
        modelConfig=model, prompt="fixture", status="running",
    )


def reserve(attempt, *, fingerprint="a" * 64, estimate=150_000):
    return reserve_model_attempt(attempt, request_fingerprint=fingerprint, estimated_tokens=estimate)


def race(attempts):
    start = Barrier(len(attempts))

    def submit(attempt):
        try:
            connection.ensure_connection()
            start.wait(timeout=30)
            try:
                return reserve(attempt).id
            except ValueError as error:
                if str(error) not in {"model_quota_exhausted", "model_dispatch_duplicate"}:
                    raise
                return str(error)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=len(attempts)) as pool:
        return list(pool.map(submit, attempts))


class ModelQuotaDispatchTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        alice = get_user_model().objects.create_user(username="alice")
        bob = get_user_model().objects.create_user(username="bob")
        self.workspace = Workspace.objects.create(name="Lab", createdBy=alice)
        self.member = WorkspaceMembership.objects.create(workspace=self.workspace, user=alice)
        self.team = WorkspaceGroup.objects.create(workspace=self.workspace, name="Research", createdBy=alice)
        self.team.members.add(self.member, WorkspaceMembership.objects.create(workspace=self.workspace, user=bob))
        self.model = create_model(self.workspace)
        self.first = create_run(self.model, alice)
        self.second = create_run(self.model, bob)
        self.shared = ModelQuota.objects.create(
            workspace=self.workspace, scope="shared", group=self.team, limit=1_000_000,
            windowKind="rolling", durationSeconds=18_000,
        )

    def test_messages_shared_budget_holds_in_flight_then_counts_each_component_once(self):
        attempts = [reserve(model_attempt(self.first), estimate=200_000) for _ in range(5)]
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            reserve(model_attempt(self.second))
        usage = {"prompt_tokens": 7220, "completion_tokens": 560, "prompt_cache_hit_tokens": 4096,
                 "cache_creation_input_tokens": 1024, "prompt_cache_miss_tokens": 3124, "reasoning_tokens": 41}
        for attempt in attempts:
            for _ in range(2):
                row = settle_model_attempt(attempt, status="success", usage=usage, api="anthropic-messages")
                self.assertEqual((row.estimatedTokens, row.totalTokens), (7780, None))
        reserve(model_attempt(self.second), estimate=1_000_000 - 38_900)
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            reserve(model_attempt(self.second))
        late = settle_model_attempt(attempts[0], status="success", usage=usage | {"total_tokens": 0})
        self.assertEqual(late.totalTokens, 0)
        reserve(model_attempt(self.second))
        with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
            settle_model_attempt(attempts[0], status="success", usage=usage | {"total_tokens": 12})

    def test_only_complete_successful_messages_components_change_the_hold(self):
        pair = {"prompt_tokens": 8, "completion_tokens": 2}
        for api, status, usage, balance in [
            ("anthropic-messages", "success", pair, 10),
            ("anthropic-messages", "success", pair | {"total_tokens": 12}, 100),
            ("anthropic-messages", "success", {"prompt_tokens": 0, "completion_tokens": 0}, 0),
            ("anthropic-messages", "success", pair | {"completion_tokens": 200}, 208),
            ("anthropic-messages", "success", {"prompt_tokens": 8}, 100),
            ("anthropic-messages", "success", {"completion_tokens": 2}, 100),
            ("anthropic-messages", "success", pair | {"prompt_cache_hit_tokens": 9}, 100),
            ("anthropic-messages", "success", pair | {"prompt_tokens": 2**63 - 1}, 100),
            ("anthropic-messages", "error", pair, 100),
            ("anthropic-messages", "cancelled", pair, 100),
            ("openai-responses", "success", pair, 100),
            ("openai-completions", "success", pair, 100),
        ]:
            with self.subTest(api=api, status=status, usage=usage):
                attempt = reserve(model_attempt(self.first), estimate=100)
                row = settle_model_attempt(attempt, status=status, usage=usage, api=api)
                self.assertEqual((row.estimatedTokens, row.totalTokens), (balance, usage.get("total_tokens")))

    def test_shared_budget_permits_only_one_crossing_call_before_settlement(self):
        attempts = [model_attempt(run) for run in (self.first, self.second) * 16]
        outcomes = race(attempts)
        accepted = {attempt.id for attempt, result in zip(attempts, outcomes) if result == attempt.id}
        self.assertEqual(len(accepted), 7)
        self.assertEqual(outcomes.count("model_quota_exhausted"), 25)
        rows = ModelRunLog.objects.filter(
            status="pending", estimatedTokens=150_000, totalTokens=None, sharedQuotaIds=[self.shared.pk],
        )
        self.assertEqual(set(rows.values_list("pk", flat=True)), accepted)
        self.assertEqual(ModelRunLog.objects.count(), 7)

    def test_dispatch_requires_a_commit_before_the_caller_can_send(self):
        attempt = model_attempt(self.first)
        with transaction.atomic(), self.assertRaisesRegex(RuntimeError, "model_quota_requires_own_transaction"):
            reserve(attempt)
        self.assertFalse(ModelRunLog.objects.exists())
        admitted = reserve(attempt)
        with transaction.atomic(), self.assertRaisesRegex(RuntimeError, "model_quota_requires_own_transaction"):
            settle_model_attempt(admitted, status="success", usage={"total_tokens": 0})
        self.assertEqual(ModelRunLog.objects.get().status, "pending")

    def test_only_one_caller_can_send_and_only_the_original_attempt_can_settle(self):
        request = model_attempt(self.first)
        self.assertCountEqual(race([request, request]), [request.id, "model_dispatch_duplicate"])
        with self.assertRaisesRegex(ValueError, "model_dispatch_conflict"):
            reserve(request, fingerprint="b" * 64)
        with self.assertRaisesRegex(ValueError, "model_dispatch_conflict"):
            reserve(replace(model_attempt(self.second), id=request.id))
        pending = ModelRunLog.objects.get()
        self.assertEqual(pending.requestFingerprint, "a" * 64)
        admitted = replace(request, admitted_at=pending.admittedAt)
        with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
            settle_model_attempt(replace(admitted, user_id=self.second.user_id), status="success")
        with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
            record_usage(admitted, status="success")
        self.assertEqual(ModelRunLog.objects.get().status, "pending")
        settle_model_attempt(admitted, status="success", usage={"total_tokens": 0})
        with self.assertRaisesRegex(ValueError, "model_dispatch_duplicate"):
            reserve(request)
        with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
            record_usage(admitted, status="success", usage={"total_tokens": 0})
        self.assertEqual(ModelRunLog.objects.count(), 1)

    def test_missing_historical_total_and_estimate_block_a_personal_window(self):
        record_usage(model_attempt(self.first), status="error", error="provider_timeout")
        ModelQuota.objects.create(workspace=self.workspace, scope="member", user=self.first.user,
                                  limit=1_000_000, windowKind="rolling", durationSeconds=18_000)
        with self.assertRaisesRegex(ValueError, "model_quota_unavailable"):
            reserve(model_attempt(self.first))
        self.assertEqual(ModelRunLog.objects.count(), 1)
        reserve(model_attempt(self.second))

    def test_invalid_input_or_forged_origin_creates_no_reservation(self):
        request = model_attempt(self.first)
        for bad in ({"estimate": 0}, {"estimate": -1}, {"estimate": True}, {"estimate": 2**63},
                    {"fingerprint": ""}, {"fingerprint": "z" * 64}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "model_dispatch_invalid"):
                reserve(request, **bad)
        with self.assertRaisesRegex(ValueError, "model_authority_denied"):
            reserve(replace(request, user_id=self.second.user_id))
        self.assertFalse(ModelRunLog.objects.exists())

    def test_unknown_total_holds_estimate_and_late_receipt_preserves_erased_diagnostics(self):
        admitted = reserve(model_attempt(self.first), estimate=1_000_000)
        partial = {"prompt_tokens": 8, "completion_tokens": 2, "prompt_cache_hit_tokens": 3}
        complete = partial | {"total_tokens": 12, "cache_creation_input_tokens": 0}
        outcome = {"status": "error", "error": "provider_timeout"}
        settle_model_attempt(admitted, usage=partial, **outcome)
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            reserve(model_attempt(self.second))
        ModelRunLog.objects.filter(pk=admitted.id).update(requestFingerprint=None, error="")
        with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
            settle_model_attempt(admitted, usage=complete | {"completion_tokens": 4}, **outcome)
        for _ in range(2):
            settle_model_attempt(admitted, usage=complete, **outcome)
        with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
            settle_model_attempt(admitted, usage=partial, **outcome)
        row = ModelRunLog.objects.get()
        self.assertEqual((row.error, row.requestFingerprint), ("", None))
        self.assertEqual((row.promptTokens, row.completionTokens, row.totalTokens, row.cacheCreationInputTokens),
                         (8, 2, 12, 0))
        # One failed call spent exactly 12 tokens, despite the lost acknowledgement.
        reserve(model_attempt(self.second), estimate=999_988)
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            reserve(model_attempt(self.first))

    def test_only_explicit_zero_and_confirmed_noncharges_release_the_budget(self):
        for status, error in (("not_sent", "provider_timeout"), ("unmetered_rejection", "provider_rate_limited")):
            admitted = reserve(model_attempt(self.first), estimate=1_000_000)
            with self.assertRaisesRegex(ValueError, "model_receipt_invalid"):
                settle_model_attempt(admitted, status=status, error=error, usage={"total_tokens": 0})
            for _ in range(2):
                settle_model_attempt(admitted, status=status, error=error)
            row = ModelRunLog.objects.get(pk=admitted.id)
            self.assertEqual((row.estimatedTokens, row.totalTokens), (0, None))
            with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
                settle_model_attempt(admitted, status="error", error=error)
        admitted = reserve(model_attempt(self.first), estimate=1_000_000)
        settle_model_attempt(admitted, status="success", usage={"total_tokens": 0})
        self.assertEqual(ModelRunLog.objects.get(pk=admitted.id).totalTokens, 0)
        retry = reserve(model_attempt(self.second), estimate=1_000_000)
        settle_model_attempt(retry, status="error", error="provider_rate_limited")
        with self.assertRaisesRegex(ValueError, "model_receipt_conflict"):
            settle_model_attempt(retry, status="unmetered_rejection", error="provider_rate_limited")
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            reserve(model_attempt(self.first))

    def test_original_pool_pays_after_transfer_and_other_workspaces_are_independent(self):
        admitted = reserve(model_attempt(self.first))
        self.team.members.remove(self.member)
        settle_model_attempt(admitted, status="cancelled", usage={"total_tokens": 1_000_000})
        self.assertEqual(ModelRunLog.objects.get().sharedQuotaIds, [self.shared.pk])
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            reserve(model_attempt(self.second))
        current = reserve(model_attempt(self.first))
        self.assertEqual(ModelRunLog.objects.get(pk=current.id).sharedQuotaIds, [])

        user = self.first.user
        ModelQuota.objects.create(workspace=self.workspace, scope="member", user=user,
                                  limit=1_000_000, windowKind="rolling", durationSeconds=18_000)
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            reserve(model_attempt(self.first))
        other = Workspace.objects.create(name="Other", createdBy=user)
        WorkspaceMembership.objects.create(workspace=other, user=user)
        ModelQuota.objects.create(workspace=other, scope="member", user=user,
                                  limit=1_000_000, windowKind="rolling", durationSeconds=18_000)
        reserve(model_attempt(create_run(create_model(other), user)))

    def test_pending_attempt_may_settle_after_revocation_but_restoring_membership_does_not_revive_run(self):
        admitted = reserve(model_attempt(self.first))
        now = timezone.now()
        member = WorkspaceMembership.all_objects.filter(pk=self.member.pk)
        member.update(suspended_at=now, revoked_at=now)
        with self.assertRaisesRegex(ValueError, "model_authority_denied"):
            reserve(model_attempt(self.first))
        settle_model_attempt(admitted, status="error", usage={"total_tokens": 2**32})
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 2**32)
        member.update(suspended_at=None)
        with self.assertRaisesRegex(ValueError, "model_authority_denied"):
            reserve(model_attempt(self.first))
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            reserve(model_attempt(create_run(self.model, self.first.user)))

    def test_deleting_a_session_or_cancelling_a_run_stops_new_requests(self):
        deleting = create_run(self.model, self.first.user)
        Session.objects.filter(pk=deleting.session_id).update(purgeRequestedAt=Now())
        Session.objects.filter(pk=self.first.session_id).update(status="deleted", deletedAt=Now())
        AgentRun.objects.filter(pk=self.second.pk).update(transitionReason="agent_run_cancel_requested")
        for run in (deleting, self.first, self.second):
            with self.subTest(run=run.pk), self.assertRaisesRegex(ValueError, "model_authority_denied"):
                reserve(model_attempt(run))
        self.assertFalse(ModelRunLog.objects.exists())

    @contextmanager
    def blocked_admission(self):
        backend = Queue()

        def submit():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend.put(cursor.fetchone()[0])
                return reserve(model_attempt(self.first))
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                ModelQuota.objects.select_for_update().get(pk=self.shared.pk)
                future = pool.submit(submit)
                pid = backend.get(timeout=10)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if future.done():
                        future.result()
                        self.fail("admitted before the shared budget was unlocked")
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0]:
                        break
                    time.sleep(0.01)
                else:
                    self.fail("no PostgreSQL wait on the contested shared budget")
                yield future

    def test_removing_group_membership_while_waiting_does_not_let_old_audience_authorize(self):
        access = WorkspaceModelAccess.objects.get(workspace=self.workspace, family_id=self.model.familyId)
        access.chat_all_members = False
        access.save(update_fields=["chat_all_members"])
        access.chat_groups.add(self.team)
        with self.blocked_admission() as future:
            self.team.members.remove(self.member)
        with self.assertRaisesRegex(ValueError, "model_authority_denied"):
            future.result()
        self.assertFalse(ModelRunLog.objects.exists())

    def test_joining_an_exhausted_pool_during_lock_wait_blocks_dispatch(self):
        other = WorkspaceGroup.objects.create(workspace=self.workspace, name="Project", createdBy=self.first.user)
        ModelQuota.objects.create(workspace=self.workspace, group=other, scope="shared", limit=0, windowKind="month")
        with self.blocked_admission() as future:
            other.members.add(self.member)
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            future.result()
        self.assertFalse(ModelRunLog.objects.exists())

    def test_model_audience_revoked_during_lock_wait(self):
        with self.blocked_admission() as future:
            WorkspaceModelAccess.objects.filter(
                workspace=self.workspace, family_id=self.model.familyId,
            ).update(chat_all_members=False)
        with self.assertRaisesRegex(ValueError, "model_authority_denied"):
            future.result()
        self.assertFalse(ModelRunLog.objects.exists())

    def test_limit_starting_during_lock_wait_uses_post_lock_time(self):
        with self.blocked_admission() as future:
            ModelQuota.objects.filter(pk=self.shared.pk).update(
                temporaryLimit=0, temporaryFrom=Now(), temporaryUntil=Now() + timedelta(hours=1),
            )
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            future.result()
        self.assertFalse(ModelRunLog.objects.exists())
