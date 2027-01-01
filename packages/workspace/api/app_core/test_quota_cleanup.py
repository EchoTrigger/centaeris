"""A purged Agent Run may still contribute to active model quotas."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
import time

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from .model_quota_dispatch import settle_model_attempt
from .model_quota_retention import collect_due_quota_receipts
from .model_quotas import configure_model_quota
from .model_usage import model_attempt
from .models import ModelConfig, ModelQuota, ModelRunLog, Session, Workspace, WorkspaceGroup, WorkspaceMembership
from .test_quota_admission import QUERY
from .test_quota_dispatch import create_model, create_run, reserve
from .test_workspace_run_lease import WebRunFixture
from .testing import deliver_chat_answer
from .workspace_run_lease import claim_workspace_run


class QuotaCleanupTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="quota-owner")
        self.space = Workspace.objects.create(name="Lab", createdBy=self.user)
        self.group = WorkspaceGroup.objects.create(name="Team", workspace=self.space, createdBy=self.user)
        self.model = ModelConfig.objects.create()
        self.at = timezone.now() - timedelta(hours=1)

    def attempt(self, **fields):
        return ModelRunLog.objects.create(**({
            "agentRunId": "purged", "modelConfig": self.model, "status": "pending",
            "workspaceId": self.space.pk, "userId": self.user.pk,
            "admittedAt": self.at, "quotaCleanupAt": self.at,
        } | fields))

    def rule(self, **fields):
        return ModelQuota.objects.create(**({
            "workspace": self.space, "scope": "member", "group": self.group,
            "windowKind": "rolling", "durationSeconds": 18_000, "limit": 200_000,
        } | fields))

    def test_recheck_includes_inactive_member_rules_and_only_bound_shared_pools(self):
        # The user has since left the team. Personal use follows the user.
        self.rule(enabled=False, familyId=self.model.familyId)
        shared = self.rule(scope="shared", durationSeconds=86_400, enabled=False)
        self.rule(scope="shared", durationSeconds=172_800)
        self.rule(familyId="unrelated", durationSeconds=172_800)
        personal = self.attempt()
        pooled = self.attempt(sharedQuotaIds=[shared.pk], status="success", totalTokens=8_000)
        collect_due_quota_receipts()
        personal.refresh_from_db()
        pooled.refresh_from_db()
        self.assertEqual(personal.quotaCleanupAt, self.at + timedelta(hours=5))
        self.assertEqual(pooled.quotaCleanupAt, self.at + timedelta(days=1))
        self.assertEqual(pooled.totalTokens, 8_000)

    def test_receipt_without_pool_ids_counts_only_for_its_owner(self):
        member = WorkspaceMembership.objects.create(workspace=self.space, user=self.user, role="owner")
        self.group.members.add(member)
        personal = self.rule(group=None, user=self.user)
        shared = self.rule(scope="shared")
        # Earlier receipts identify the owner but have no pool bindings.
        historical = self.attempt(status="success", totalTokens=200_000)
        collect_due_quota_receipts()
        historical.refresh_from_db()
        self.assertIsNone(historical.sharedQuotaIds)
        self.assertEqual(historical.totalTokens, 200_000)

        def check(exhausted):
            with connection.cursor() as cursor:
                cursor.execute(QUERY, [self.at, timezone.now(), member.pk, self.model.pk])
                self.assertEqual(cursor.fetchone(), ([shared.pk], exhausted, True, False))

        check(True)
        personal.enabled = False
        personal.save(update_fields=["enabled"])
        check(False)
        self.attempt(estimatedTokens=200_000, sharedQuotaIds=[shared.pk])
        collect_due_quota_receipts()
        check(True)

    def test_rule_starting_after_the_usage_leaves_its_window_cannot_retain_it(self):
        self.rule(validFrom=self.at + timedelta(hours=5))
        self.attempt(status="success", totalTokens=200_000)
        collect_due_quota_receipts()
        self.assertFalse(ModelRunLog.objects.exists())

    def test_future_personal_rule_preserves_usage_for_its_original_fixed_period(self):
        self.rule(group=None, user=self.user, windowKind="fixed",
                  anchorAt=self.at - timedelta(hours=1), validFrom=self.at + timedelta(hours=2))
        fact = self.attempt()
        collect_due_quota_receipts()
        fact.refresh_from_db()
        self.assertEqual(fact.quotaCleanupAt, self.at + timedelta(hours=4))

    def test_dry_run_and_bounded_expiry_ignore_unmarked_attempts(self):
        self.rule(durationSeconds=600)
        self.attempt()
        self.attempt(status="error")
        live = self.attempt(quotaCleanupAt=None)
        self.assertEqual(collect_due_quota_receipts(dry_run=True, limit=1), 1)
        self.assertEqual(ModelRunLog.objects.count(), 3)
        self.assertEqual(collect_due_quota_receipts(limit=1), 1)
        self.assertEqual(ModelRunLog.objects.count(), 2)
        collect_due_quota_receipts(limit=1)
        self.assertEqual(ModelRunLog.objects.get().pk, live.pk)

    def test_gc_command_rechecks_detached_receipts_independently(self):
        self.rule(durationSeconds=600)
        receipt = self.attempt()
        call_command("gc_deleted_resources", dry_run=True, stdout=StringIO())
        self.assertTrue(ModelRunLog.objects.filter(pk=receipt.pk).exists())
        call_command("gc_deleted_resources", stdout=StringIO())
        self.assertFalse(ModelRunLog.objects.filter(pk=receipt.pk).exists())


class WebQuotaRetentionTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def test_deleting_web_session_does_not_reset_personal_allowance(self):
        self.model = create_model(self.workspace)
        ModelQuota.objects.create(
            workspace=self.workspace, user=self.user, scope="member", limit=150_000,
            windowKind="rolling", durationSeconds=18_000,
        )
        run = self.submit()
        lease = claim_workspace_run(run.pk)
        attempt = reserve(model_attempt(run))
        settle_model_attempt(attempt, status="success", usage={"total_tokens": 150_000})
        deliver_chat_answer(lease, "completed")

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        path = f"/api/sessions/{run.session_id}"
        self.assertEqual(client.delete(path).status_code, 403)
        token = client.get("/api/csrf").json()["csrfToken"]
        response = client.delete(path, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"deleted": True})
        self.assertTrue(Session.objects.filter(pk=run.session_id, deletedAt__isnull=False, purgedAt__isnull=False).exists())
        self.assertEqual(ModelRunLog.objects.get(pk=attempt.id).totalTokens, 150_000)
        with self.assertRaisesRegex(ValueError, "model_quota_exhausted"):
            reserve(model_attempt(create_run(self.model, self.user)))


class QuotaCleanupIntegrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_cleanup_rechecks_a_longer_window_committed_while_it_waits(self):
        user = get_user_model().objects.create_user(username="quota-owner")
        space = Workspace.objects.create(name="Lab", createdBy=user)
        member = WorkspaceMembership.objects.create(workspace=space, user=user, role="owner")
        model = ModelConfig.objects.create()
        rule = {"scope": "member", "userId": user.pk, "limit": 200_000, "windowKind": "rolling"}
        configure_model_quota(space.pk, user.pk, {**rule, "durationSeconds": 18_000})
        at = timezone.now() - timedelta(hours=6)
        receipt = ModelRunLog.objects.create(
            agentRunId="purged", workspaceId=space.pk, userId=user.pk, modelConfig=model,
            status="success", totalTokens=200_000, admittedAt=at, quotaCleanupAt=at + timedelta(hours=5),
        )

        def cleanup():
            try:
                collect_due_quota_receipts(limit=1)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                configure_model_quota(space.pk, user.pk, {**rule, "durationSeconds": 86_400})
                collector = pool.submit(cleanup)
                deadline = time.monotonic() + 5
                while True:
                    cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                                   "AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))")
                    if cursor.fetchone()[0]:
                        break
                    if collector.done():
                        collector.result()
                        self.fail("cleanup ignored the in-flight quota change")
                    self.assertLess(time.monotonic(), deadline, "cleanup never waited for the quota change")
                    time.sleep(.01)
            collector.result(timeout=5)

        receipt.refresh_from_db()
        self.assertEqual(receipt.quotaCleanupAt, at + timedelta(days=1))
        with connection.cursor() as cursor:
            cursor.execute(QUERY, [at, timezone.now(), member.pk, model.pk])
            self.assertEqual(cursor.fetchone(), ([], True, True, False))
