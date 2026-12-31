"""Worker leases are tested on accepted Web operations with real PostgreSQL locks."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.db import DatabaseError, IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from .models import AgentRun, HostedOperationReceipt, WorkspaceMembership
from .session_event import committed_session_terminal_state
from .test_hosted_operations import OperationFixture
from .workspace_run_lease import (
    WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run, guard_workspace_run,
    renew_workspace_run,
)


class WebRunFixture(OperationFixture):
    def submit(self, operation="lease"):
        response = self.post(operationId=operation)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertFalse(AgentRun.objects.exclude(allocation_state="neverAllocated").exists())
        return AgentRun.objects.get(pk=response.json()["agentRunId"])

    def assert_fenced(self, lease):
        with self.assertRaises(WorkspaceLeaseLost):
            renew_workspace_run(lease)
        with self.assertRaises(WorkspaceLeaseLost):
            with guard_workspace_run(lease):
                self.fail("a stale worker entered the write transaction")


@override_settings(WORKSPACE_EXECUTOR="worker")
class WorkspaceRunLeaseTests(WebRunFixture, TestCase):
    def test_membership_replacement_fences_execution_and_preserves_signed_cancellation(self):
        run = self.submit("membership-replacement")
        lease = claim_workspace_run(run.pk)
        self.assertIsNotNone(lease)
        proof = run.authorization.digest, run.authorization.signature
        membership = WorkspaceMembership.objects.get(pk=run.membership_ref)
        role = membership.role
        membership.delete()
        WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user, role=role)
        self.assert_fenced(lease)
        self.assertIsNone(claim_workspace_run(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, "cancelled")
        self.assertEqual(committed_session_terminal_state(run), "cancelled")
        self.assertEqual((run.authorization.digest, run.authorization.signature), proof)

    def test_changed_thinking_mode_cannot_use_a_signed_admission(self):
        run = self.submit("thinking-mode")
        lease = claim_workspace_run(run.pk)
        self.assertIsNotNone(lease)
        AgentRun.objects.filter(pk=run.pk).update(
            thinkingMode="medium" if run.thinkingMode != "medium" else "high",
        )
        self.assert_fenced(lease)

    def test_expired_worker_cannot_write_before_or_after_takeover(self):
        run = self.submit()
        first = claim_workspace_run()
        self.assertEqual(first.run_id, run.pk)
        renewed = renew_workspace_run(first)
        self.assertEqual(first.token, renewed.token)
        self.assertIsNone(claim_workspace_run(run.pk))
        AgentRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assert_fenced(first)
        successor = claim_workspace_run(run.pk)
        self.assertNotEqual(successor.token, first.token)
        self.assert_fenced(first)
        with guard_workspace_run(successor) as held:
            self.assertEqual(held.status, "running")
        with self.assertRaises(WorkspaceLeaseLost):
            with guard_workspace_run(successor):
                AgentRun.objects.filter(pk=run.pk).update(
                    lease_expires_at=timezone.now() - timedelta(seconds=1), transitionReason="stale_write",
                )
        run.refresh_from_db()
        self.assertNotEqual(run.transitionReason, "stale_write")

    def test_cancel_before_and_after_claim_persists_one_terminal_fact(self):
        for claimed in (False, True):
            with self.subTest(claimed=claimed):
                run = self.submit(f"cancel-{int(claimed)}")
                lease = claim_workspace_run(run.id) if claimed else None
                cancelled = cancel_workspace_run(run)
                again = cancel_workspace_run(run)
                self.assertEqual(again.status, "cancelled")
                self.assertEqual(again.completedAt, cancelled.preAdmissionCancelledAt)
                self.assertEqual(committed_session_terminal_state(again), "cancelled")
                self.assertIsNone(again.lease_token)
                self.assertIsNone(again.lease_expires_at)
                self.assertIsNone(claim_workspace_run(run.pk))
                if claimed:
                    self.assert_fenced(lease)

    def test_purge_intent_prevents_writes_but_still_allows_cancellation(self):
        run = self.submit()
        lease = claim_workspace_run(run.pk)
        run.session.purgeRequestedAt = timezone.now()
        run.session.save(update_fields=["purgeRequestedAt"])
        self.assert_fenced(lease)
        self.assertEqual(cancel_workspace_run(run).status, "cancelled")

    def test_revocation_and_reinvitation_do_not_transfer_a_lease(self):
        run = self.submit()
        lease = claim_workspace_run(run.pk)
        WorkspaceMembership.objects.filter(pk=run.membership_ref).delete()
        self.assert_fenced(lease)
        WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user)
        self.assert_fenced(lease)
        response = self.post(f"{self.create_url}/{run.session_id}/messages", operationId="new-grant")
        self.assertEqual(response.status_code, 202, response.content)
        run.refresh_from_db()
        self.assertEqual(committed_session_terminal_state(run), "cancelled")
        self.assertEqual(run.status, "cancelled")
        self.assertIsNone(run.lease_token)
        self.assert_fenced(lease)
        self.assertEqual(claim_workspace_run().run_id, response.json()["agentRunId"])

    def test_worker_closes_revoked_queue_and_live_lease_without_waiting_for_reinvitation(self):
        queued = self.submit("queued")
        running = self.submit("owned")
        lease = claim_workspace_run(running.pk)
        WorkspaceMembership.objects.filter(pk=queued.membership_ref).update(revoked_at=running.createdAt)
        self.assertIsNone(claim_workspace_run())
        for run in (queued, running):
            run.refresh_from_db()
            self.assertEqual(run.status, "cancelled")
            self.assertIsNone(run.lease_token)
            self.assertEqual(committed_session_terminal_state(run), "cancelled")
        self.assert_fenced(lease)

    def test_suspension_is_not_permanent_revocation(self):
        run = self.submit()
        membership = WorkspaceMembership.all_objects.filter(pk=run.membership_ref)
        membership.update(suspended_at=timezone.now())
        self.assertIsNone(claim_workspace_run())
        run.refresh_from_db()
        self.assertEqual(run.status, "queued")
        self.assertIsNone(run.preAdmissionCancelledAt)
        membership.update(suspended_at=None)
        self.assertEqual(claim_workspace_run().run_id, run.pk)

    def test_revoked_cleanup_fails_closed_when_authorization_is_unavailable(self):
        run = self.submit()
        WorkspaceMembership.objects.filter(pk=run.membership_ref).delete()
        WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user)
        with patch("app_core.workspace_run_lease.validate_workspace_admission", side_effect=DatabaseError):
            response = self.post(f"{self.create_url}/{run.session_id}/messages", operationId="storage-error")
            self.assertEqual(response.status_code, 503)
        run.refresh_from_db()
        self.assertEqual(run.status, "queued")
        self.assertIsNone(run.preAdmissionCancelledAt)

    def test_model_revocation_prevents_execution_but_not_cancellation(self):
        run = self.submit()
        lease = claim_workspace_run(run.pk)
        with patch("app_core.workspace_run_lease.run_model_allowed", return_value=False):
            self.assert_fenced(lease)
            response = self.client.post(f"/api/sessions/{run.session_id}/agent-runs/{run.pk}/cancel")
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["status"], "cancelled")

    def test_authorization_errors_do_not_grant_or_extend_a_lease(self):
        run = self.submit()
        lease = claim_workspace_run(run.pk)
        with patch("app_core.workspace_run_lease.validate_workspace_admission", side_effect=ValueError):
            self.assert_fenced(lease)
        with patch("app_core.workspace_run_lease.validate_workspace_admission", side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                renew_workspace_run(lease)
            with self.assertRaises(DatabaseError):
                with guard_workspace_run(lease):
                    self.fail("authorization storage unavailable")
        run.refresh_from_db()
        self.assertEqual(run.lease_expires_at, lease.expires_at)
        self.assertEqual(run.lease_token, lease.token)

    def test_an_unsigned_or_unreceipted_run_is_not_work(self):
        run = self.submit()
        HostedOperationReceipt.objects.filter(agentRunId=run.pk).delete()
        self.assertIsNone(claim_workspace_run(run.pk))
        eligible = self.submit("eligible")
        self.assertEqual(claim_workspace_run().run_id, eligible.pk)

    def test_legacy_rows_cannot_join_worker_leases(self):
        run = self.submit()
        from .testing import create_session
        legacy = AgentRun.objects.create(
            workspace=self.workspace, user=self.user, modelConfig=self.model, prompt="old",
            session=create_session(workspace=self.workspace, owner=self.user),
        )
        self.assertEqual(legacy.allocation_state, "legacy")
        self.assertIsNone(claim_workspace_run(legacy.pk))
        with self.assertRaises(WorkspaceLeaseLost):
            cancel_workspace_run(legacy)
        lease = claim_workspace_run(run.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            AgentRun.objects.filter(pk=legacy.pk).update(
                status="running", lease_token=lease.token, lease_expires_at=lease.expires_at,
            )
        AgentRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now())
        self.assert_fenced(lease)


@override_settings(WORKSPACE_EXECUTOR="worker")
class WorkspaceRunConcurrencyTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def test_two_workers_race_and_only_one_claims_the_run(self):
        run = self.submit()
        barrier = Barrier(2)

        def take():
            try:
                barrier.wait(timeout=10)
                return claim_workspace_run(run.pk)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(take) for _ in range(2)]
            owners = [task.result(timeout=15) for task in attempts]
        self.assertEqual(owners.count(None), 1)
        run.refresh_from_db()
        self.assertEqual([owner.token for owner in owners if owner], [run.lease_token])
