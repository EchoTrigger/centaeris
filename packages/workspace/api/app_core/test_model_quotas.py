"""Exercise the operator entry point against real Workspace authority and storage."""
from datetime import UTC, datetime
from io import BytesIO, StringIO, TextIOWrapper
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from .test_quota_admission import QUERY
from .workspace_access import locked_workspace_membership_for
from .models import (
    ModelConfig, ModelProvider, ModelQuota, ModelRunLog, Workspace, WorkspaceGroup, WorkspaceMembership,
)


class ModelQuotaCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_user(username="admin")
        cls.member = users.create_user(username="member")
        cls.space = Workspace.objects.create(name="First", createdBy=cls.admin)
        cls.other = Workspace.objects.create(name="Second", createdBy=cls.admin)
        cls.membership = WorkspaceMembership.objects.create(workspace=cls.space, user=cls.admin, role="admin")
        WorkspaceMembership.objects.create(workspace=cls.space, user=cls.member)
        cls.group = WorkspaceGroup.objects.create(workspace=cls.space, name="Lab", createdBy=cls.admin)
        cls.everyone = WorkspaceGroup.objects.create(
            workspace=cls.space, name="All", kind="all_members", createdBy=cls.admin,
        )
        cls.rule = {
            "scope": "shared", "groupId": cls.group.pk, "limit": 1_000_000,
            "windowKind": "rolling", "durationSeconds": 18000,
        }
        cls.preset = cls.model(cls.space, "preset")

    @classmethod
    def model(cls, space, template):
        provider = ModelProvider.objects.create(
            workspace=space, template_id=template, displayName="Provider", api="openai-responses",
            apiBase="https://provider.invalid/v1",
        )
        return ModelConfig.objects.create(provider=provider, modelName="same-name")

    def apply(self, data, *, actor=None, workspace=None):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        stdout = StringIO()
        with patch("sys.stdin", TextIOWrapper(BytesIO(raw))):
            call_command("configure_model_quota", workspace_id=(workspace or self.space).id,
                         actor_id=(actor or self.admin).pk, stdout=stdout)
        return json.loads(stdout.getvalue())

    def test_reapplying_an_update_keeps_the_same_balance_and_history(self):
        result = self.apply(self.rule)
        quota = ModelQuota.objects.get(pk=result["quotaId"])
        self.assertEqual(quota.group, self.group)
        self.assertEqual(quota.limit, 1_000_000)
        receipt = ModelRunLog.objects.create(
            modelConfig=self.preset, agentRunId="historical", workspaceId=self.space.pk, status="success",
            sharedQuotaIds=[quota.id], totalTokens=314_500,
        )
        change = {
            "id": quota.id, "limit": 1_500_000, "temporaryLimit": 2_000_000,
            "temporaryFrom": "2026-12-20T00:00:00Z", "temporaryUntil": "2026-12-31T23:59:59Z",
        }
        for _ in range(2):
            self.assertEqual(self.apply(change), result)
        quota.refresh_from_db()
        self.assertEqual(quota.limit, change["limit"])
        self.assertEqual(quota.temporaryLimit, change["temporaryLimit"])
        self.assertEqual(quota.durationSeconds, 18000)
        self.apply({"id": quota.id, "temporaryLimit": None, "temporaryFrom": None,
                    "temporaryUntil": None, "enabled": False})
        quota.refresh_from_db()
        self.assertIsNone(quota.temporaryLimit)
        self.assertFalse(quota.enabled)
        self.reject(self.rule)
        self.apply({"id": quota.id, "enabled": True})
        self.assertEqual(ModelQuota.objects.get().pk, quota.pk)
        receipt.refresh_from_db()
        self.assertEqual(receipt.totalTokens, 314_500)
        self.assertEqual(receipt.sharedQuotaIds, [quota.id])

    def reject(self, data, *, error="model_quota_invalid_input", **options):
        with self.assertRaises(CommandError) as caught:
            self.apply(data, **options)
        self.assertEqual(str(caught.exception), error)

    def test_personal_and_calendar_limits_accept_integer_tokens_including_zero(self):
        for target in (
            {"userId": self.member.pk, "windowKind": "fixed", "durationSeconds": 900,
             "anchorAt": "2026-11-01T00:00:00+08:00"},
            {"groupId": self.group.pk, "windowKind": "day"},
            {"groupId": self.everyone.pk, "windowKind": "week", "resetDay": 7},
            {"groupId": self.everyone.pk, "windowKind": "month", "resetDay": 31,
             "resetMinute": 90, "timeZone": "America/New_York"},
        ):
            config = {**target, "scope": "member", "limit": 200_000, "familyId": self.preset.familyId}
            result = self.apply(config)
            row = ModelQuota.objects.get(pk=result["quotaId"])
            self.assertEqual(row.familyId, self.preset.familyId)
            self.assertEqual(row.limit, 200_000)
            self.apply({"id": row.pk, "limit": 0})
            row.refresh_from_db()
            self.assertEqual(row.limit, 0)
            self.reject({"id": row.pk, "limit": "200000"})

    def test_token_limits_have_the_same_integer_range_for_base_and_temporary_changes(self):
        largest = 2**63 - 1
        rule_id = self.apply({**self.rule, "limit": largest})["quotaId"]
        window = {
            "id": rule_id, "temporaryFrom": "2026-12-20T00:00:00Z",
            "temporaryUntil": "2026-12-31T23:59:59Z",
        }
        self.apply({**window, "temporaryLimit": 0})
        rule = ModelQuota.objects.get(pk=rule_id)
        self.assertEqual((rule.limit, rule.temporaryLimit), (largest, 0))
        for invalid in (-1, largest + 1, True, 200_000.0, 1.5, "200000", None):
            with self.subTest(invalid=invalid):
                self.reject({"id": rule_id, "limit": invalid})
                self.reject({**window, "temporaryLimit": invalid})
        rule.refresh_from_db()
        self.assertEqual((rule.limit, rule.temporaryLimit), (largest, 0))

    def test_fixed_periods_share_precedence_and_pool_identity_across_whole_cycles(self):
        default = {
            "scope": "member", "groupId": self.everyone.pk, "limit": 200_000,
            "windowKind": "fixed", "durationSeconds": 86400, "anchorAt": "2027-01-01T00:00:00.000001Z",
        }
        equivalent = {**default, "anchorAt": "2027-01-02T08:00:00.000001+08:00"}
        self.apply(default)
        self.apply({**equivalent, "groupId": None, "userId": self.admin.pk, "limit": 400_000})
        self.apply({**default, "scope": "shared"})
        self.reject({**equivalent, "scope": "shared"})
        at = datetime(2027, 1, 3, 12, tzinfo=UTC)
        ModelRunLog.objects.create(
            agentRunId="earlier", modelConfig=self.preset, workspaceId=self.space.pk,
            userId=self.admin.pk, admittedAt=at, status="success", totalTokens=200_000,
        )
        with connection.cursor() as cursor:
            params = [at, at, self.membership.pk, self.preset.pk]
            cursor.execute(QUERY, params)
            self.assertFalse(cursor.fetchone()[1])
            self.apply({**default, "anchorAt": "2027-01-01T00:00:00.000002Z"})
            cursor.execute(QUERY, params)
            self.assertTrue(cursor.fetchone()[1])

    def test_temporary_family_reduction_expires_without_overriding_global_usage(self):
        day = {"scope": "member", "windowKind": "day"}
        self.apply({**day, "groupId": self.everyone.pk, "limit": 1_000_000})
        family = self.apply({
            **day, "userId": self.admin.pk, "familyId": self.preset.familyId, "limit": 1_500_000,
        })
        self.apply({
            "id": family["quotaId"], "temporaryLimit": 200_000,
            "temporaryFrom": "2027-01-03T09:00:00Z", "temporaryUntil": "2027-01-03T10:00:00Z",
        })
        start = datetime(2027, 1, 3, 8, tzinfo=UTC)

        def consume(model, total):
            ModelRunLog.objects.create(
                agentRunId="earlier", modelConfig=model, workspaceId=self.space.pk,
                userId=self.admin.pk, admittedAt=start, status="success", totalTokens=total,
            )

        def exhausted(hour):
            with connection.cursor() as cursor:
                cursor.execute(QUERY, [start, start.replace(hour=hour), self.membership.pk, self.preset.pk])
                return cursor.fetchone()[1]

        consume(self.preset, 250_000)
        self.assertFalse(exhausted(8))
        self.assertTrue(exhausted(9))
        self.assertFalse(exhausted(10))
        consume(self.model(self.space, "other"), 750_000)
        self.assertTrue(exhausted(10))

    def test_checks_active_admin_and_workspace_at_write(self):
        self.reject(self.rule, actor=self.member, error="model_quota_forbidden")
        self.reject(self.rule, workspace=self.other, error="model_quota_forbidden")

        def deactivate(*args, **kwargs):
            membership = locked_workspace_membership_for(*args, **kwargs)
            get_user_model().objects.filter(pk=self.admin.pk).update(is_active=False)
            return membership

        with patch("app_core.model_quotas.locked_workspace_membership_for", side_effect=deactivate):
            self.reject(self.rule, error="model_quota_forbidden")
        self.membership.suspended_at = timezone.now()
        self.membership.save()
        self.reject(self.rule, error="model_quota_forbidden")
        self.membership.suspended_at = None
        self.membership.role = "owner"
        self.membership.save()
        self.assertIn("quotaId", self.apply(self.rule))
        self.space.status = "archived"
        self.space.save()
        self.reject({**self.rule, "limit": 600_000}, error="model_quota_forbidden")
        self.assertEqual(ModelQuota.objects.count(), 1)

    def test_never_crosses_workspaces_or_configures_a_suspended_person(self):
        foreign = WorkspaceGroup.objects.create(workspace=self.other, name="Lab", createdBy=self.admin)
        outsider = get_user_model().objects.create_user(username="outside")
        WorkspaceMembership.objects.create(workspace=self.other, user=outsider)
        foreign_model = self.model(self.other, None)
        personal = {"scope": "member", "windowKind": "day", "limit": 120_000}
        self.reject({**self.rule, "groupId": foreign.pk})
        self.reject({**personal, "userId": outsider.pk})
        self.reject({**self.rule, "familyId": foreign_model.familyId})
        self.assertFalse(ModelQuota.objects.exists())
        result = self.apply({**personal, "userId": self.member.pk})
        WorkspaceMembership.objects.filter(user=self.member).update(suspended_at=timezone.now())
        self.reject({"id": result["quotaId"], "limit": 200_000})
        self.reject({**personal, "userId": self.member.pk, "windowKind": "month"})
        self.assertEqual(ModelQuota.objects.get().limit, 120_000)

    def test_existing_rule_cannot_be_replaced_retargeted_or_reanchored(self):
        first = self.apply(self.rule)["quotaId"]
        for rule in (
            self.rule, {**self.rule, "limit": 2_000_000}, {"id": first},
            {**self.rule, "validFrom": "2027-01-01T00:00:00Z"},
            {"id": first, "groupId": self.everyone.pk, "limit": 100_000},
            {"id": first, "durationSeconds": 60}, {"id": first, "temporaryLimit": 500_000},
            {"id": first, "validFrom": "2027-01-01T00:00:00Z"},
        ):
            self.reject(rule)
        WorkspaceMembership.objects.create(workspace=self.other, user=self.admin, role="owner")
        self.reject({"id": first, "limit": 2_000_000}, workspace=self.other)
        self.assertEqual(ModelQuota.objects.get().limit, 1_000_000)

    def test_rejects_malformed_data_without_disclosing_the_payload(self):
        for change in (
            {"durationSeconds": 0}, {"durationSeconds": True}, {"windowKind": "fixed"},
            {"windowKind": "day"}, {"groupId": None}, {"userId": self.member.pk},
            {"windowKind": "week", "durationSeconds": None, "resetDay": 8},
            {"windowKind": "month", "durationSeconds": None, "resetMinute": 1440},
            {"metric": "tokens"}, {"limit": -1}, {"limit": True}, {"limit": 1.5},
            {"limit": 2**63}, {"limit": "1000000"}, {"limit": None},
            {"validFrom": "2027-02-01T00:00:00Z", "validUntil": "2027-01-01T00:00:00Z"},
            {"validUntil": "2027-01-01T00:00:00"}, {"duration_seconds": 10},
            {"validUntil": "2027-01-01T00:00:00.0000001Z"},
            {"temporaryLimit": 150_000, "temporaryFrom": "2027-01-01T00:00:00Z",
             "temporaryUntil": "2027-01-01T01:00:00+01:00"},
            {"windowKind": "day", "durationSeconds": None, "timeZone": "nowhere"},
            {"legacy": "sensitive-marker"},
        ):
            with self.subTest(change=change):
                self.reject({**self.rule, **change})
        duplicate = '{"limit": 200000, ' + json.dumps(self.rule)[1:]
        for raw in (b'{}', duplicate.encode(), b'\xff', {"quota": self.rule}):
            self.reject(raw)
        self.assertFalse(ModelQuota.objects.exists())
