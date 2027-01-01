from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from .identity import register_provider
from .identity_cel_contract import CelUnavailable
from .identity_contract import SsoRejected
from .identity_group_lifecycle import (
    activate_rule, cleanup_retained_rules, deactivate_rule, delete_rule,
    revoke_assignments, save_rule,
)
from .identity_groups import refresh_directory_groups, retained_only_groups
from .models import (
    IdentityAuditEvent, IdentityGroup, IdentityGroupMatch, IdentityGroupRevocation, IdentityGroupRule,
    IdentityGroupRuleDefinition, IdentityGroupVerification, Source, SourceAudience, Workspace, WorkspaceGroup,
)
from .sso_config import provider_for
from .test_directory_groups import DirectoryGroupFixture, login_provider
from .test_identity_group_http import RULE


class PublicationFixture(DirectoryGroupFixture):
    """Every assert_groups checks both Django access and PostgreSQL dispatch authority."""

    def setUp(self):
        super().setUp()
        self.enterContext(self.settings(SSO_PROVIDERS=[login_provider("main", allowedAttributes=["user"])]))
        self.provider = provider_for("main").source
        register_provider(self.provider)
        self.registration.active_revision = self.provider.revision
        self.registration.save()
        self.second = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Other")
        self.basic = {
            "mode": "basic", "directoryGroupId": None,
            "conditions": {"match": "all", "conditions": [
                {"attribute": "user", "operator": "lengthAtMost", "values": [8]},
            ]},
            "groupIds": [self.group.pk], "excludedUserIds": [],
        }
        self.advanced = {
            **self.basic, "mode": "advanced",
            "conditions": {"expression": 'size(attributes["user"]) <= 8', "policyVersion": 1},
        }
        self.directory_draft = {
            **self.basic, "mode": "directory", "directoryGroupId": str(self.team.pk), "conditions": {},
        }

    def save(self, draft, current=None, name="Rule"):
        return save_rule(self.user, self.workspace.pk, provider_id="main", name=name, draft=draft,
                         rule_id=current.pk if current else None, expected=current.updated_at if current else None)

    def change(self, action, rule, **kwargs):
        return action(self.user, self.workspace.pk, rule.pk, expected=rule.updated_at, **kwargs)


