"""Exercise the dispatch query on real IAM membership and persisted attempts."""
from datetime import UTC, datetime, timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from .http import internal_model
from .identity import register_provider
from .identity_contract import VerifiedIdentity
from .identity_groups import reconcile_identity_groups
from .models import (
    ExternalIdentity, IdentityGroup, IdentityGroupRule, IdentityGroupVerification,
    IdentityProviderRegistration, ModelConfig, ModelProvider, ModelQuota, ModelRunLog,
    Session, SsoAuthorizationAttempt, Workspace, WorkspaceGroup, WorkspaceMembership,
)
from .sso_config import provider_for
from .test_native_model_grant import NativeGrantFixture
from .testing import leased_subagent_job_fixture


WINDOW = Path(__file__).with_name("model_quota_window.sql").read_text(encoding="utf-8")
ADMISSION = Path(__file__).with_name("model_quota_admission.sql").read_text(encoding="utf-8").replace(
    "/* model_quota_window */", WINDOW,
)
QUERY = f"""
    SELECT decision.shared_ids, decision.exhausted, decision.has_limits, decision.incomplete
    FROM public.app_core_workspace workspace
    JOIN public.app_core_workspacemembership member ON member.workspace_id = workspace.id
    CROSS JOIN public.app_core_modelconfig model
    CROSS JOIN (VALUES (%s::timestamptz)) run("createdAt")
    CROSS JOIN (VALUES (%s::timestamptz, false)) quota_time(at, expiry)
    CROSS JOIN LATERAL ({ADMISSION}) decision
    WHERE member.id = %s AND model.id = %s
"""
START = datetime(2026, 1, 12, 8, tzinfo=UTC)
HOUR = timedelta(hours=1)
TICK = timedelta(microseconds=1)


class QuotaAdmissionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.alice = users.create_user(username="alice")
        cls.bob = users.create_user(username="bob")
        cls.space = Workspace.objects.create(name="School", createdBy=cls.alice)
        cls.first = WorkspaceMembership.objects.create(workspace=cls.space, user=cls.alice, role="owner")
        cls.second = WorkspaceMembership.objects.create(workspace=cls.space, user=cls.bob)
        cls.all = WorkspaceGroup.objects.create(
            workspace=cls.space, createdBy=cls.alice, name="Everyone", kind="all_members",
        )
        cls.lab = WorkspaceGroup.objects.create(workspace=cls.space, createdBy=cls.alice, name="Lab")
        cls.lab.members.add(cls.first, cls.second)
        cls.club = WorkspaceGroup.objects.create(workspace=cls.space, createdBy=cls.alice, name="Club")
        cls.club.members.add(cls.first)
        cls.provider = ModelProvider.objects.create(
            workspace=cls.space, displayName="Models", api="openai-responses", apiBase="https://example.test/v1",
        )
        cls.model = ModelConfig.objects.create(provider=cls.provider, modelName="chat")

    def rule(self, **fields):
        if "user" not in fields:
            fields.setdefault("group", self.all)
        return ModelQuota.objects.create(**({
            "workspace": self.space, "scope": "member", "limit": 100_000, "windowKind": "day",
        } | fields))

    def attempt(self, **fields):
        return ModelRunLog.objects.create(**({
            "agentRunId": "run", "modelConfig": self.model, "workspaceId": self.space.pk,
            "userId": self.alice.pk, "admittedAt": START, "sharedQuotaIds": [], "status": "pending",
            "estimatedTokens": 100_000,
        } | fields))

    def check(self, *, at=START, member=None, model=None, created=START, shared=(),
              exhausted=False, limited=True, incomplete=False):
        with connection.cursor() as cursor:
            cursor.execute(QUERY, [created, at, (member or self.first).pk, (model or self.model).pk])
            expected_ids = sorted(rule.pk for rule in shared)
            self.assertEqual(cursor.fetchall(), [(expected_ids, exhausted, limited, incomplete)])

    def check_expiry(self, rule, admitted, expires):
        with connection.cursor() as cursor:
            cursor.execute(f"""
                SELECT ({WINDOW})
                FROM public.app_core_modelquota r
                CROSS JOIN (VALUES (%s::timestamptz, true)) quota_time(at, expiry)
                WHERE r.id = %s
            """, [admitted, rule.pk])
            self.assertEqual(cursor.fetchone(), (expires,))

    def test_no_policy_and_excluded_attempts(self):
        self.attempt()
        self.check(limited=False)
        self.rule(enabled=False)
        other = Workspace.objects.create(name="Other school", createdBy=self.alice)
        self.rule(workspace=other, user=self.alice)
        self.check(limited=False)
        self.rule(limit=200_000)
        self.attempt(workspaceId=other.pk)
        self.attempt(status="not_sent")
        self.attempt(admittedAt=START + TICK)
        self.check()
        self.check(at=START + TICK, exhausted=True)

    def test_rolling_expiry_is_per_attempt_and_exact(self):
        rule = self.rule(windowKind="rolling", durationSeconds=18_000, limit=200_000)
        self.check_expiry(rule, START + HOUR, START + 6 * HOUR)
        self.attempt(estimatedTokens=190_000)
        self.check()
        self.attempt(admittedAt=START + HOUR, estimatedTokens=15_000)
        self.check(at=START + 5 * HOUR - TICK, exhausted=True)
        self.check(at=START + 5 * HOUR)
        self.check(at=START + HOUR, member=self.second)

    def test_zero_limit_pauses_an_empty_pool_and_unknown_usage_expires(self):
        pool = self.rule(scope="shared", group=self.lab, windowKind="rolling", durationSeconds=18_000,
                         temporaryLimit=0, temporaryFrom=START, temporaryUntil=START + HOUR)
        self.check(shared=[pool], exhausted=True)
        self.check(at=START + HOUR, shared=[pool])
        self.attempt(admittedAt=START + HOUR, sharedQuotaIds=[pool.pk], estimatedTokens=None, status="error")
        self.check(at=START + HOUR, member=self.second, shared=[pool], exhausted=True, incomplete=True)
        self.check(at=START + 6 * HOUR, member=self.second, shared=[pool])

    def test_fixed_cycle_keeps_a_late_receipt_in_its_original_period(self):
        rule = self.rule(windowKind="fixed", anchorAt=START, durationSeconds=18_000, limit=200_000)
        reset = START + 5 * HOUR
        self.check_expiry(rule, reset - TICK, reset)
        self.check_expiry(rule, reset, reset + 5 * HOUR)
        pending = self.attempt(admittedAt=reset - TICK, estimatedTokens=210_000)
        self.check(at=reset - TICK, exhausted=True)
        self.check(at=reset)
        pending.status, pending.totalTokens = "error", 201_000
        pending.save()
        self.check(at=reset)
        self.attempt(admittedAt=reset, estimatedTokens=200_000)
        self.check(at=reset, exhausted=True)

    def test_calendar_boundaries_use_local_time_and_restore_month_day(self):
        for kind, zone, day, minute, before, after in [
            ("day", "America/New_York", 1, 0, "2026-03-08T05:00", "2026-03-09T04:00"),
            ("day", "America/New_York", 1, 0, "2026-11-01T04:00", "2026-11-02T05:00"),
            # PostgreSQL interprets skipped and repeated wall times with the standard offset.
            ("day", "America/New_York", 1, 150, "2026-03-07T07:30", "2026-03-08T07:30"),
            ("day", "America/New_York", 1, 90, "2026-10-31T05:30", "2026-11-01T06:30"),
            ("week", "Asia/Shanghai", 7, 390, "2026-01-10T22:30", "2026-01-17T22:30"),
            ("month", "UTC", 31, 0, "2026-01-31T00:00", "2026-02-28T00:00"),
            ("month", "UTC", 31, 0, "2026-02-28T00:00", "2026-03-31T00:00"),
        ]:
            with self.subTest(period=kind, start=before):
                rule = self.rule(windowKind=kind, timeZone=zone, resetDay=day, resetMinute=minute)
                attempt = self.attempt(admittedAt=datetime.fromisoformat(before).replace(tzinfo=UTC))
                reset = datetime.fromisoformat(after).replace(tzinfo=UTC)
                self.check_expiry(rule, attempt.admittedAt, reset)
                self.check_expiry(rule, reset - TICK, reset)
                self.check(at=reset - TICK, exhausted=True)
                self.check(at=reset)
                attempt.delete()
                rule.delete()

    def test_limit_changes_and_temporary_coverage_keep_usage(self):
        self.attempt()
        rule = self.rule(
            validFrom=START, validUntil=START + 3 * HOUR,
            temporaryLimit=200_000, temporaryFrom=START + HOUR, temporaryUntil=START + 2 * HOUR,
        )
        self.check(at=START - TICK, limited=False)
        self.check(exhausted=True)
        self.check(at=START + HOUR)
        self.check(at=START + 2 * HOUR, exhausted=True)
        self.check(at=START + 3 * HOUR, limited=False)
        rule.limit = 300_000
        rule.save()
        self.check()
        rule.limit = 100_000
        rule.save()
        self.check(exhausted=True)

    def test_personal_precedence_does_not_override_other_windows_or_shared_limits(self):
        self.attempt()
        self.rule()
        self.rule(group=self.lab, limit=300_000)
        self.check()
        self.rule(group=self.club, limit=100_000)
        self.check(exhausted=True)
        self.rule(user=self.alice, limit=400_000)
        self.check()
        week = self.rule(windowKind="week")
        self.check(exhausted=True)
        week.delete()
        shared = self.rule(scope="shared", group=self.lab)
        self.attempt(userId=self.bob.pk, sharedQuotaIds=[shared.pk])
        self.check(shared=[shared], exhausted=True)

    def test_group_change_keeps_personal_usage_and_shared_pool_of_origin(self):
        lab = self.rule(group=self.lab, scope="shared")
        club = self.rule(group=self.club, scope="shared")
        global_pool = self.rule(scope="shared", limit=300_000)
        self.check(shared=[lab, club, global_pool])
        self.attempt(sharedQuotaIds=[lab.pk, club.pk, global_pool.pk])
        self.lab.members.remove(self.first)
        self.club.members.remove(self.first)
        self.check(shared=[global_pool])
        self.check(member=self.second, shared=[global_pool, lab], exhausted=True)
        self.rule()
        self.check(shared=[global_pool], exhausted=True)
        self.club.members.add(self.first)
        self.check(shared=[global_pool, club], exhausted=True)

    def test_a_shared_rule_only_counts_its_own_attempts_once(self):
        pool = self.rule(scope="shared", group=self.lab, limit=200_000)
        self.attempt(userId=self.bob.pk, sharedQuotaIds=[])
        self.attempt(sharedQuotaIds=[pool.pk, pool.pk])
        self.check(shared=[pool])
        self.attempt(userId=self.bob.pk, sharedQuotaIds=[pool.pk])
        self.check(shared=[pool], exhausted=True)
        pool.limit = 300_000
        pool.save()
        self.check(shared=[pool])
        self.attempt(sharedQuotaIds=[pool.pk])
        self.check(shared=[pool], exhausted=True)

    def test_family_follows_revisions_and_other_models_keep_their_own_limits(self):
        self.rule(familyId=self.model.familyId)
        self.attempt()
        other = ModelConfig.objects.create(provider=self.provider, modelName="alt")
        self.check(model=other, limited=False)
        self.model.isCurrent = False
        self.model.save()
        newer = ModelConfig.objects.create(
            provider=self.provider, modelName="chat", familyId=self.model.familyId, revision=2,
        )
        self.check(model=newer, exhausted=True)

    def test_failed_attempts_count_reported_totals_and_zero_replaces_the_hold(self):
        self.rule(limit=200_000)
        self.attempt(status="error", promptTokens=148_000, completionTokens=32_000, totalTokens=190_000)
        self.check()
        partial = self.attempt(status="error", promptTokens=4_000, completionTokens=1_000, estimatedTokens=15_000)
        self.check(exhausted=True)
        partial.totalTokens = 8_000
        partial.save()
        self.check()
        retry = self.attempt(estimatedTokens=20_000)
        self.check(exhausted=True)
        retry.status, retry.totalTokens = "success", 0
        retry.save()
        self.check()
        self.attempt(estimatedTokens=2_000)
        self.check(exhausted=True)

    def test_history_follows_the_member_without_retroactive_pool_debits(self):
        # Earlier receipts may have neither a reservation nor frozen shared IDs.
        self.attempt(status="success", sharedQuotaIds=None, totalTokens=125_000,
                     estimatedTokens=None, admittedAt=START - HOUR)
        prior = self.attempt(status="error", sharedQuotaIds=None, estimatedTokens=None, admittedAt=START - HOUR)
        pool = self.rule(scope="shared", group=self.lab)
        self.check(shared=[pool])
        personal = self.rule(user=self.alice, limit=200_000, validFrom=START)
        self.check(shared=[pool], exhausted=True, incomplete=True)
        self.check(member=self.second, shared=[pool])
        prior.totalTokens = 0
        prior.save()
        self.check(shared=[pool])
        personal.limit = 125_000
        personal.save()
        self.check(shared=[pool], exhausted=True)
        self.attempt(userId=self.bob.pk, sharedQuotaIds=[pool.pk])
        self.check(member=self.second, shared=[pool], exhausted=True)

    def test_expiring_personal_override_restores_strictest_group_and_independent_windows(self):
        self.attempt(status="success", totalTokens=125_000)
        self.rule(limit=0)
        self.rule(group=self.lab, limit=300_000)
        self.rule(group=self.club, limit=100_000)
        self.rule(
            user=self.alice, limit=100_000, validUntil=START + 3 * HOUR,
            temporaryLimit=200_000, temporaryFrom=START + HOUR, temporaryUntil=START + 2 * HOUR,
        )
        self.check(exhausted=True)
        self.check(at=START + HOUR)
        self.rule(windowKind="rolling", durationSeconds=7_200, limit=100_000)
        self.check(at=START + HOUR, exhausted=True)
        self.check(at=START + 2 * HOUR, exhausted=True)
        self.check(at=START + 3 * HOUR, exhausted=True)
        self.club.members.remove(self.first)
        self.check(at=START + 3 * HOUR)

    @override_settings(SSO_PROVIDERS=[{
        "providerId": "campus", "displayName": "Campus", "protocol": "cas", "casVersion": "3.0",
        "serverUrl": "https://example.test/cas/", "allowedAttributes": ["role"],
    }])
    def test_restored_identity_can_restrict_old_run_but_cannot_increase_its_allowance(self):
        source = provider_for("campus").source
        register_provider(source)
        registration = IdentityProviderRegistration.objects.get(pk=source.provider_id)
        identity = ExternalIdentity.objects.create(
            user=self.alice, provider_id=source.provider_id, provider_fingerprint=source.fingerprint,
            provider_name="Campus", subject="teacher", display_name="Teacher",
        )
        IdentityGroupRule.objects.create(
            target=IdentityGroup.objects.create(group=self.lab), provider=registration,
            conditions={"match": "all", "conditions": [
                {"attribute": "role", "operator": "contains", "values": ["staff"]},
            ]},
        )
        self.attempt()
        self.rule()
        custom = self.rule(group=self.lab, limit=200_000)
        self.check(exhausted=True)  # A managed group ignores stale manual assignments.
        principal = VerifiedIdentity(
            "campus", identity.subject, "Teacher", frozenset({"login"}), attributes=(("role", ("staff",)),),
        )
        reconcile_identity_groups(identity, source, registration, principal, SsoAuthorizationAttempt())
        IdentityGroupVerification.objects.filter(identity=identity).update(revoked_at=START)
        self.check(exhausted=True)
        self.check(created=START + TICK)
        custom.limit = 0
        custom.save()
        ModelQuota.objects.filter(group=self.all).update(limit=300_000)
        self.rule(group=self.club, limit=300_000)
        self.check(exhausted=True)
        personal = self.rule(user=self.alice, limit=200_000)
        self.check()
        pool = self.rule(group=self.lab, scope="shared")
        self.attempt(userId=self.bob.pk, sharedQuotaIds=[pool.pk])
        self.check(shared=[pool], exhausted=True)
        personal.delete()
        IdentityGroupVerification.objects.filter(identity=identity).update(expires_at=timezone.now())
        self.check()


