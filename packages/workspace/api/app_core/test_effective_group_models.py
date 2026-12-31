"""Verify model, source and preview authorization against live group qualification."""
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from .identity import register_provider
from .identity_group_fixtures import published_rule
from .model_access import run_model_allowed, title_model_allowed
from .models import (
    AgentRun, ExternalIdentity, IdentityGroup, IdentityGroupMatch, IdentityGroupPause,
    IdentityGroupVerification, SourceAudience, WorkspaceMembership, WorkspaceModelAccess,
)
from .shared_source_scope import authorized_shared_sources, shared_source_ids_for_run
from .sso_config import provider_for
from .test_workspace_chat_policy import EMPTY, JSON, PolicyFixture


@override_settings(SSO_PROVIDERS=[{
    "providerId": "campus", "protocol": "cas", "displayName": "Campus", "casVersion": "3.0",
    "serverUrl": "https://campus.example.test/cas/", "allowedAttributes": ["role"],
}])
class EffectiveGroupModelTests(PolicyFixture, TestCase):
    def setUp(self):
        super().setUp()
        source = provider_for("campus").source
        register_provider(source)
        identity = ExternalIdentity.objects.create(
            user=self.user, provider_id=source.provider_id, provider_name=source.display_name,
            provider_fingerprint=source.fingerprint, subject="campus-user",
        )
        now = timezone.now()
        self.verification = IdentityGroupVerification.objects.create(
            membership=self.member, identity=identity, revision_id=source.revision, access_revision=0,
            started_at=now, verified_at=now, expires_at=now + timedelta(hours=1),
        )
        self.target = self.match(self.review)
        access = WorkspaceModelAccess.objects.get(family_id=self.a.familyId)
        access.chat_all_members = access.title_all_members = False
        access.save()
        access.chat_groups.add(self.review)
        access.title_groups.add(self.review)

    def match(self, group):
        target = IdentityGroup.objects.create(group=group, exclusive_set="category")
        rule = published_rule(
            target=target, provider_id="campus", conditions={"match": "all", "conditions": [
                {"attribute": "role", "operator": "equals", "values": [group.name]},
            ]},
        )
        IdentityGroupMatch.objects.create(
            verification=self.verification, rule=rule, evidence_started_at=self.verification.started_at,
            source_revision=self.verification.revision_id, access_revision=self.verification.access_revision,
            valid_until=self.verification.expires_at,
        )
        return target

    def listed(self):
        result = self.client.get(f"/api/models?workspaceId={self.workspace.pk}")
        self.assertEqual(result.status_code, 200, result.content)
        return {model["id"] for model in result.json()["models"]}

    def preview(self, group, policy):
        return self.manager.post(self.path(group) + "/preview", policy | {
            "membershipId": self.member.pk,
        }, content_type=JSON)

    def test_automatic_selection_and_preview_follow_current_group_even_on_local_login(self):
        source = self.source(self.review)
        SourceAudience.objects.create(group=self.target, source=source)
        ids = sorted([source.pk, self.source(self.everyone).pk])
        result = self.save(self.review, modelConfigRef=self.a.pk, allowModelSwitch=False,
                           allowSourceSwitch=False, sourceIds=ids)
        self.assertFalse(self.review.members.exists())
        self.assertIn(self.a.pk, self.listed())
        preview = self.preview(self.review, result["policy"])
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertEqual(preview.json()["effective"], result["effective"])
        self.assertEqual(self.client.get(self.effective).json(), result["effective"])
        accepted = self.submit("automatic")
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertEqual(run.modelConfig_id, self.a.pk)
        self.assertEqual(shared_source_ids_for_run(run), tuple(ids))
        self.assertTrue(title_model_allowed(run, self.a))

        IdentityGroupPause.objects.create(workspace=self.workspace, user=self.user)
        self.assertFalse(run_model_allowed(run))
        self.assertFalse(title_model_allowed(run, self.a))
        self.assertNotIn(self.a.pk, self.listed())
        self.assertIn(self.b.pk, self.listed())
        self.assertEqual(self.preview(self.review, result["policy"]).status_code, 404)
        self.assertEqual(self.client.get(self.effective).json()["sourceIds"], [])

    def test_old_run_cannot_reuse_restored_automatic_material_access(self):
        restricted = self.source(self.review)
        public = self.source(self.everyone)
        SourceAudience.objects.create(group=self.target, source=restricted)
        self.save(self.review, modelConfigRef=self.a.pk, sourceIds=sorted([restricted.pk, public.pk]))
        accepted = self.submit("first", useDefaultSources=True)
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertCountEqual(shared_source_ids_for_run(run), [restricted.pk, public.pk])
        self.assertCountEqual(authorized_shared_sources(run), [restricted, public])
        self.verification.revoked_at = run.createdAt
        self.verification.save(update_fields=["revoked_at"])
        self.assertEqual(list(authorized_shared_sources(run)), [public])
        self.assertFalse(run_model_allowed(run))
        self.assertIn(self.a.pk, self.listed())
        WorkspaceMembership.objects.filter(pk=self.member.pk).update(revoked_at=run.createdAt)
        self.assertFalse(authorized_shared_sources(run).exists())

    def test_active_overlap_detects_conflicting_manual_and_automatic_locks(self):
        self.save(self.review, modelConfigRef=self.a.pk, allowModelSwitch=False)
        draft = EMPTY | {"modelConfigRef": self.b.pk, "allowModelSwitch": False}
        preview = self.preview(self.team, draft)
        self.assertEqual(preview.status_code, 200, preview.content)
        issues = self.save(self.team, expect=409, **draft)["issues"]
        self.assertIn("lock_conflict", {issue["code"] for issue in issues})
        self.assertEqual(preview.json()["issues"], issues)
        self.verification.expires_at = timezone.now() - timedelta(seconds=1)
        self.verification.save(update_fields=["expires_at"])
        self.assertEqual(self.save(self.team, **draft)["issues"], [])
        self.assertEqual(self.client.get(self.effective).json()["modelConfigRef"], self.b.pk)

    def test_stale_direct_links_cannot_override_conflicting_or_missing_identity(self):
        self.review.members.add(self.member)
        self.assertIn(self.a.pk, self.listed())
        other = self.match(self.group("Conflicting"))
        self.assertNotIn(self.a.pk, self.listed())
        self.assertEqual(self.preview(self.review, EMPTY).status_code, 404)
        other.delete()
        self.assertIn(self.a.pk, self.listed())
        with self.settings(SSO_PROVIDERS=[]):
            self.assertNotIn(self.a.pk, self.listed())
            self.assertEqual(self.preview(self.review, EMPTY).status_code, 404)

    def test_reinstatement_does_not_revive_old_dispatch_or_title_access(self):
        accepted = self.submit("prior", modelConfigRef=self.a.pk)
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertTrue(run_model_allowed(run))
        self.assertTrue(title_model_allowed(run, self.a))
        WorkspaceMembership.objects.filter(pk=self.member.pk).update(suspended_at=run.createdAt, revoked_at=run.createdAt)
        self.assertFalse(run_model_allowed(run))
        WorkspaceMembership.all_objects.filter(pk=self.member.pk).update(suspended_at=None)
        self.assertIn(self.a.pk, self.listed())
        self.assertFalse(run_model_allowed(run))
        self.assertFalse(run_model_allowed(run, receipt=True))
        self.assertFalse(title_model_allowed(run, self.a))