class RuleLifecycleTests(PublicationFixture, TestCase):
    def test_reactivate_same_condition_preserves_id_expiry_and_only_unchanged_targets(self):
        draft = self.save(self.basic)
        self.assertEqual((draft.state, draft.version), ("inactive", 0))
        self.assertFalse(IdentityGroup.objects.exists())
        rule = self.change(activate_rule, draft)
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk)
        original = IdentityGroupMatch.objects.get()
        for action in (delete_rule, revoke_assignments, activate_rule):
            with self.assertRaises(SsoRejected):
                self.change(action, rule)
        with self.assertRaises(SsoRejected):
            self.save(self.advanced, rule)
        paused = self.change(deactivate_rule, rule)
        same = {**self.basic, "groupIds": [self.second.pk, self.group.pk],
                "conditions": {**self.basic["conditions"], "match": "any"}}
        edited = self.save(same, paused, name="Renamed")
        self.assertEqual(edited.published_name, "Rule")
        self.assert_groups(self.group.pk)
        with self.assertRaises(SsoRejected):
            self.change(activate_rule, paused)
        active = self.change(activate_rule, edited)
        self.assertEqual((active.version, active.published_name), (2, "Renamed"))
        self.assertEqual(active.rules.get(target=self.group.pk).pk, original.rule_id)
        self.assertEqual(active.rules.get(target=self.second.pk).version, 2)
        self.assertEqual(IdentityGroupMatch.objects.get().valid_until, original.valid_until)
        self.assert_groups(self.group.pk)
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk, self.second.pk)
        formerly = timezone.now()
        changed = self.save(self.basic, self.change(deactivate_rule, active))
        self.change(activate_rule, changed)
        self.assert_groups(self.group.pk, issued=formerly)
        self.assertTrue(IdentityGroupRevocation.objects.filter(group=self.second).exists())

    def test_later_observation_is_not_reused_when_a_frozen_rule_is_enabled(self):
        active = self.change(activate_rule, self.save(self.advanced))
        condition = self.rule_request("get", RULE, rule_id=active.pk)["candidate"]["condition"]
        self.assertEqual(condition, {"mode": "advanced", "expression": self.advanced["conditions"]["expression"]})
        self.verify(("user", "00000001"))
        frozen = IdentityGroupMatch.objects.get()
        paused = self.change(deactivate_rule, active)
        self.verify(("user", "000000001"))
        match = IdentityGroupMatch.objects.get()
        self.assertEqual((match.valid_until, match.evidence_started_at),
                         (frozen.valid_until, frozen.evidence_started_at))
        self.assertGreater(IdentityGroupVerification.objects.get().started_at, match.evidence_started_at)
        self.assert_groups(self.group.pk)
        self.change(activate_rule, paused)
        self.assert_groups()
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk)
        self.verify(("user", "000000001"))
        self.assert_groups()

    def test_exclusions_and_mode_changes_revoke_old_authority_without_replaying_attributes(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        issued = timezone.now()
        edited = self.save({**self.basic, "excludedUserIds": [self.member.user_id]},
                           self.change(deactivate_rule, active))
        self.assert_groups(self.group.pk)
        excluded = self.change(activate_rule, edited)
        self.assert_groups()
        self.verify(("user", "00000001"))
        self.assert_groups()
        restored = self.change(activate_rule, self.save(self.basic, self.change(deactivate_rule, excluded)))
        self.assert_groups()
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk)
        self.assert_groups(issued=issued)
        edited = self.save(self.advanced, self.change(deactivate_rule, restored))
        self.assert_groups(self.group.pk)
        self.change(activate_rule, edited)
        self.assert_groups()
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk)

    def test_activation_recomputes_directory_edges_and_freezing_cannot_restore_removed_edges(self):
        self.verify()
        deadline = IdentityGroupVerification.objects.get().expires_at
        active = self.change(activate_rule, self.save(self.directory_draft))
        self.assert_groups(self.group.pk)
        issued = timezone.now()
        paused = self.change(deactivate_rule, active)
        self.team.members.remove(self.person)
        refresh_directory_groups(self.directory)
        self.team.members.add(self.person)
        refresh_directory_groups(self.directory)
        self.assert_groups()
        self.change(activate_rule, paused)
        self.assert_groups(self.group.pk)
        self.assert_groups(issued=issued)
        self.assertEqual(IdentityGroupMatch.objects.get().valid_until, deadline)

    def test_delete_preserves_only_until_original_expiry_and_cleanup_keeps_the_gap(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        retained = self.change(delete_rule, self.change(deactivate_rule, active))
        self.assert_groups(self.group.pk)
        self.assertTrue(retained_only_groups(self.workspace.pk).filter(pk=self.group.pk).exists())
        library = Source.objects.create(
            workspace=self.workspace, name="New library", sourceType="fileTree", createdBy=self.user, status="ready",
        )
        path = f"{self.prefix}/sources/{library.pk}/audience"
        audience = self.browser.get(path).json()
        self.assertEqual(audience["groups"], [])
        response = self.browser.put(
            path, {"revision": audience["revision"], "groupIds": [self.group.pk]}, content_type="application/json",
            HTTP_X_CSRFTOKEN=self.browser.get("/api/csrf").json()["csrfToken"],
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(library.audience.exists())
        with self.assertRaises(SsoRejected):
            self.save(self.basic)
        expiry = timezone.now() - timedelta(seconds=1)
        IdentityGroupMatch.objects.update(valid_until=expiry)
        self.assert_groups()
        self.assertEqual(cleanup_retained_rules(), 1)
        self.assertEqual(cleanup_retained_rules(), 0)
        self.assertFalse(retained.rules.exists())
        self.assertFalse(IdentityGroup.objects.filter(pk=self.group.pk).exists())
        self.assertEqual(IdentityGroupRevocation.objects.get().revoked_at, expiry)

    def test_revoking_retained_or_deleted_rule_works_offline_and_is_idempotent(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        with self.settings(SSO_PROVIDERS=[]), patch(
            "app_core.identity_group_lifecycle.evaluate_batch", side_effect=AssertionError("unexpected CEL"),
        ):
            retained = self.change(delete_rule, self.change(deactivate_rule, active))
            revoked = self.change(revoke_assignments, retained)
            self.change(revoke_assignments, revoked)
        self.assert_groups()
        self.assertFalse(IdentityGroupMatch.objects.exists())
        self.assertEqual(IdentityAuditEvent.objects.filter(action="identity_group_rule_revoked").count(), 1)
        self.assertEqual(IdentityGroupRevocation.objects.count(), 1)

    def test_hard_revoke_and_delete_block_old_dispatch_across_regrants(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        issued = timezone.now()
        paused = self.change(deactivate_rule, active)
        self.assert_groups(self.group.pk, issued=issued)
        revoked = self.change(revoke_assignments, paused)
        self.assert_groups()
        self.assertTrue(revoked.rules.exists())
        active = self.change(activate_rule, revoked)
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk)
        self.assert_groups(issued=issued)
        reissued = timezone.now()
        self.change(delete_rule, self.change(deactivate_rule, active), remove_assignments=True)
        self.assert_groups()
        self.assertFalse(IdentityGroupRule.objects.exists())
        self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk)
        self.assert_groups(issued=reissued)

    def test_restricted_target_preserves_audience_and_manual_residue_never_becomes_visible(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        library = Source.objects.create(
            workspace=self.workspace, name="Library", sourceType="fileTree", createdBy=self.user, status="ready",
        )
        audience = SourceAudience.objects.create(source=library, group_id=self.group.pk)
        paused = self.change(deactivate_rule, active)
        for remove in (True, False):
            with self.assertRaises(SsoRejected):
                self.change(delete_rule, paused, remove_assignments=remove)
        changed = self.save({**self.basic, "groupIds": [self.second.pk]}, paused)
        with self.assertRaises(SsoRejected):
            self.change(activate_rule, changed)
        self.assert_groups(self.group.pk)
        revoked = self.change(revoke_assignments, changed)
        self.assert_groups()
        self.assertTrue(library.audience.exists())
        audience.delete()
        self.group.members.add(self.member)
        self.change(delete_rule, revoked, remove_assignments=True)
        self.assertTrue(IdentityGroup.objects.filter(pk=self.group.pk).exists())
        self.assert_groups()

    def test_admin_scope_strict_validation_conflicts_and_lock_time_recheck(self):
        foreign = Workspace.objects.create(createdBy=self.user, name="Foreign")
        target = WorkspaceGroup.objects.create(workspace=foreign, name="Foreign", createdBy=self.user)
        for draft in [
            {**self.basic, "groupIds": [target.pk]}, {**self.basic, "groupIds": [self.group.pk] * 2},
            {**self.basic, "extra": True}, {**self.basic, "excludedUserIds": [True]},
            {**self.basic, "excludedUserIds": [self.member.user_id] * 2},
            {**self.directory_draft, "directoryGroupId": str(self.other.pk)},
            {**self.advanced, "conditions": {"expression": 'attributes["private"] == "x"', "policyVersion": 1}},
            {**self.advanced, "conditions": {"expression": 'attributes["user"] == "x"', "policyVersion": 2}},
        ]:
            with self.subTest(draft=draft), self.assertRaises(SsoRejected):
                self.save(draft)
        with self.assertRaises(SsoRejected):
            save_rule(self.member.user, self.workspace.pk, provider_id="main", name="Other", draft=self.basic)
        self.assertFalse(IdentityGroupRuleDefinition.objects.exists())
        draft = self.save(self.basic)
        self.group.members.add(self.member)
        with self.assertRaises(SsoRejected):
            self.change(activate_rule, draft)
        self.group.members.clear()
        with patch("app_core.identity_group_lifecycle.evaluate_batch", side_effect=CelUnavailable):
            with self.assertRaises(SsoRejected) as rejected:
                self.change(activate_rule, draft)
        self.assertEqual(rejected.exception.status, 503)
        self.assertFalse(IdentityGroupRule.objects.exists())

    def test_mutual_exclusion_blocks_equivalent_conditions_at_publication(self):
        IdentityGroup.objects.create(group=self.group, exclusive_set="cohort")
        IdentityGroup.objects.create(group=self.second, exclusive_set="cohort")
        first = self.save(self.basic)
        other = self.save({**self.basic, "groupIds": [self.second.pk]}, name="Other")
        self.change(activate_rule, first)
        with self.assertRaises(SsoRejected):
            self.change(activate_rule, other)
        self.assertEqual(IdentityGroupRule.objects.count(), 1)

    def test_exclusive_set_is_group_metadata_and_preserves_the_rule_execution_version(self):
        rule_id = self.publish_rule(self.rule)
        original = IdentityGroupRuleDefinition.objects.get(pk=rule_id)
        self.assertEqual(original.draft, self.directory_draft)
        execution = original.rules.get()
        self.assertEqual(execution.version, 1)
        self.set_exclusive(self.group.pk, "group")
        original.refresh_from_db()
        self.assertEqual(original.rules.get().pk, execution.pk)
        self.assertEqual(original.rules.get().version, 1)
        self.assertEqual(original.version, 1)
        self.change(deactivate_rule, original)
        detail = self.rule_request("get", RULE, rule_id=rule_id)
        self.assertEqual(detail["summary"]["state"], "inactive")
        self.assertEqual(detail["published"]["targets"], [{"groupId": self.group.pk, "exclusiveSet": "group"}])
        self.assertEqual(detail["candidate"], detail["published"])
        self.assertTrue(original.rules.exists())


class PublicationRecheckTests(PublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def test_provider_changes_and_admin_demotion_during_compilation_block_publication(self):
        draft = self.save(self.basic)

        def change_source(batch):
            self.assertFalse(connection.in_atomic_block)
            self.registration.access_revision += 1
            self.registration.save(update_fields=["access_revision"])
            return (False,)

        def demote_actor(batch):
            self.assertFalse(connection.in_atomic_block)
            self.membership.role = "member"
            self.membership.save(update_fields=["role"])
            return (False,)

        for change, status in ((change_source, 409), (demote_actor, 404)):
            with self.subTest(change=change.__name__), patch(
                "app_core.identity_group_lifecycle.evaluate_batch", side_effect=change,
            ):
                with self.assertRaises(SsoRejected) as denied:
                    self.change(activate_rule, draft)
                self.assertEqual(denied.exception.status, status)
                self.assertFalse(IdentityGroupRule.objects.exists())
                self.assertFalse(IdentityAuditEvent.objects.filter(action="identity_group_rule_activated").exists())