class NativeQuotaAuthorityTests(NativeGrantFixture):
    def test_all_members_applies_without_enrollment_and_cannot_restore_authority(self):
        query = internal_model.NATIVE_MODEL_AUTHORITY_SQL.replace(
            "/* dispatch_columns */", ", limits.*",
        ).replace(
            "/* dispatch_quotas */",
            "CROSS JOIN (SELECT statement_timestamp() AS at, false AS expiry) quota_time "
            f"CROSS JOIN LATERAL ({ADMISSION}) limits",
        )
        request = self.grant_request()
        values = [request[key] for key in internal_model.NATIVE_MODEL_GRANT_FIELDS]
        child = leased_subagent_job_fixture(self.run)
        group = WorkspaceGroup.objects.create(
            workspace=self.workspace, createdBy=self.user, name="All", kind="all_members",
        )
        quota = ModelQuota.objects.create(
            workspace=self.workspace, scope="shared", group=group, windowKind="rolling",
            durationSeconds=18_000, limit=100_000,
        )

        def check_authority(expected):
            with connection.cursor() as cursor:
                for job in ((None, None), (child["subagentJobId"], child["subagentLeaseOwner"])):
                    cursor.execute(query, [*values, *job])
                    row = cursor.fetchone()
                    self.assertEqual(None if row is None else row[2:], expected)

        check_authority(([quota.pk], False, True, False))
        ModelRunLog.objects.create(
            workspaceId=self.workspace.pk, userId=self.user.pk, admittedAt=timezone.now(),
            modelConfig=self.model, agentRunId=self.run.pk, sharedQuotaIds=[quota.pk],
            status="pending", estimatedTokens=100_000,
        )
        check_authority(([quota.pk], True, True, False))
        membership = WorkspaceMembership.all_objects.filter(pk=self.run.membership_ref)
        membership.update(suspended_at=timezone.now())
        check_authority(None)
        membership.update(suspended_at=None)
        session = Session.objects.filter(pk=self.run.session_id)
        session.update(status="deleted", deletedAt=timezone.now())
        check_authority(None)
        session.update(status="active", deletedAt=None)
        check_authority(([quota.pk], True, True, False))
