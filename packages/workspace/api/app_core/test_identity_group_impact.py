from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from .identity import register_provider
from .identity_contract import SsoRejected
from .identity_group_lifecycle import (
    activate_rule, apply_change, deactivate_rule, prepare_change, preview_change, save_rule,
)
from .identity_groups import refresh_directory_groups
from .models import (
    DirectoryGroup, ExternalIdentity, IdentityAuditEvent, IdentityGroup, IdentityGroupMatch, IdentityGroupPause,
    IdentityGroupRevocation, IdentityGroupRuleDefinition, IdentityGroupVerification,
)
from .sso_config import provider_for
from .test_directory_groups import login_provider
from .test_identity_group_lifecycle import PublicationFixture


class MembershipImpactTests(PublicationFixture, TestCase):
    def prepare(self, intent, rule=None, **values):
        return prepare_change(self.user, self.workspace.pk, intent, rule_id=rule.pk if rule else None, **values)

    def confirm(self, change):
        preview = preview_change(change)
        self.assertEqual(preview.conflicts, [])
        pk, committed = apply_change(change, check=lambda locked: self.assertEqual(locked, preview))
        self.assertEqual(committed, preview)
        return IdentityGroupRuleDefinition.objects.get(pk=pk) if pk else None

    def test_profile_publication_distinguishes_unchanged_new_and_unverifiable_pairs(self):
        first = self.save(self.basic)
        activation = self.prepare("activate", first)
        impact = preview_change(activation).impact
        self.assertEqual((impact["distribution"]["added"], impact["pending"]), (0, 1))
        self.assertFalse(IdentityGroup.objects.exists())
        active = self.confirm(activation)
        self.verify(("user", "00000001"))
        frozen = self.confirm(self.prepare("deactivate", active))
        edited = self.save({**self.basic, "groupIds": [self.group.pk, self.second.pk]}, frozen)
        activation = self.prepare("activate", edited)
        impact = preview_change(activation).impact
        self.assertEqual((impact["members"], impact["assignments"], impact["pending"]), (1, 1, 1))
        self.assertEqual(impact["distribution"], {"added": 0, "removed": 0, "retained": 1, "reissued": 0})
        self.assertEqual({row["groupId"]: row["pending"] for row in impact["groups"]},
                         {self.group.pk: 0, self.second.pk: 1})
        active = self.confirm(activation)
        self.assert_groups(self.group.pk)
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk, self.second.pk)
        frozen = self.change(deactivate_rule, active)
        self.verify(("user", "000000001"))
        activation = self.prepare("activate", frozen)
        impact = preview_change(activation).impact
        self.assertEqual((impact["distribution"]["removed"], impact["members"], impact["pending"]), (2, 1, 1))
        self.assert_groups(self.group.pk, self.second.pk)
        self.confirm(activation)
        self.assert_groups()
        self.assertEqual(IdentityGroupRevocation.objects.count(), 2)

    def test_directory_replacement_counts_reissue_and_revokes_earlier_work(self):
        self.verify(("user", "00000001"))
        for original in (self.basic, self.directory_draft):
            with self.subTest(mode=original["mode"]):
                active = self.change(activate_rule, self.save(original))
                if original["mode"] == "basic":
                    self.verify(("user", "00000001"))
                self.assert_groups(self.group.pk)
                issued = timezone.now()
                frozen = self.change(deactivate_rule, active)
                other = DirectoryGroup.objects.create(connection=self.directory, display_name="Lab " + original["mode"])
                other.members.add(self.person)
                draft = self.save({**self.directory_draft, "directoryGroupId": str(other.pk)}, frozen)
                change = self.prepare("activate", draft)
                impact = preview_change(change).impact
                self.assertEqual((impact["members"], impact["assignments"]), (1, 1))
                self.assertEqual(impact["effectiveMembersChanged"], 0)
                self.assertEqual(impact["distribution"]["reissued"], 1)
                self.assertEqual(impact["groups"], [{
                    "groupId": self.group.pk, "name": self.group.name, "relation": "direct",
                    "distribution": {"added": 1, "removed": 1, "retained": 0, "reissued": 1},
                    "effective": {"gained": 0, "lost": 0, "unchanged": 1},
                    "restrictedCount": 0, "pending": 0, "resolved": 0, "conflicts": 0, "independent": 0,
                }])
                published = self.confirm(change)
                self.assert_groups(self.group.pk)
                self.assert_groups(issued=issued)
                paused = self.change(deactivate_rule, published)
                unchanged = preview_change(self.prepare("activate", paused)).impact
                self.assertEqual(unchanged["distribution"], {"added": 0, "removed": 0, "retained": 1, "reissued": 0})
                self.confirm(self.prepare("delete", paused, remove_assignments=True))

    def test_directory_projections_use_verified_edges_and_do_not_renew_evidence(self):
        both = [self.group.pk, self.second.pk]
        draft = self.save({**self.directory_draft, "groupIds": both})
        activation = self.prepare("activate", draft)
        self.assertEqual(preview_change(activation).impact["pending"], 1)
        self.verify()
        deadline = IdentityGroupVerification.objects.get().expires_at
        preview = preview_change(activation)
        self.assertEqual(preview.impact["distribution"]["added"], 2)
        self.assertEqual((preview.impact["members"], preview.impact["pending"]), (1, 0))
        self.assertFalse(IdentityGroupMatch.objects.exists())
        active = self.confirm(activation)
        self.assert_groups(*both)
        frozen = self.change(deactivate_rule, active)
        self.team.members.remove(self.person)
        refresh_directory_groups(self.directory)
        self.team.members.add(self.person)
        refresh_directory_groups(self.directory)
        self.assert_groups()
        activation = self.prepare("activate", frozen)
        self.assertEqual(preview_change(activation).impact["distribution"]["added"], 2)
        active = self.confirm(activation)
        self.assert_groups(*both)
        self.assertEqual(set(IdentityGroupMatch.objects.values_list("valid_until", flat=True)), {deadline})
        excluded = self.save({**self.directory_draft, "excludedUserIds": [self.member.user_id]},
                             self.change(deactivate_rule, active))
        activation = self.prepare("activate", excluded)
        self.assertEqual(preview_change(activation).impact["distribution"]["removed"], 2)
        self.confirm(activation)
        self.assert_groups()

    def test_equal_counts_with_changed_proof_cannot_use_an_old_confirmation(self):
        self.verify()
        draft = self.save(self.directory_draft)
        change = self.prepare("activate", draft)
        first = preview_change(change)
        self.assertEqual(preview_change(change), first)
        IdentityGroupVerification.objects.update(expires_at=timezone.now() + timedelta(minutes=3))

        def check(locked):
            self.assertEqual(locked.impact, first.impact)
            if first.fingerprint != locked.fingerprint:
                raise SsoRejected("identity_groups_changed", 409)

        with self.assertRaises(SsoRejected):
            apply_change(change, check=check)
        self.assertFalse(IdentityGroup.objects.exists())
        self.assertFalse(IdentityGroupMatch.objects.exists())
        self.assertFalse(IdentityAuditEvent.objects.filter(action="identity_group_rule_activated").exists())

    def test_offline_delete_freezes_until_explicit_revoke_without_evaluator_or_configuration(self):
        active = self.change(activate_rule, self.save(self.advanced))
        self.verify(("user", "00000001"))
        with self.settings(SSO_PROVIDERS=[]), patch(
            "app_core.identity_group_lifecycle.evaluate_batch", side_effect=AssertionError,
        ):
            frozen = self.confirm(self.prepare("deactivate", active))
            keep = self.prepare("delete", frozen)
            purge = self.prepare("delete", frozen, remove_assignments=True)
            self.assertEqual(preview_change(keep).impact["distribution"]["retained"], 1)
            self.assertEqual(preview_change(purge).impact["distribution"]["removed"], 1)
            deleted = self.confirm(keep)
            revoke = self.prepare("revoke", deleted)
            self.assertEqual(preview_change(revoke).impact["distribution"]["removed"], 1)
            revoked = self.confirm(revoke)
            cutoff = IdentityGroupRevocation.objects.get().revoked_at
            self.confirm(self.prepare("revoke", revoked))
            self.assertEqual(IdentityGroupRevocation.objects.get().revoked_at, cutoff)
        self.assert_groups()
        self.assertFalse(IdentityGroup.objects.exists())

    def test_initial_sets_are_draft_only_then_group_owned_and_conflicts_use_effective_members(self):
        first = self.save({**self.basic, "initialExclusiveSets": {self.group.pk: "cohort"}})
        self.assertFalse(IdentityGroup.objects.exists())
        active = self.confirm(self.prepare("activate", first))
        self.assertNotIn("initialExclusiveSets", active.draft)
        self.assertEqual(IdentityGroup.objects.get().exclusive_set, "cohort")
        second = self.save({**self.advanced, "groupIds": [self.second.pk]}, name="Other")
        self.confirm(self.prepare("activate", second))
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk, self.second.pk)
        join = self.prepare("changeExclusiveSet", group_id=self.second.pk, exclusive_set="cohort")
        before = preview_change(join)
        self.assertEqual((before.impact["conflicts"], before.impact["effectiveMembersChanged"]), (1, 1))
        self.assertIsNone(before.impact["distribution"])
        self.assertEqual([row["effective"]["lost"] for row in before.impact["groups"]], [1, 1])
        self.assertCountEqual(before.affected_group_ids, [self.group.pk, self.second.pk])
        pause = IdentityGroupPause.objects.create(workspace=self.workspace, user=self.member.user)
        self.assertEqual(preview_change(join).impact["conflicts"], 0)
        pause.delete()
        self.confirm(join)
        self.assert_groups()
        leave = self.prepare("changeExclusiveSet", group_id=self.second.pk, exclusive_set="")
        self.assertEqual(preview_change(leave).impact["resolved"], 1)
        self.assertEqual([row["effective"]["gained"] for row in preview_change(leave).impact["groups"]], [1, 1])
        self.confirm(leave)
        self.assert_groups(self.group.pk, self.second.pk)
        self.confirm(join)
        frozen = self.change(deactivate_rule, active)
        revoke = self.prepare("revoke", frozen)
        impact = preview_change(revoke).impact
        self.assertEqual(impact["resolved"], 1)
        direct, related = impact["groups"]
        self.assertEqual(direct["effective"]["lost"], 0)
        self.assertEqual((related["groupId"], related["relation"]), (self.second.pk, "related"))
        self.assertIsNone(related["distribution"])
        self.assertEqual((related["effective"]["gained"], related["resolved"]), (1, 1))
        self.confirm(revoke)
        self.assert_groups(self.second.pk)

    def test_equivalent_programs_cannot_share_an_exclusive_set(self):
        self.change(activate_rule, self.save({**self.basic, "initialExclusiveSets": {self.group.pk: "cohort"}}))
        other = self.save({**self.basic, "groupIds": [self.second.pk]}, name="Other")
        self.change(activate_rule, other)
        join = self.prepare("changeExclusiveSet", group_id=self.second.pk, exclusive_set="cohort")
        self.assertCountEqual(preview_change(join).conflicts, [
            {"scope": "target", "groupId": gid, "reason": "exclusive_set"} for gid in [self.group.pk, self.second.pk]
        ])
        with self.assertRaises(SsoRejected):
            apply_change(join, check=lambda _: None)
        self.assertEqual(IdentityGroup.objects.get(pk=self.second.pk).exclusive_set, "")

    def test_removing_one_provider_preserves_independent_same_target_assignment(self):
        self.enterContext(self.settings(SSO_PROVIDERS=[
            login_provider(provider, allowedAttributes=["user"]) for provider in ("main", "another")
        ]))
        main = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        source = provider_for("another").source
        register_provider(source)
        identity = ExternalIdentity.objects.create(
            user=self.member.user, provider_id="another", provider_fingerprint=source.fingerprint, subject="linked",
        )
        other = save_rule(self.user, self.workspace.pk, provider_id="another", name="Other", draft=self.basic)
        other = self.change(activate_rule, other)
        verification = IdentityGroupVerification.objects.get()
        proof = IdentityGroupVerification.objects.create(
            membership=self.member, identity=identity, started_at=verification.started_at, revision_id=source.revision,
            access_revision=0, verified_at=verification.verified_at, expires_at=verification.expires_at,
        )
        IdentityGroupMatch.objects.create(
            verification=proof, rule=other.rules.get(), evidence_started_at=proof.started_at,
            source_revision=source.revision, access_revision=proof.access_revision, valid_until=proof.expires_at,
        )
        frozen = self.change(deactivate_rule, main)
        revoke = self.prepare("revoke", frozen)
        impact = preview_change(revoke).impact
        self.assertEqual(impact["independent"], 1)
        self.assertEqual(impact["effectiveMembersChanged"], 0)
        self.assertEqual(impact["groups"][0]["effective"], {"gained": 0, "lost": 0, "unchanged": 1})
        self.confirm(revoke)
        self.assert_groups(self.group.pk)
        self.assertEqual(IdentityGroupRevocation.objects.get().provider_id, "main")

    def test_pending_identity_change_and_no_known_members_are_not_the_same_confirmation(self):
        change = self.prepare("activate", self.save(self.basic))
        first = preview_change(change)
        self.assertEqual(first.impact["pending"], 1)
        self.identity.user = self.user
        self.identity.save(update_fields=["user"])
        other = preview_change(change)
        self.assertEqual(other.impact, first.impact)
        self.assertNotEqual(other.fingerprint, first.fingerprint)
        self.identity.provider_fingerprint = "x" * 64
        self.identity.save(update_fields=["provider_fingerprint"])
        unknown = preview_change(change)
        self.assertIsNone(unknown.impact["pending"])
        self.assertIsNone(unknown.impact["groups"][0]["pending"])
        self.assertFalse(IdentityGroupMatch.objects.exists())

    def test_known_but_excluded_or_suspended_members_do_not_make_scope_unknown(self):
        draft = self.save({**self.basic, "excludedUserIds": [self.member.user_id]})
        change = self.prepare("activate", draft)
        preview = preview_change(change)
        self.assertEqual(preview.impact["pending"], 0)
        self.assertEqual(preview.impact["groups"][0]["pending"], 0)
        draft = self.save(self.basic, draft)
        self.member.suspended_at = timezone.now()
        self.member.save(update_fields=["suspended_at"])
        self.assertEqual(preview_change(self.prepare("activate", draft)).impact["pending"], 0)

    def test_crossing_a_deadline_during_commit_rolls_back_revocation_and_audit(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        frozen = self.change(deactivate_rule, active)
        deadline = IdentityGroupMatch.objects.get().valid_until
        request_id = uuid4()
        with patch("app_core.identity_group_impact._database_time", side_effect=[timezone.now(), deadline]):
            with self.assertRaises(SsoRejected) as rejected:
                apply_change(self.prepare("revoke", frozen), check=lambda _: None, request_id=request_id)
        self.assertEqual(rejected.exception.status, 409)
        self.assertFalse(IdentityAuditEvent.objects.filter(request_id=request_id).exists())
        self.assertFalse(IdentityGroupRevocation.objects.exists())
        self.assert_groups(self.group.pk)

    def test_shortened_shared_verification_during_commit_invalidates_even_retained_memberships(self):
        active = self.change(activate_rule, self.save({**self.basic, "groupIds": [self.group.pk, self.second.pk]}))
        self.verify(("user", "00000001"))
        proof = IdentityGroupVerification.objects.get()
        for expires in [proof.expires_at - timedelta(seconds=1), timezone.now() - timedelta(seconds=1)]:
            with self.subTest(expires=expires):
                def shorten(_):
                    IdentityGroupVerification.objects.filter(pk=proof.pk).update(expires_at=expires)

                request_id = uuid4()
                with self.assertRaises(SsoRejected) as rejected:
                    apply_change(self.prepare("deactivate", active), check=shorten, request_id=request_id)
                self.assertEqual(rejected.exception.status, 409)
                self.assertFalse(IdentityAuditEvent.objects.filter(request_id=request_id).exists())
                self.assertEqual(IdentityGroupVerification.objects.get().expires_at, proof.expires_at)
                active.refresh_from_db()
                self.assertEqual(active.state, "active")
                self.assert_groups(self.group.pk, self.second.pk)

    def test_revoking_mixed_evidence_preserves_expiry_before_recording_current_cutoffs(self):
        active = self.change(activate_rule, self.save({**self.basic, "groupIds": [self.group.pk, self.second.pk]}))
        self.verify(("user", "00000001"))
        frozen = self.change(deactivate_rule, active)
        expired = timezone.now() - timedelta(minutes=5)
        IdentityGroupMatch.objects.filter(rule__target=self.group.pk).update(valid_until=expired)
        change = self.prepare("revoke", frozen)
        self.assertEqual(preview_change(change).impact["distribution"]["removed"], 1)
        started = timezone.now()
        self.confirm(change)
        self.assertEqual(IdentityGroupRevocation.objects.get(group_id=self.group.pk).revoked_at, expired)
        self.assertGreaterEqual(IdentityGroupRevocation.objects.get(group_id=self.second.pk).revoked_at, started)
        self.assert_groups()

    def test_commit_requires_the_source_cutoff_even_if_the_roster_is_correct(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        frozen = self.change(deactivate_rule, active)
        with patch("app_core.identity_groups._record_cutoffs", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "identity_rule_cutoff_missing"):
                apply_change(self.prepare("revoke", frozen), check=lambda _: None)
        self.assert_groups(self.group.pk)

    def test_disabled_source_conflicts_without_evaluating_and_foreign_source_is_not_visible(self):
        self.registration.enabled = False
        self.registration.save(update_fields=["enabled"])
        with patch("app_core.identity_group_lifecycle.evaluate_batch", side_effect=AssertionError):
            for intent in ("save", "test"):
                prepared = self.prepare(intent, provider_id="main", name="Rule", draft=self.basic)
                self.assertEqual(preview_change(prepared).conflicts, [
                    {"scope": "field", "field": "rule.providerId", "reason": "attribute_unavailable"},
                ])
            with self.assertRaises(SsoRejected) as disabled:
                self.save(self.basic)
            self.assertEqual(disabled.exception.status, 409)
            with self.assertRaises(SsoRejected) as unknown:
                self.prepare("save", provider_id="outside", name="Rule", draft=self.basic)
            self.assertEqual(unknown.exception.status, 400)

    def test_request_audit_covers_each_directory_match_and_revocation(self):
        self.verify()
        draft = self.save({**self.directory_draft, "groupIds": [self.group.pk, self.second.pk]})
        activation, revocation = uuid4(), uuid4()
        apply_change(self.prepare("activate", draft), check=lambda _: None, request_id=activation)
        self.assertCountEqual(
            IdentityAuditEvent.objects.filter(request_id=activation).values_list("action", flat=True),
            ["identity_group_rule_activated", "identity_group_matched", "identity_group_matched"],
        )
        draft.refresh_from_db()
        frozen = self.change(deactivate_rule, draft)
        apply_change(self.prepare("revoke", frozen), check=lambda _: None, request_id=revocation)
        self.assertCountEqual(
            IdentityAuditEvent.objects.filter(request_id=revocation).values_list("action", flat=True),
            ["identity_group_rule_revoked", "identity_group_unmatched", "identity_group_unmatched"],
        )

    def test_caps_and_empty_initial_sets_do_not_change_existing_drafts(self):
        maximum = {**self.basic, "groupIds": [f"group-{index}" for index in range(100)],
                   "excludedUserIds": list(range(1, 101))}
        self.prepare("save", provider_id="main", name="Rule", draft=maximum)
        for invalid in (
            {"groupIds": [f"group-{index}" for index in range(101)]},
            {"excludedUserIds": list(range(1, 102))},
            {"initialExclusiveSets": {self.second.pk: "other"}},
        ):
            with self.subTest(fields=list(invalid)), self.assertRaises(SsoRejected):
                self.prepare("save", provider_id="main", name="Rule", draft={**self.basic, **invalid})
        draft = self.save(self.basic)
        request_id = uuid4()
        save = self.prepare("save", draft, provider_id="main", name="Rule",
                            draft={**self.basic, "initialExclusiveSets": {}})
        apply_change(save, check=lambda _: None, request_id=request_id)
        self.assertFalse(IdentityAuditEvent.objects.filter(request_id=request_id).exists())
        self.assertEqual(IdentityGroupRuleDefinition.objects.get().updated_at, draft.updated_at)
