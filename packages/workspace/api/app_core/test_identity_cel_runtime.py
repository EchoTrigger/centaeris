"""Exercise group policy evaluation through real CAS callbacks and directory reconciliation."""
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .identity import register_provider
from .identity_cel_contract import CelInvalid, CelUnavailable
from .identity_cel_runtime import evaluate_rules
from .identity_contract import SsoRejected, VerifiedIdentity
from .identity_groups import active_group_matches, refresh_directory_groups
from .identity_sync import PersonnelBatch, reconcile_people
from .models import (
    ExternalIdentity, IdentityGroup, IdentityGroupMatch, IdentityGroupPolicy, IdentityGroupRule,
    IdentityGroupVerification, IdentitySyncReceipt, WorkspaceGroup,
)
from .sso_config import provider_for
from .test_cas_adapter import cas_server
from .test_directory_groups import DirectoryGroupFixture
from .test_sso import BrowserFlow


@override_settings(WEB_ORIGIN="https://testserver", DEBUG=True, SSO_ALLOW_INSECURE_HTTP=True)
class GroupPolicySignInTests(BrowserFlow, TestCase):
    def setUp(self):
        super().setUp()
        self.server = self.enterContext(cas_server())
        self.enterContext(self.settings(SSO_PROVIDERS=[{
            "providerId": "campus", "displayName": "Campus", "protocol": "cas", "casVersion": "3.0",
            "serverUrl": self.server.server_url, "allowedAttributes": ["user"], "provisioningMode": "automatic",
            "targetWorkspaceId": self.workspace.pk, "workspaceIds": [self.workspace.pk],
        }]))
        register_provider(provider_for("campus").source)
        self.policy = self.rule("Short", 'size(attributes["user"]) <= 8', ["Readers", "Research"])

    def rule(self, name, expression, targets):
        policy = IdentityGroupPolicy.objects.create(
            workspace=self.workspace, name=name, enabled=True, conditions={"expression": expression},
        )
        for label in targets:
            group = WorkspaceGroup.objects.create(workspace=self.workspace, name=label, createdBy=self.user)
            IdentityGroupRule.objects.create(
                provider_id="campus", policy=policy, target=IdentityGroup.objects.create(group=group),
            )
        return policy

    def login(self, subject="00123456", expected="/workspaces"):
        guest = Client(enforce_csrf_checks=True)
        result = self.post("/api/sso/campus/login", {"returnTo": "/workspaces"}, guest)
        service = parse_qs(urlsplit(result.json()["authorizationUrl"]).query)["service"][0]
        self.server.body = (
            '<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">'
            f'<cas:authenticationSuccess><cas:user>{subject}</cas:user>'
            '<cas:attributes><cas:user>shadow</cas:user></cas:attributes>'
            '</cas:authenticationSuccess></cas:serviceResponse>'
        ).encode()
        response = guest.get(service + "&ticket=" + self.server.issue(service))
        self.assertEqual(response["Location"], "https://testserver" + expected)

    def groups(self):
        return set(active_group_matches(self.workspace.pk).values_list("rule__target__group__name", flat=True))

    def test_one_condition_serves_both_groups_and_deactivation_stops_renewal(self):
        with patch("app_core.identity_groups.evaluate_rules", wraps=evaluate_rules) as evaluate:
            self.login()
            evaluate.assert_called_once()
            self.assertEqual(evaluate.call_args.args[0], (self.policy.conditions["expression"],))
        self.assertEqual(self.groups(), {"Readers", "Research"})
        self.login("001234567")
        self.assertEqual(IdentityGroupMatch.objects.count(), 2)
        self.policy.enabled = False
        self.policy.save()
        self.assertEqual(self.groups(), {"Readers", "Research"})
        with patch("app_core.identity_groups.evaluate_rules") as evaluate:
            self.login()
            evaluate.assert_not_called()
        self.assertFalse(IdentityGroupMatch.objects.exists())

    def test_removed_attribute_denies_only_the_saved_policy_and_remains_invalid_for_new_rules(self):
        old = 'attributes["user"] == "00123456" || attributes["department"] == "Science"'
        self.rule("Former department mapping", old, ["Former"])
        self.login()
        self.assertEqual(self.groups(), {"Readers", "Research"})
        source = provider_for("campus").source
        sample = VerifiedIdentity("campus", "", "", frozenset(), attributes=(("user", "00123456"),))
        with self.assertRaises(CelInvalid):
            evaluate_rules((old,), sample, source)
        with self.assertRaises(CelInvalid):
            evaluate_rules(("bad(",), sample, source, stored=True)

    def test_disabled_rule_cannot_inherit_a_sibling_verification(self):
        self.rule("Prefix", 'attributes["user"].startsWith("00")', ["Prefix"])
        self.login()
        self.assertEqual(self.groups(), {"Readers", "Research", "Prefix"})
        self.policy.enabled = False
        self.policy.save()
        self.login()
        self.assertEqual(self.groups(), {"Prefix"})
        self.policy.enabled = True
        self.policy.save()
        self.policy.excluded_users.add(ExternalIdentity.objects.get().user)
        self.login()
        self.assertEqual(self.groups(), {"Prefix"})

    def test_changed_rule_invalidates_an_inflight_observation(self):
        def disable(*args, **kwargs):
            result = evaluate_rules(*args, **kwargs)
            self.policy.enabled = False
            self.policy.save()
            return result

        with patch("app_core.identity_groups.evaluate_rules", side_effect=disable):
            self.login(expected="/login?ssoError=identity_groups_changed")
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertFalse(IdentityGroupVerification.objects.exists())

    def test_existing_login_rechecks_targets_and_exclusions_after_evaluation(self):
        self.login()
        verification = IdentityGroupVerification.objects.get()
        extra = WorkspaceGroup.objects.create(workspace=self.workspace, name="Extra", createdBy=self.user)

        def add_target():
            IdentityGroupRule.objects.create(
                provider_id="campus", policy=self.policy, target=IdentityGroup.objects.create(group=extra),
            )

        def exclude_user():
            self.policy.excluded_users.add(verification.identity.user_id)

        for change in (add_target, exclude_user):
            def update(*args, **kwargs):
                result = evaluate_rules(*args, **kwargs)
                change()
                return result

            with self.subTest(change=change.__name__), patch("app_core.identity_groups.evaluate_rules", update):
                self.login(expected="/login?ssoError=identity_groups_changed")
                self.assertEqual(IdentityGroupVerification.objects.get().verified_at, verification.verified_at)
                self.assertEqual(self.groups(), {"Readers", "Research"})
        self.login()
        self.assertEqual(self.groups(), set())

    def test_personnel_refresh_rechecks_condition_even_when_assignment_ids_are_unchanged(self):
        self.login()
        verification = IdentityGroupVerification.objects.get()
        batch = PersonnelBatch.model_validate({
            "requestId": uuid4(), "providerId": "campus", "observedAt": timezone.now(), "kind": "delta",
            "people": [{"subject": "00123456", "enabled": True, "attributes": {"user": "00123456"}}],
        })

        def change_condition(*args, **kwargs):
            result = evaluate_rules(*args, **kwargs)
            IdentityGroupPolicy.objects.filter(pk=self.policy.pk).update(
                conditions={"expression": 'size(attributes["user"]) < 8'},
            )
            return result

        with patch("app_core.identity_groups.evaluate_rules", change_condition):
            with self.assertRaises(SsoRejected) as result:
                reconcile_people(batch, apply=True)
        self.assertEqual(result.exception.code, "identity_groups_changed")
        self.assertFalse(IdentitySyncReceipt.objects.exists())
        self.assertEqual(IdentityGroupVerification.objects.get().verified_at, verification.verified_at)
        reconcile_people(batch, apply=True)
        self.assertEqual(self.groups(), set())

    def test_failure_does_not_renew_or_clear_existing_evidence(self):
        self.login()
        expiry = IdentityGroupVerification.objects.get().expires_at
        batch = PersonnelBatch.model_validate({
            "requestId": uuid4(), "providerId": "campus", "observedAt": timezone.now(), "kind": "delta",
            "people": [{"subject": "00123456", "enabled": True, "attributes": {}}],
        })
        with patch("app_core.identity_groups.evaluate_rules", side_effect=CelUnavailable()):
            self.login(expected="/login?ssoError=identity_group_evaluator_unavailable")
            with self.assertRaises(SsoRejected) as result:
                reconcile_people(batch, apply=True)
            self.assertEqual(result.exception.status, 503)
        self.assertEqual(self.groups(), {"Readers", "Research"})
        self.assertEqual(IdentityGroupVerification.objects.get().expires_at, expiry)
        self.assertFalse(IdentitySyncReceipt.objects.exists())
        reconcile_people(batch, apply=True)
        self.assertEqual(self.groups(), set())


class DirectoryPolicyTests(DirectoryGroupFixture, TestCase):
    def test_directory_changes_honor_exclusions_and_inactive_rules_without_renewal(self):
        policy = IdentityGroupPolicy.objects.create(
            workspace=self.workspace, name="Team", enabled=True, conditions={},
        )
        IdentityGroupRule.objects.create(
            target=IdentityGroup.objects.create(group=self.group), provider=self.registration,
            policy=policy, directory_group=self.team,
        )
        self.verify()
        self.assert_groups(self.group.pk)
        expiry = IdentityGroupVerification.objects.get().expires_at
        policy.enabled = False
        policy.save()
        self.assert_groups(self.group.pk)
        refresh_directory_groups(self.directory, {self.person.pk})
        self.assert_groups()
        policy.enabled = True
        policy.save()
        policy.excluded_users.add(self.member.user)
        refresh_directory_groups(self.directory)
        self.assert_groups()
        policy.excluded_users.clear()
        refresh_directory_groups(self.directory)
        self.assert_groups(self.group.pk)
        self.assertEqual(IdentityGroupVerification.objects.get().expires_at, expiry)
